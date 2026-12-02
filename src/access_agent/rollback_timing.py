"""Time the one-command rollback on the deployed app (plan task 7), then put the release back.

    python3 src/access_agent/rollback_timing.py --app <app> --group <group> --tries 5 --out results/<folder> \
        [--peer <tool server app> --peer <approval app>]

Each try runs `rollout.rollback` on the live revision, then polls the app's own address until /healthz names the
restored revision on CONFIRM answers in a row, and records the seconds from the command to the first of them.
Then it promotes the release again and waits the same way, so the app ends as it started. With the split (ADR 0013),
`--peer` passes the tool server and approval app to both commands, as the deploy does. Standard library only;
the address isn't printed or saved, because it names the environment.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rollout  # noqa: E402 - run as a script beside rollout.py, like the deploy does

CONFIRM = 5


def wait_for(url: str, revision: str, started: float, timeout: float = 300) -> float:
    """Seconds from `started` until /healthz names `revision` CONFIRM times running."""
    first, streak = None, 0
    while time.monotonic() - started < timeout:
        status, body = rollout.http_get(f"{url}/healthz", None, timeout=30)
        if status == 200 and isinstance(body, dict) and body.get("revision") == revision:
            first = first if streak else time.monotonic()
            streak += 1
            if streak >= CONFIRM:
                return round(first - started, 2)
        else:
            streak = 0
        time.sleep(0.5)
    raise rollout.RolloutError(f"the app didn't settle on {revision} within {timeout:.0f} s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", required=True)
    parser.add_argument("--group", required=True)
    parser.add_argument("--tries", type=int, default=5)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--peer", action="append", default=[], help="A paired app (tool server, approval app).")
    args = parser.parse_args(argv)

    az = rollout.az_cli
    app = rollout.read_app(az, args.app, args.group)
    release = app.live()
    url = f"https://{args.app}.{app.domain}"
    wait_for(url, release, time.monotonic())  # wake it and confirm the start state

    tries = []
    try:
        for n in range(1, args.tries + 1):
            started = time.monotonic()
            restored = rollout.rollback(az, name=args.app, group=args.group, revision=release, peers=args.peer)[
                "restored"
            ]
            command = round(time.monotonic() - started, 2)
            settled = wait_for(url, restored, started)
            back = time.monotonic()
            rollout.promote(az, name=args.app, group=args.group, revision=release, peers=args.peer)
            promoted = wait_for(url, release, back)
            tries.append(
                {
                    "try": n,
                    "restored": restored,
                    "command_seconds": command,
                    "rollback_seconds": settled,
                    "promote_back_seconds": promoted,
                }
            )
            print(f"try {n}: command {command:.1f} s, serving {restored} after {settled:.1f} s")
    except rollout.RolloutError:
        # Never leave the app rolled back: put the release back, then report what stopped the run.
        if rollout.read_app(az, args.app, args.group).live() != release:
            rollout.promote(az, name=args.app, group=args.group, revision=release, peers=args.peer)
            wait_for(url, release, time.monotonic())
        raise

    args.out.mkdir(parents=True, exist_ok=True)
    seconds = sorted(t["rollback_seconds"] for t in tries)
    result = {
        "measured": datetime.now(UTC).isoformat(timespec="seconds"),
        "release": release,
        "peers": args.peer,
        "confirm_answers": CONFIRM,
        "tries": tries,
        "median_seconds": seconds[len(seconds) // 2],
        "max_seconds": seconds[-1],
    }
    (args.out / "rollback.json").write_text(json.dumps(result, indent=1) + "\n")
    print(f"median {result['median_seconds']} s, max {result['max_seconds']} s over {len(tries)} tries")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except rollout.RolloutError as e:
        print(f"Stopped: {e}", file=sys.stderr)
        sys.exit(1)
