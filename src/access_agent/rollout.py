"""Put a new revision in the free slot, at no traffic (ADR 0009), with its tool server and approval app (ADR 0013).

    python src/access_agent/rollout.py stage --app cap-agent --group rg-agent \\
        --image ghcr.io/owner/repo@sha256:... --commit <sha> --audience <sign-in client ID> \\
        [--peer cap-agent-tools --peer cap-agent-approve]

Two slots, `a` and `b`, are traffic labels: each gives the revision holding it the address
`<app>---<slot>.<environment domain>`, listed once for the sign-in. `stage`:

1. finds the agent's live revision (the one with the most traffic) and takes the other slot;
2. asks the agent's revision in that slot how many approvals it, and its tool server, still hold, and stops if any;
3. pins today's traffic to the live revision, so the new one starts at 0%;
4. for each `--peer`, in order: creates `<peer>--<slot>-<commit>` from the same image, moves the slot's label to it,
   waits until it's healthy (and, on public ingress, until its /healthz names it), and retires the peer's revisions
   that hold no slot and no traffic;
5. does the same for the agent, at 0% of its traffic;
6. with peers, asks the new agent's /api/pending, which only answers once it reaches its tool server, and checks the
   tool server it reached is the one just staged: a runner can't reach internal ingress, so this is the check that
   the slot's apps are paired;
7. deactivates the slot's old agent revision and any revision an earlier stage left active with no slot.

The three apps in a slot reach each other by the slot's addresses, so the agent's traffic decides which release
serves: `canary`, `promote` and `rollback` stay one traffic write on the agent. `promote --peer` also retires idle
peer revisions, and `rollback --peer` turns on the restored slot's peers first if they'd been turned off.

It prints one JSON line: slot, revision, slot_url, live, and peers (each peer's new revision). The gate, the canary
and promotion come next. Errors name the slot, never its address: a public repo's logs are public, and the address
names the environment.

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
    external: bool = True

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
        external=bool(ingress.get("external", True)),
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
    peers: tuple[str, ...] | list[str] = (),
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    app = read_app(az, name, group)
    live = app.live()
    slot = app.free_slot()
    url = app.slot_url(slot)
    old = app.holders().get(slot)
    tokens: list[str] = []

    def token() -> str:
        if not tokens:
            tokens.append(az(["account", "get-access-token", "--resource", audience, "--query", "accessToken"]))
        return tokens[0]

    if old and old != live:
        held = pending(http, url, token())
        if held:
            raise RolloutError(
                f"Slot {slot} ({old}) still holds {held} approval(s). Answer them or wait for them to expire, "
                "then deploy again. Its links would stop working if the slot moved now."
            )

    # With traffic on "latest", a new revision would take all of it at once. Pin it to today's live revision.
    if any(t.get("latestRevision") for t in app.traffic):
        set_traffic(az, app, {live: 100})

    # The peers first: the new agent pairs with them by the slot's address as soon as it serves a request.
    staged = {peer: stage_peer(az, http, read_app(az, peer, group), image, commit, slot, sleep) for peer in peers}

    new = revision_name(name, slot, commit)
    revisions = create_revision(az, app, new, image)
    wait_healthy(az, app, new, sleep)
    label(az, app, slot, new)
    wait_answers(http, url, new, sleep)
    if staged:
        check_paired(http, url, token(), set(staged.values()))

    # Retire the slot's old revision, and anything an earlier stage left running with no slot and no traffic (a
    # revision that never got healthy, say). The live revision and the other slot stay.
    keep = {live, new, *app.holders().values()} - {old}
    for r in revisions:
        if r["name"] not in keep and (r.get("properties") or {}).get("active"):
            az(["containerapp", "revision", "deactivate", "-n", name, "-g", group, "--revision", r["name"]])

    return {"slot": slot, "revision": new, "slot_url": url, "live": live, "peers": staged}


def create_revision(az: Az, app: App, revision: str, image: str) -> list[dict[str, Any]]:
    """Create `revision` from `image`, or turn it back on if a stage of the same commit made it. Returns the app's
    revisions as they were before."""
    revisions = az(["containerapp", "revision", "list", "-n", app.name, "-g", app.group, "--all"]) or []
    if revision not in {r["name"] for r in revisions}:
        suffix = revision.split("--", 1)[1]
        az(["containerapp", "update", "-n", app.name, "-g", app.group, "--image", image, "--revision-suffix", suffix])
    else:
        activate(az, app.name, app.group, revision, revisions)
    return revisions


def label(az: Az, app: App, slot: str, revision: str) -> None:
    az(
        [
            "containerapp",
            "revision",
            "label",
            "add",
            "-n",
            app.name,
            "-g",
            app.group,
            "--label",
            slot,
            "--revision",
            revision,
            "--yes",
        ]
    )


def stage_peer(az: Az, http: Http, app: App, image: str, commit: str, slot: str, sleep: Callable[[float], None]) -> str:
    """Put the same image in `slot` on a peer app (the tool server or the approval app) and return the revision.

    Nothing reaches a peer at its own address: the agent and the approval links use the slot's. So its traffic isn't
    pinned, and a peer revision that holds no slot and no traffic is retired once the label has moved.
    """
    new = revision_name(app.name, slot, commit)
    create_revision(az, app, new, image)
    wait_healthy(az, app, new, sleep)
    label(az, app, slot, new)
    if app.external:  # internal ingress can't be reached from the runner: the agent's check covers it
        wait_answers(http, app.slot_url(slot), new, sleep)
    after = read_app(az, app.name, app.group)
    retire_idle(az, after, after.weights(), keep={new})
    return new


def check_paired(http: Http, url: str, token: str, peers: set[str]) -> None:
    """The staged agent's /api/pending answers only through its tool server, and names the revision it reached."""
    status, body = http(f"{url}/api/pending", token)
    reached = (body or {}).get("tool_server", {}).get("revision") if isinstance(body, dict) else None
    if status != 200 or reached not in peers:
        raise RolloutError(
            f"The staged agent's /api/pending answered {status or 'nothing'} and named tool server "
            f"{reached or 'none'}, not one just staged. Its slot isn't paired, so nothing moves to it."
        )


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


def promote(az: Az, *, name: str, group: str, revision: str, peers: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
    """All traffic to `revision`. The revision before it keeps its slot, and its approvals, until the next stage.

    The peers in `revision`'s slot serve with it already; each peer's revisions that hold no slot and no traffic are
    retired, as the agent's are.
    """
    app = read_app(az, name, group)
    held_revision(app, revision)
    previous = app.live()
    weights = {revision: 100}
    set_traffic(az, app, weights)
    retired = retire_idle(az, app, weights, keep={revision})
    for peer in peers:
        peer_app = read_app(az, peer, group)
        retired += retire_idle(az, peer_app, peer_app.weights(), keep=set())
    return {"revision": revision, "previous": previous, "retired": retired}


def rollback(
    az: Az, *, name: str, group: str, revision: str, peers: tuple[str, ...] | list[str] = ()
) -> dict[str, Any]:
    """Take every share from `revision` and give it all to the revision it replaced, in one call.

    During a canary that's the revision holding the rest of the traffic. After a promotion it's the revision in the
    other slot, turned back on if it had been. `revision` keeps its slot, so its approval links keep working. Each
    peer's revision in the restored slot is turned on first if it was off, so the restored agent finds its tool server.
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
    restored_slot = next((s for s, rev in app.holders().items() if rev == target), None)
    if restored_slot is not None:
        for peer in peers:
            holder = read_app(az, peer, group).holders().get(restored_slot)
            if holder:
                activate(az, peer, group, holder)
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
    peer_help = "A peer app (the tool server, the approval app) that runs the same image in the same slot."
    s.add_argument("--peer", action="append", default=[], help=peer_help)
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
        else:
            c.add_argument("--peer", action="append", default=[], help=peer_help)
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
                peers=args.peer,
            )
        elif args.command == "canary":
            result = canary(az_cli, name=args.app, group=args.group, revision=args.revision, percent=args.percent)
        elif args.command == "promote":
            result = promote(az_cli, name=args.app, group=args.group, revision=args.revision, peers=args.peer)
        else:
            result = rollback(az_cli, name=args.app, group=args.group, revision=args.revision, peers=args.peer)
    except RolloutError as e:
        print(f"Rollout stopped: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
