"""Where a process runs, for each of the three apps (ADR 0009, 0013).

Container Apps sets the app's name, its revision and the environment's DNS suffix in every replica. A revision's slot
is the first part of its suffix, and every app in a slot is reached at `<app>---<slot>.<suffix>`, with `.internal`
before the suffix for an app on internal ingress. Run locally none of these are set, and each address comes from its
own variable instead.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SLOTS = ("a", "b")


@dataclass(frozen=True)
class Place:
    revision: str
    slot: str | None
    slot_url: str | None
    in_azure: bool


def slot_of(revision: str) -> str | None:
    """The slot is the first part of the revision suffix: `cap-agent--a-1a2b3c4` is in slot a."""
    if "--" not in revision:
        return None
    head = revision.split("--", 1)[1].split("-", 1)[0]
    return head if head in SLOTS else None


def place_from(env: Mapping[str, str]) -> Place:
    """Container Apps sets the app, revision and DNS suffix variables in every replica."""
    revision = env.get("CONTAINER_APP_REVISION", "local")
    app, dns = env.get("CONTAINER_APP_NAME"), env.get("CONTAINER_APP_ENV_DNS_SUFFIX")
    slot = slot_of(revision)
    slot_url = f"https://{app}---{slot}.{dns}" if app and dns and slot else None
    return Place(revision=revision, slot=slot, slot_url=slot_url, in_azure=bool(app))


# How the state files are opened. check_same_thread: LangGraph may run a node on a worker thread.
STATE_DB: dict[str, Any] = {"check_same_thread": False, "uri": True}


def state_db(path: Path) -> str:
    """A state file's URI, with SQLite's own file locking off.

    The files sit on an Azure Files (SMB) share, which refuses SQLite's byte-range locks: the first write fails with
    "database is locked". Locking is safe to turn off because nothing else ever opens these files: each revision has
    its own directory (ADR 0008), it runs one replica (agent-core's max_replicas), and within the process one lock
    serializes every run. The `nobrl` mount option would do the same at the share.
    """
    return f"{path.resolve().as_uri()}?nolock=1"


def slot_address(app: str | None, place: Place, suffix: str | None, *, internal: bool = False) -> str | None:
    """The address of `app` in this process's slot, or None when that can't be worked out here."""
    if not (app and suffix and place.slot):
        return None
    return f"https://{app}---{place.slot}{'.internal' if internal else ''}.{suffix}"


def peer_url(env: Mapping[str, str], place: Place, *, app_var: str, url_var: str, internal: bool) -> str | None:
    """Another app in this slot: its paired address in Azure, else the local URL in `url_var`."""
    paired = slot_address(env.get(app_var), place, env.get("CONTAINER_APP_ENV_DNS_SUFFIX"), internal=internal)
    return paired or (env.get(url_var) or None)
