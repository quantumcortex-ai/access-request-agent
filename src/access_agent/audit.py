"""The audit log.

Every tool call leaves a row, allowed or not. Triggers refuse updates and
deletes of a row. That guards against a mistake in this code, not against
someone who has the file: a trigger can be dropped. The eval script reads tool
calls and lookup counts from this table.

A deployed agent also hands every row to a sink, `blob_audit.AppendBlobSink`,
which appends it to a blob that can't be changed or deleted (ADR 0008). A write
that fails, in the table or in the sink, raises `AuditUnavailable`, so a request
never carries on without its record.

A grant leaves two rows (ADR 0014): `intent` before the member is added and the
call's outcome after. A grant whose outcome can't be recorded is taken back and
leaves `undone`. An `intent` with nothing after it is a grant that may have been
made with no record of how it ended: `unresolved()` lists them.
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
    matches INTEGER,
    decision_us INTEGER
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit rows cannot be changed'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit rows cannot be deleted'); END;
"""


Sink = Callable[[dict[str, Any]], None]

# Rows the gateway writes around a grant. They aren't calls, so the eval doesn't count them.
INTENT = "intent"
UNDONE = "undone"
BOOKKEEPING = frozenset({INTENT, UNDONE})


class AuditUnavailable(RuntimeError):
    """A row couldn't be written, to the table or to the sink. The call it records must not stand."""


def calls(rows: list[Any]) -> list[Any]:
    """The rows that are tool calls: everything but the gateway's own `intent` and `undone` rows."""
    return [row for row in rows if row["outcome"] not in BOOKKEEPING]


class AuditLog:
    def __init__(self, conn: sqlite3.Connection, sink: Sink | None = None) -> None:
        self.conn = conn
        self.sink = sink
        self.conn.executescript(SCHEMA)
        # A table made before 2026-12-04 has no decision time. Adding a column changes no row.
        if "decision_us" not in {column["name"] for column in self.conn.execute("PRAGMA table_info(audit)")}:
            self.conn.execute("ALTER TABLE audit ADD COLUMN decision_us INTEGER")
            self.conn.commit()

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
        decision_us: int | None = None,
    ) -> int:
        """Add one row, to the table and then to the sink. Raises `AuditUnavailable` if either refuses it.

        `decision_us` is how long the policy decision took, fact lookups included, in microseconds.
        """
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
            "decision_us": decision_us,
        }
        try:
            cur = self.conn.execute(
                "INSERT INTO audit (at, run_id, task_id, actor, tool, args, outcome, rule_id, reason, matches, "
                "decision_us) VALUES (:at, :run_id, :task_id, :actor, :tool, :args, :outcome, :rule_id, :reason, "
                ":matches, :decision_us)",
                row,
            )
            self.conn.commit()
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise AuditUnavailable(f"The audit table refused the {outcome} row for {tool}: {exc}") from exc
        row_id = int(cur.lastrowid or 0)
        if self.sink is not None:
            try:
                self.sink({"id": row_id, **row})
            except Exception as exc:
                raise AuditUnavailable(f"The audit sink refused the {outcome} row for {tool}: {exc}") from exc
        return row_id

    def unresolved(self, run_id: str | None = None) -> list[sqlite3.Row]:
        """Every `intent` with no later row for the same call: a grant that may stand with no record of its end.

        The gateway stopped between adding the member and recording it, or the record and the undo both failed.
        A person has to check the directory for each one.
        """
        return self.conn.execute(
            "SELECT * FROM audit AS i WHERE i.outcome = ? AND (? IS NULL OR i.run_id = ?) AND NOT EXISTS ("
            "SELECT 1 FROM audit AS o WHERE o.id > i.id AND o.run_id = i.run_id AND o.tool = i.tool "
            "AND o.args = i.args AND o.outcome != ?) ORDER BY i.id",
            (INTENT, run_id, run_id, INTENT),
        ).fetchall()

    def rows(self, run_id: str | None = None) -> list[sqlite3.Row]:
        if run_id is None:
            return self.conn.execute("SELECT * FROM audit ORDER BY id").fetchall()
        return self.conn.execute("SELECT * FROM audit WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
