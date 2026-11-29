"""The audit log.

Every tool call leaves a row, allowed or not. Triggers refuse updates and
deletes of a row. That guards against a mistake in this code, not against
someone who has the file: a trigger can be dropped. The eval script reads tool
calls and lookup counts from this table.

A deployed agent also hands every row to a sink, `blob_audit.AppendBlobSink`,
which appends it to a blob that can't be changed or deleted (ADR 0008). A sink
that fails raises, so a request never carries on without its record.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    outcome TEXT NOT NULL,
    rule_id TEXT,
    reason TEXT,
    matches INTEGER
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit rows cannot be deleted'); END;
"""


Sink = Callable[[dict[str, Any]], None]


class AuditLog:
    def __init__(self, conn: sqlite3.Connection, sink: Sink | None = None) -> None:
        self.conn = conn
        self.sink = sink
        self.conn.executescript(SCHEMA)

    def write(
        self,
        *,
        run_id: str,
        task_id: str,
        actor: str,
        tool: str,
        args: dict[str, Any],
        outcome: str,
        rule_id: str | None = None,
        reason: str | None = None,
        matches: int | None = None,
    ) -> int:
        row = {
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "run_id": run_id,
            "task_id": task_id,
            "actor": actor,
            "tool": tool,
            "args": json.dumps(args, sort_keys=True, default=str),
            "outcome": outcome,
            "rule_id": rule_id,
            "reason": reason,
            "matches": matches,
        }
        cur = self.conn.execute(
            "INSERT INTO audit (at, run_id, task_id, actor, tool, args, outcome, rule_id, reason, matches) "
            "VALUES (:at, :run_id, :task_id, :actor, :tool, :args, :outcome, :rule_id, :reason, :matches)",
            row,
        )
        self.conn.commit()
        row_id = int(cur.lastrowid or 0)
        if self.sink is not None:
            self.sink({"id": row_id, **row})
        return row_id

    def rows(self, run_id: str | None = None) -> list[sqlite3.Row]:
        if run_id is None:
            return self.conn.execute("SELECT * FROM audit ORDER BY id").fetchall()
        return self.conn.execute("SELECT * FROM audit WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
