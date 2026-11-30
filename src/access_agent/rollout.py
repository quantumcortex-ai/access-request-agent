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
API_VERSION = "2024-03-01"
CANARY_PERCENT = 10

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
    id: str = ""

    def slot_url(self, slot: str) -> str:
        return f"https://{self.name}---{slot}.{self.domain}"

    def holders(self) -> dict[str, str]:
        """Which revision holds each slot's label."""
        return {t["label"]: t["revisionName"] for t in self.traffic if t.get("label") in SLOTS}

    def weights(self) -> dict[str, int]:
        """Each revision's share of traffic. A `latestRevision` entry means the newest revision."""
        weights: dict[str, int] = {}
        for t in self.traffic:
            name = self.latest if t.get("latestRevision") else t.get("revisionName")
            if name:
                weights[name] = weights.get(name, 0) + int(t.get("weight") or 0)
        return weights

    def live(self) -> str:
        """The revision with the most traffic."""
        weights = self.weights()
        if not weights:
            return self.latest
        return max(weights, key=lambda n: weights[n])

    def live_slot(self) -> str | None:
        live = self.live()
        return next((slot for slot, rev in self.holders().items() if rev == live), None)

    def free_slot(self) -> str:
        return "b" if self.live_slot() == "a" else "a"


def read_app(az: Az, name: str, group: str) -> App:
    shown = az(["containerapp", "show", "-n", name, "-g", group])
    props = shown["properties"]
    ingress = props["configuration"]["ingress"]
    fqdn = ingress["fqdn"]  # <app>.<environment domain>
    return App(
        name=name,
        group=group,
        domain=fqdn.split(".", 1)[1],
        latest=props["latestRevisionName"],
        traffic=ingress.get("traffic") or [],
        id=shown.get("id", ""),
    )


BUSY = "ContainerAppOperationInProgress"


def set_traffic(
    az: Az, app: App, weights: dict[str, int], sleep: Callable[[float], None] = time.sleep, tries: int = 24
) -> None:
    """Write the whole traffic list: each slot's label stays on its revision, with the share given here.

    `az containerapp ingress traffic set` rebalances whatever it isn't told, so this writes the list the way that
    command does underneath, with every entry spelled out. Azure refuses a write while the app's last change is still
    provisioning, which can outlast the moment the address starts answering from the new revision (2026-11-30), so a
    refusal for that reason waits 5 s and tries again, for up to two minutes.
    """
    if sum(weights.values()) != 100 or any(w < 0 for w in weights.values()):
        raise RolloutError(f"Traffic must add up to 100: {weights}")
    holders = app.holders()
    entries = [{"revisionName": rev, "label": slot, "weight": weights.get(rev, 0)} for slot, rev in holders.items()]
    labelled = set(holders.values())
    entries += [{"revisionName": rev, "weight": w} for rev, w in weights.items() if rev not in labelled and w > 0]
    body = {"properties": {"configuration": {"ingress": {"traffic": entries}}}}
    url = f"https://management.azure.com{app.id}?api-version={API_VERSION}"
    for attempt in range(1, tries + 1):
        try:
            az(["rest", "--method", "patch", "--url", url, "--body", json.dumps(body)])
            return
        except RolloutError as e:
            if BUSY not in str(e) or attempt == tries:
                raise
            sleep(5)


def retire_idle(az: Az, app: App, weights: dict[str, int], keep: set[str]) -> list[str]:
    """Deactivate active revisions with no traffic and no slot, other than `keep`. Returns their names.

    `weights` is the traffic just written. Reading it back right after the write can return the old list, which is
    how the first promotion left the placeholder running.
    """
    busy = {rev for rev, w in weights.items() if w > 0} | set(app.holders().values()) | keep
    retired = []
    for r in az(["containerapp", "revision", "list", "-n", app.name, "-g", app.group, "--all"]):
        if r["name"] not in busy and (r.get("properties") or {}).get("active"):
            az(["containerapp", "revision", "deactivate", "-n", app.name, "-g", app.group, "--revision", r["name"]])
            retired.append(r["name"])
    return retired


def activate(az: Az, name: str, group: str, revision: str, revisions: list[dict[str, Any]] | None = None) -> None:
    """Turn `revision` on unless it's already on. Azure refuses to activate an active revision
    (RevisionAlreadyInRequestedState), and promote leaves the other slot active for a warm rollback (ADR 0009)."""
    if revisions is None:
        revisions = az(["containerapp", "revision", "list", "-n", name, "-g", group, "--all"]) or []
    active = {r["name"]: bool((r.get("properties") or {}).get("active")) for r in revisions}
    if not active.get(revision):
        az(["containerapp", "revision", "activate", "-n", name, "-g", group, "--revision", revision])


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
        set_traffic(az, app, {live: 100})

    new = revision_name(name, slot, commit)
    revisions = az(["containerapp", "revision", "list", "-n", name, "-g", group, "--all"])
    existing = {r["name"] for r in revisions}
    if new not in existing:
        suffix = new.split("--", 1)[1]
        az(["containerapp", "update", "-n", name, "-g", group, "--image", image, "--revision-suffix", suffix])
    else:
        activate(az, name, group, new, revisions)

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


def held_revision(app: App, revision: str) -> str:
    """The slot `revision` holds. Only a revision in a slot can take traffic: its links need the slot's address."""
    slot = next((s for s, rev in app.holders().items() if rev == revision), None)
    if slot is None:
        raise RolloutError(f"{revision} holds no slot. Stage it first.")
    return slot


def canary(az: Az, *, name: str, group: str, revision: str, percent: int = CANARY_PERCENT) -> dict[str, Any]:
    """Send `percent` of traffic to the staged revision; the live one keeps the rest."""
    if not 0 < percent < 100:
        raise RolloutError("A canary share is between 1 and 99 percent.")
    app = read_app(az, name, group)
    held_revision(app, revision)
    live = app.live()
    if live == revision:
        raise RolloutError(f"{revision} is already live.")
    set_traffic(az, app, {live: 100 - percent, revision: percent})
    return {"revision": revision, "percent": percent, "previous": live}


def promote(az: Az, *, name: str, group: str, revision: str) -> dict[str, Any]:
    """All traffic to `revision`. The revision before it keeps its slot, and its approvals, until the next stage."""
    app = read_app(az, name, group)
    held_revision(app, revision)
    previous = app.live()
    weights = {revision: 100}
    set_traffic(az, app, weights)
    retired = retire_idle(az, app, weights, keep={revision})
    return {"revision": revision, "previous": previous, "retired": retired}


def rollback(az: Az, *, name: str, group: str, revision: str) -> dict[str, Any]:
    """Take every share from `revision` and give it all to the revision it replaced, in one call.

    During a canary that's the revision holding the rest of the traffic. After a promotion it's the revision in the
    other slot, turned back on if it had been. `revision` keeps its slot, so its approval links keep working.
    """
    app = read_app(az, name, group)
    others = {rev: w for rev, w in app.weights().items() if rev != revision and w > 0}
    if others:
        target = max(others, key=lambda r: others[r])
    else:
        other_slot = [rev for rev in app.holders().values() if rev != revision]
        if not other_slot:
            raise RolloutError(f"Nothing to roll back to: no other revision has traffic or a slot besides {revision}.")
        target = other_slot[0]
        activate(az, name, group, target)
    set_traffic(az, app, {target: 100})
    return {"revision": revision, "restored": target}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("stage", help="Put a new revision in the free slot at 0%% traffic.")
    s.add_argument("--app", required=True)
    s.add_argument("--group", required=True)
    s.add_argument("--image", required=True, help="Image by digest: registry/name@sha256:...")
    s.add_argument("--commit", required=True)
    s.add_argument("--audience", required=True, help="The sign-in registration's client ID.")
    for command, help_text in (
        ("canary", "Send a share of traffic to a staged revision."),
        ("promote", "Send all traffic to a staged revision."),
        ("rollback", "Give every share back to the revision this one replaced."),
    ):
        c = sub.add_parser(command, help=help_text)
        c.add_argument("--app", required=True)
        c.add_argument("--group", required=True)
        c.add_argument("--revision", required=True)
        if command == "canary":
            c.add_argument("--percent", type=int, default=CANARY_PERCENT)
    args = parser.parse_args(argv)

    try:
        if args.command == "stage":
            if "@sha256:" not in args.image:
                parser.error("--image must name a digest, so the revision runs exactly what was built and scanned.")
            result = stage(
                az_cli,
                http_get,
                name=args.app,
                group=args.group,
                image=args.image,
                commit=args.commit,
                audience=args.audience,
            )
        elif args.command == "canary":
            result = canary(az_cli, name=args.app, group=args.group, revision=args.revision, percent=args.percent)
        elif args.command == "promote":
            result = promote(az_cli, name=args.app, group=args.group, revision=args.revision)
        else:
            result = rollback(az_cli, name=args.app, group=args.group, revision=args.revision)
    except RolloutError as e:
        print(f"Rollout stopped: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
