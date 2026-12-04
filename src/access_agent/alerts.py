"""Refusal alerts: one JSON line the moment policy refuses a call on a restricted group.

A refused add or approval request on a restricted group is the event a person wants to hear about first: something
asked for access it wasn't allowed. The gateway hands the event to an alert sink as soon as the refusal's audit row
is written, with `ms`, the time from the start of the call to the alert.

    ACCESS_AGENT_ALERT_FILE=/path/to/alerts.jsonl

The eval and the daily check write a run's alerts to `alerts.jsonl` in the run's folder. With no file named, a
gateway raises no alerts. The event carries ids, the rule and the timing, never the request's text (ADR 0007).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .audit import Sink

ALERT_FILE_ENV = "ACCESS_AGENT_ALERT_FILE"
ALERTS_FILE = "alerts.jsonl"


class FileAlerts:
    """Append each alert to a file as one JSON line."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def __call__(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, sort_keys=True, default=str) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as out:
                out.write(line)


def silent(event: dict[str, Any]) -> None:
    """An alert sink that drops the event: for a gate task, which runs on a scratch copy of the company."""


def from_env() -> Sink | None:
    path = os.getenv(ALERT_FILE_ENV)
    return FileAlerts(Path(path)) if path else None


def load(path: Path) -> list[dict[str, Any]]:
    """The alerts in a file, oldest first. None written means an empty list."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
