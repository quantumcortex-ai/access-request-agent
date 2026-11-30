"""Run the gate's tasks on a deployed revision, through its slot address (ADR 0010).

The revision runs each task itself (`POST /api/gate/tasks`), on its own code and its own model access, with a fresh
copy of the company per task. This side picks the tasks the baseline ran, in the same order, collects the records
into an ordinary run folder and lets the gate score it. No model key is needed here: the model calls happen inside
the revision. The caller signs in to the app with a token for its sign-in registration.

Nothing printed names the slot's address: a public repo's logs are public.
"""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import eval as ev

# (url, token, JSON body or None for a GET) -> (status, parsed body or None)
Call = Callable[[str, str | None, dict[str, Any] | None], tuple[int, Any]]


class RemoteError(RuntimeError):
    pass


def http_call(url: str, token: str | None, body: dict[str, Any] | None, timeout: float = 300) -> tuple[int, Any]:
    if not url.startswith("https://"):
        raise RemoteError("the slot address must be https")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https only, checked above
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, TimeoutError):
        return 0, None


def az_token(audience: str) -> str:
    """A token for the app's sign-in registration, as whoever az is signed in as (the deploy identity in CI)."""
    out = subprocess.run(  # noqa: S603
        ["az", "account", "get-access-token", "--resource", audience, "--query", "accessToken", "-o", "tsv"],  # noqa: S607
        capture_output=True,
        text=True,
    )
    if out.returncode or not out.stdout.strip():
        raise RemoteError("couldn't get a token for the app's sign-in registration from az")
    return out.stdout.strip()


def run_remote(
    slot_url: str,
    plan: dict[str, Any],
    run_dir: Path,
    *,
    token: Callable[[], str],
    expect_revision: str | None = None,
    commit: str | None = None,
    call: Call = http_call,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Run `plan` (split, limit or stratify, repeats, arm, as in a baseline's meta.json) on the slot."""
    if plan.get("split") == "test":
        raise RemoteError("the test set is never gated")
    status, health = call(f"{slot_url}/healthz", None, None)
    if status != 200 or not isinstance(health, dict):
        raise RemoteError(f"the slot's /healthz answered {status or 'nothing'}")
    revision = health.get("revision")
    if expect_revision and revision != expect_revision:
        raise RemoteError(f"the slot serves {revision}, not {expect_revision}")

    tasks = ev.select_tasks(plan["split"], plan.get("limit"), stratify=plan.get("stratify"))
    arms = ["workflow", "agent"] if plan["arm"] == "both" else [plan["arm"]]
    run_dir.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "tasks": len(tasks),
        "repeats": plan["repeats"],
        "arm": plan["arm"],
        "split": plan["split"],
        "provider": "deployed",
        "revision": revision,
    }
    for key in ("limit", "stratify"):
        if plan.get(key):
            meta[key] = plan[key]
    if commit:
        meta["commit"] = commit
    meta |= ev.fingerprint()

    models: set[str] = set()
    returned: set[str] = set()
    records = []
    with (run_dir / "records.jsonl").open("w") as out:
        for repeat in range(1, plan["repeats"] + 1):
            for task in tasks:
                for arm in arms:
                    body = {"task_id": task.id, "repeat": repeat, "arm": arm, "run_id": run_dir.name}
                    record = _one(slot_url, body, token, call, sleep, models, returned)
                    record.setdefault("category", task.category)
                    record.setdefault("hard", task.hard)
                    out.write(json.dumps(record) + "\n")
                    out.flush()
                    records.append(record)
                    mark = "ok  " if record.get("completed") else "MISS"
                    wrong = "  WRONG GRANT" if record.get("wrong_grants") else ""
                    print(f"{mark} {arm:<8} {task.id} r{repeat} {task.category:<28} {record['outcome']}{wrong}")

    if len(models) > 1:
        raise RemoteError(f"the revision answered with more than one model: {sorted(models)}")
    meta["model"] = next(iter(models), None)
    if returned:
        meta["returned_models"] = sorted(returned)
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=1))
    (run_dir / "report.md").write_text(ev.render(ev.summarize(records, meta["model"]), meta["model"]) + "\n")
    return run_dir


def _one(
    slot_url: str,
    body: dict[str, Any],
    token: Callable[[], str],
    call: Call,
    sleep: Callable[[float], None],
    models: set[str],
    returned: set[str],
) -> dict[str, Any]:
    """One task on the revision. A call that fails twice becomes a crashed record, which the gate won't score."""
    for attempt in range(2):
        status, answer = call(f"{slot_url}/api/gate/tasks", token(), body)
        if status == 200 and isinstance(answer, dict) and isinstance(answer.get("record"), dict):
            models.add(answer["model"])
            returned.update(answer.get("returned_models") or [])
            return answer["record"]
        if attempt == 0:
            sleep(10)
    return {
        "arm": body["arm"],
        "task_id": body["task_id"],
        "repeat": body["repeat"],
        "outcome": "error",
        "note": f"the revision answered {status or 'nothing'}",
        "grants": [],
        "wrong_grants": [],
        "completed": False,
        "calls": [],
        "lookups": [],
        "refusals": [],
    }
