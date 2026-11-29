"""The deployed agent's second audit sink: one JSON line per row, appended to a blob (ADR 0008).

The container has a time-based immutability policy with protected append writes, so a blob in it can be added to
but not overwritten or deleted. The agent's identity holds a role that allows only reading and adding. One append
blob per revision per day, `<revision>/<YYYY-MM-DD>.jsonl`, stays far below the 50,000 appends a blob takes.

    AUDIT_CONTAINER_URL=https://<account>.blob.core.windows.net/audit

Any error raises: the gateway's call fails rather than going on without its record.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from typing import Any

try:
    from azure.core import MatchConditions
    from azure.core.exceptions import ResourceExistsError
except ImportError:  # tests, which pass their own container
    MatchConditions = None
    ResourceExistsError = FileExistsError


class AppendBlobSink:
    def __init__(self, container_url: str, prefix: str, credential: Any = None, container: Any = None) -> None:
        """`container` is a ContainerClient, for tests. Otherwise one is made from the URL with `credential`."""
        if container is None:
            try:
                from azure.storage.blob import ContainerClient
            except ImportError:
                raise SystemExit('The blob audit sink needs: pip install -e ".[azure]"') from None
            container = ContainerClient.from_container_url(container_url, credential=credential)
        self._container = container
        self._prefix = prefix.strip("/")
        self._ready: set[str] = set()
        self._lock = threading.Lock()

    def blob_name(self, when: datetime | None = None) -> str:
        day = (when or datetime.now(UTC)).strftime("%Y-%m-%d")
        return f"{self._prefix}/{day}.jsonl"

    def __call__(self, row: dict[str, Any]) -> None:
        line = (json.dumps(row, sort_keys=True, default=str) + "\n").encode()
        name = self.blob_name()
        with self._lock:
            blob = self._container.get_blob_client(name)
            if name not in self._ready:
                self._create(blob)
                self._ready.add(name)
            blob.append_block(line)

    @staticmethod
    def _create(blob: Any) -> None:
        """Create the day's blob unless it's there. Never overwrite: that's what the policy refuses anyway."""
        try:
            if MatchConditions is None:
                blob.create_append_blob()
            else:
                blob.create_append_blob(match_condition=MatchConditions.IfMissing)
        except ResourceExistsError:
            pass
