"""Put a new revision in the free slot, at no traffic (ADR 0009).

    python src/access_agent/rollout.py stage --app cap-agent --group rg-agent \\
        --image ghcr.io/owner/repo@sha256:... --commit <sha> --audience <sign-in client ID>

Two slots, `a` and `b`, are traffic labels: each gives the revision holding it the address
`<app>---<slot>.<environment domain>`, listed once for the sign-in. `stage`:

1. finds the live revision (the one with the most traffic) and takes the other slot;
2. asks the revision in that slot how many approvals it still holds, and stops if any;
3. pins today's traffic to the live revision, so the new one starts at 0%;
4. creates `<app>--<slot>-<commit>` with the image, moves the slot's label to it and waits until it's healthy;
5. checks the slot's /healthz names the new revision, then deactivates the slot's old revision and any revision
   an earlier stage left active with no slot.

It prints one JSON line: slot, revision, slot_url, live. The gate, the canary and promotion come next. Errors name
the slot, never its address: a public repo's logs are public, and the address names the environment.

Standard library only, so the deploy job needs no install. Azure CLI calls go through `az`, signed in already
(azure/login in the workflow). The pending check signs in to the app with a token for the sign-in registration.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

SLOTS = ("a", "b")

Az = Callable[[list[str]], Any]
# (url, bearer token or None) -> (status, parsed JSON body or None)
Http = Callable[[str, str | None], tuple[int, Any]]


class RolloutError(RuntimeError):
    """The rollout stopped. The message says why and what to do."""


def az_cli(args: list[str]) -> Any:
    # The arguments are built here from the workflow's own inputs, never from a request.
    run = subprocess.run(["az", *args, "-o", "json"], capture_output=True, text=True)  # noqa: S603, S607
    if run.returncode:
        raise RolloutError(f"az {' '.join(args[:3])} failed: {run.stderr.strip()[-400:]}")
    return json.loads(run.stdout) if run.stdout.strip() else None


def http_get(url: str, token: str | None, timeout: float = 60) -> tuple[int, Any]:
    if not url.startswith("https://"):
        raise RolloutError("refusing a URL that isn't https: the slots are https only")
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https only, checked above
            body = response.read()
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, TimeoutError):
        return 0, None


@dataclass
class App:
    name: str
    group: str
    domain: str
    latest: str
    traffic: list[dict[str, Any]] = field(default_factory=list)

    def slot_url(self, slot: str) -> str:
        return f"https://{self.name}---{slot}.{self.domain}"

    def holders(self) -> dict[str, str]:
        """Which revision holds each slot's label."""
        return {t["label"]: t["revisionName"] for t in self.traffic if t.get("label") in SLOTS}

    def live(self) -> str:
        """The revision with the most traffic. A `latestRevision` entry means the newest revision."""
        weights: dict[str, int] = {}
        for t in self.traffic:
            name = self.latest if t.get("latestRevision") else t.get("revisionName")
            if name:
                weights[name] = weights.get(name, 0) + int(t.get("weight") or 0)
        if not weights:
            return self.latest
        return max(weights, key=lambda n: weights[n])

    def live_slot(self) -> str | None:
        live = self.live()
        return next((slot for slot, rev in self.holders().items() if rev == live), None)

    def free_slot(self) -> str:
        return "b" if self.live_slot() == "a" else "a"


def read_app(az: Az, name: str, group: str) -> App:
    props = az(["containerapp", "show", "-n", name, "-g", group])["properties"]
    ingress = props["configuration"]["ingress"]
    fqdn = ingress["fqdn"]  # <app>.<environment domain>
    return App(
        name=name,
        group=group,
        domain=fqdn.split(".", 1)[1],
        latest=props["latestRevisionName"],
        traffic=ingress.get("traffic") or [],
    )


def revision_name(app: str, slot: str, commit: str) -> str:
    return f"{app}--{slot}-{commit[:7].lower()}"


def pending(http: Http, url: str, token: str) -> int:
    """Approvals the slot's revision still holds. Anything but a clear answer stops the rollout."""
    status, body = http(f"{url}/api/pending", token)
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("pending"), int):
        raise RolloutError(
            f"The slot's /api/pending answered {status or 'nothing'}, so it's unknown whether it holds approvals. "
            "Stopping rather than replacing a revision that may hold some."
        )
    return body["pending"]


def wait_healthy(az: Az, app: App, revision: str, sleep: Callable[[float], None], tries: int = 60) -> None:
    for _ in range(tries):
        state = az(["containerapp", "revision", "show", "-n", app.name, "-g", app.group, "--revision", revision])
        props = state["properties"]
        if props.get("provisioningState") == "Failed" or props.get("runningState") == "Failed":
            raise RolloutError(f"{revision} failed to start: {props.get('runningStateDetails') or 'no detail'}")
        if props.get("provisioningState") == "Provisioned" and props.get("healthState") == "Healthy":
            return
        sleep(10)
    raise RolloutError(f"{revision} wasn't healthy after {tries * 10} seconds.")


def wait_answers(http: Http, url: str, revision: str, sleep: Callable[[float], None], tries: int = 30) -> None:
    """The slot's /healthz (open, no sign-in) names the revision behind it once the label has moved."""
    for _ in range(tries):
        status, body = http(f"{url}/healthz", None)
        if status == 200 and isinstance(body, dict) and body.get("revision") == revision:
            return
        sleep(5)
    raise RolloutError(f"The slot's /healthz never named {revision}.")


def stage(
    az: Az,
    http: Http,
    *,
    name: str,
    group: str,
    image: str,
    commit: str,
    audience: str,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    app = read_app(az, name, group)
    live = app.live()
    slot = app.free_slot()
    url = app.slot_url(slot)
    old = app.holders().get(slot)

    if old and old != live:
        token = az(["account", "get-access-token", "--resource", audience, "--query", "accessToken"])
        held = pending(http, url, token)
        if held:
            raise RolloutError(
                f"Slot {slot} ({old}) still holds {held} approval(s). Answer them or wait for them to expire, "
                "then deploy again. Its links would stop working if the slot moved now."
            )

    # With traffic on "latest", a new revision would take all of it at once. Pin it to today's live revision.
    if any(t.get("latestRevision") for t in app.traffic):
        az(["containerapp", "ingress", "traffic", "set", "-n", name, "-g", group, "--revision-weight", f"{live}=100"])

    new = revision_name(name, slot, commit)
    revisions = az(["containerapp", "revision", "list", "-n", name, "-g", group, "--all"])
    existing = {r["name"] for r in revisions}
    if new not in existing:
        suffix = new.split("--", 1)[1]
        az(["containerapp", "update", "-n", name, "-g", group, "--image", image, "--revision-suffix", suffix])
    else:
        az(["containerapp", "revision", "activate", "-n", name, "-g", group, "--revision", new])

    wait_healthy(az, app, new, sleep)
    az(
        [
            "containerapp",
            "revision",
            "label",
            "add",
            "-n",
            name,
            "-g",
            group,
            "--label",
            slot,
            "--revision",
            new,
            "--yes",
        ]
    )
    wait_answers(http, url, new, sleep)

    # Retire the slot's old revision, and anything an earlier stage left running with no slot and no traffic (a
    # revision that never got healthy, say). The live revision and the other slot stay.
    keep = {live, new, *app.holders().values()} - {old}
    for r in revisions:
        if r["name"] not in keep and (r.get("properties") or {}).get("active"):
            az(["containerapp", "revision", "deactivate", "-n", name, "-g", group, "--revision", r["name"]])

    return {"slot": slot, "revision": new, "slot_url": url, "live": live}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("stage", help="Put a new revision in the free slot at 0%% traffic.")
    s.add_argument("--app", required=True)
    s.add_argument("--group", required=True)
    s.add_argument("--image", required=True, help="Image by digest: registry/name@sha256:...")
    s.add_argument("--commit", required=True)
    s.add_argument("--audience", required=True, help="The sign-in registration's client ID.")
    args = parser.parse_args(argv)

    if "@sha256:" not in args.image:
        parser.error("--image must name a digest, so the revision runs exactly what was built and scanned.")
    try:
        result = stage(
            az_cli,
            http_get,
            name=args.app,
            group=args.group,
            image=args.image,
            commit=args.commit,
            audience=args.audience,
        )
    except RolloutError as e:
        print(f"Rollout stopped: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
