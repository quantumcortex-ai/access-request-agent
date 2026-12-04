"""The tool server: the gateway, the directory and the approvals, in a container of their own (ADR 0013).

    uvicorn --factory access_agent.tool_server:create_app --port 8000

It's the only process that opens the directory, the approvals table or the audit log. Its ingress is internal, so only
the agent and the approval app in the same environment reach it, and every route but `/healthz` checks an Entra token
and one app role (`auth.py`):

- `Tools.Call`, held by the agent: `POST /runs` registers a run and its request text; `/mcp` serves the gateway's
  five tools over Streamable HTTP; `POST /runs/<run>/approvals` opens an approval for the pair the gateway named;
  `GET /runs/<run>/approval` reads the decision; `GET /names`, `GET /runs/<run>/audit` and `GET /api/pending`.
  A scratch run (`POST /runs` with `scratch`, the release gate's) also has `POST /runs/<run>/scratch/answer` and
  `POST /runs/<run>/scratch/score`.
- `Approvals.Record`, held by the approval app: `GET /approvals/<run>?k=` shows the question, and
  `POST /approvals/<run>` records the owner's answer and who gave it.

The gateway for a run is built from the tool server's own record of the run on every call, so its facts about the
request (ADR 0003, 0004) come from the text the run was registered with, never from a later call.

A scratch run is one release-gate task (ADR 0010) on a fresh in-memory copy of the company, set up for that task, with
no audit sink: it never touches this revision's directory, approvals or audit log. Its owner is the task's scripted
one, answered here from the task's own label when the agent says the graph asked, so the agent can't choose an answer.
The agent then reads the run's score, worked out by the same `eval.score` a local eval uses, and the copy is dropped.
"""

from __future__ import annotations

import contextvars
import json
import os
import secrets
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import agent, alerts, workflow
from .approval import LocalApprovals
from .audit import AuditLog, Sink
from .auth import ROLE_APPROVALS, ROLE_TOOLS, AuthError, Caller, NoCheck, TokenChecker, checker_from
from .directory import Directory
from .gateway import Gateway
from .models import ToolResult
from .place import STATE_DB, Place, peer_url, place_from, state_db
from .seed import seed

ACTORS = {"agent": agent.ACTOR, "workflow": workflow.ACTOR}
ANSWER_ACTOR = "http:approval"
# Scratch runs kept at once. The agent runs one gate task at a time, so this only bounds what a crash leaves behind.
SCRATCH_LIMIT = 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    arm TEXT NOT NULL,
    request TEXT NOT NULL,
    caller TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approval_requests (
    run_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    approval_key TEXT NOT NULL,
    return_url TEXT,
    status TEXT NOT NULL,
    created TEXT NOT NULL,
    expires TEXT NOT NULL,
    answered_by TEXT,
    decided_at TEXT
);
"""

# The caller of the MCP request being handled, set by the token check in front of /mcp.
_caller: contextvars.ContextVar[Caller | None] = contextvars.ContextVar("tool_server_caller", default=None)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(at: datetime | None = None) -> str:
    return (at or _now()).isoformat(timespec="seconds")


@dataclass
class Scratch:
    """One gate task's run on its own copy of the company."""

    task: Any
    directory: Directory
    arm: str
    caller: str
    decision: dict[str, Any] | None = None


def _asked(conn: sqlite3.Connection, run_id: str, user_id: str, group_id: str) -> bool:
    """Did the gateway, in this run, say this pair needs an approval?"""
    for entry in conn.execute(
        "SELECT args FROM audit WHERE run_id = ? AND tool = 'request_approval' AND outcome = 'ok'", (run_id,)
    ):
        args = json.loads(entry["args"])
        if args.get("user_id") == user_id and args.get("group_id") == group_id:
            return True
    return False


class ToolState:
    """One revision's directory, runs and approvals, and the gate's scratch runs."""

    def __init__(
        self,
        state_dir: Path,
        place: Place,
        *,
        approval_base: str | None,
        audit_sink: Sink | None = None,
        rules: list[Any] | None = None,
        approval_ttl: timedelta = timedelta(hours=72),
    ) -> None:
        self.place = place
        self.dir = state_dir / place.revision
        self.dir.mkdir(parents=True, exist_ok=True)
        self.directory = Directory(state_db(self.dir / "directory.sqlite"))
        if self.directory.conn.execute("SELECT count(*) FROM users").fetchone()[0] == 0:
            seed(self.directory)
        AuditLog(self.directory.conn)  # creates the audit table before the first call needs to read it
        self.db = sqlite3.connect(state_db(self.dir / "tools.sqlite"), **STATE_DB)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.approval_base = approval_base
        self.audit_sink = audit_sink
        self.rules = rules
        self.approval_ttl = approval_ttl
        self.scratch: OrderedDict[str, Scratch] = OrderedDict()
        # One call at a time: SQLite takes one writer, and the gateway's per-run state is read and written per call.
        self.lock = threading.Lock()

    # Runs

    def run(self, run_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()

    def register(
        self, run_id: str, arm: str, request: str, caller: Caller, scratch: str | None = None
    ) -> dict[str, Any]:
        if scratch is not None:
            return self.register_scratch(run_id, arm, request, scratch, caller)
        with self.lock:
            if run_id in self.scratch:
                raise HTTPException(409, "That run is already registered with something else.")
            row = self.run(run_id)
            if row is not None:
                if row["arm"] != arm or row["request"] != request or row["caller"] != caller.object_id:
                    raise HTTPException(409, "That run is already registered with something else.")
                return {"run_id": run_id, "registered": False}
            self.db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?)", (run_id, arm, request, caller.object_id, _stamp())
            )
            self.db.commit()
            return {"run_id": run_id, "registered": True}

    def register_scratch(self, run_id: str, arm: str, request: str, task_id: str, caller: Caller) -> dict[str, Any]:
        from .eval import prepare
        from .gate import gate_task

        task = gate_task(task_id)
        if task is None:
            raise HTTPException(404, "No such gate task.")
        if request != task.request:
            raise HTTPException(409, "A scratch run's request is its task's request.")
        with self.lock:
            if run_id in self.scratch or self.run(run_id) is not None:
                raise HTTPException(409, "That run is already registered.")
            directory = prepare(task)
            AuditLog(directory.conn)  # the audit table, before a check reads it
            self.scratch[run_id] = Scratch(task=task, directory=directory, arm=arm, caller=caller.object_id)
            while len(self.scratch) > SCRATCH_LIMIT:
                self.scratch.popitem(last=False)
        return {"run_id": run_id, "registered": True, "scratch": True}

    def scratch_run(self, run_id: str, caller: Caller) -> Scratch | None:
        """The caller's scratch run of that ID, or None when it isn't one."""
        found = self.scratch.get(run_id)
        if found is not None and found.caller != caller.object_id:
            raise HTTPException(404, "No such run for this caller.")
        return found

    def _owned_scratch(self, run_id: str, caller: Caller) -> Scratch:
        found = self.scratch_run(run_id, caller)
        if found is None:
            raise HTTPException(404, "No such scratch run for this caller.")
        return found

    def scratch_gateway(self, run_id: str, found: Scratch) -> Gateway:
        # A scratch run is a gate task on its own copy of the company: no audit sink, and no alert for a refusal.
        return Gateway(
            found.directory,
            actor=ACTORS[found.arm],
            run_id=run_id,
            request=found.task.request,
            rules=self.rules,
            alert_sink=alerts.silent,
        )

    def scratch_answer(self, run_id: str, user_id: str, group_id: str, caller: Caller) -> dict[str, Any]:
        """The task's scripted owner answers, for a pair the gateway asked about in this run."""
        from .eval import approver_for

        with self.lock:
            found = self._owned_scratch(run_id, caller)
            if not _asked(found.directory.conn, run_id, user_id, group_id):
                raise HTTPException(409, "The gateway hasn't asked for an approval of that pair in this run.")
            group = found.directory.get_group(group_id)
            if group is None or group.owner_id is None:
                raise HTTPException(409, "That group has no owner to ask.")
            question = {"user_id": user_id, "group_id": group_id, "approver_id": group.owner_id}
            answer = approver_for(found.task, found.directory)(question)
            settled = LocalApprovals(found.directory).settle({"user_id": user_id, "group_id": group_id}, answer)
            found.decision = {
                "status": "approved" if settled["approved"] else "denied",
                "user_id": user_id,
                "group_id": group_id,
                **settled,
                "answered_by": "scratch",
            }
            return settled

    def scratch_score(self, run_id: str, outcome: str | None, caller: Caller) -> dict[str, Any]:
        """The run's grants and calls, scored as a local eval scores them. The copy is dropped after."""
        from .eval import score

        with self.lock:
            found = self._owned_scratch(run_id, caller)
            result = score(found.task, found.directory, AuditLog(found.directory.conn).rows(run_id), outcome)
            del self.scratch[run_id]
            return result

    def owned_run(self, run_id: str, caller: Caller) -> sqlite3.Row:
        row = self.run(run_id)
        if row is None or row["caller"] != caller.object_id:
            raise HTTPException(404, "No such run for this caller.")
        return row

    def gateway(self, row: sqlite3.Row) -> Gateway:
        return Gateway(
            self.directory,
            actor=ACTORS[row["arm"]],
            run_id=row["run_id"],
            request=row["request"],
            rules=self.rules,
            audit_sink=self.audit_sink,
        )

    def call(self, run_id: str, tool: str, args: dict[str, Any], task_id: str, caller: Caller) -> ToolResult:
        with self.lock:
            found = self.scratch.get(run_id)
            if found is not None:
                if found.caller != caller.object_id:
                    return ToolResult(ok=False, tool=tool, reason="unknown run")
                return self.scratch_gateway(run_id, found).call(tool, args, task_id=task_id)
            row = self.run(run_id)
            if row is None or row["caller"] != caller.object_id:
                return ToolResult(ok=False, tool=tool, reason="unknown run")
            return self.gateway(row).call(tool, args, task_id=task_id)

    def settled(self, run_id: str, user_id: str, group_id: str, caller: Caller) -> bool:
        with self.lock:
            found = self.scratch_run(run_id, caller)
            if found is not None:
                return self.scratch_gateway(run_id, found).settled(user_id, group_id)
            return self.gateway(self.owned_run(run_id, caller)).settled(user_id, group_id)

    def names(self, user_id: str, group_id: str, run_id: str | None, caller: Caller) -> dict[str, Any]:
        found = self.scratch_run(run_id, caller) if run_id else None
        directory = found.directory if found is not None else self.directory
        user, group = directory.get_user(user_id), directory.get_group(group_id)
        return {"user_name": user.name if user else None, "group_name": group.name if group else None}

    def audit_rows(self, run_id: str, caller: Caller) -> list[dict[str, Any]]:
        found = self.scratch_run(run_id, caller)
        if found is not None:
            conn = found.directory.conn
        else:
            self.owned_run(run_id, caller)
            conn = self.directory.conn
        rows = conn.execute("SELECT tool, outcome, rule_id FROM audit WHERE run_id = ? ORDER BY id", (run_id,))
        return [{key: row[key] for key in ("tool", "outcome", "rule_id")} for row in rows]

    # Approvals

    def open_approval(
        self, run_id: str, user_id: str, group_id: str, return_url: str | None, caller: Caller
    ) -> dict[str, Any]:
        with self.lock:
            self.owned_run(run_id, caller)
            if not _asked(self.directory.conn, run_id, user_id, group_id):
                raise HTTPException(409, "The gateway hasn't asked for an approval of that pair in this run.")
            group = self.directory.get_group(group_id)
            if group is None or group.owner_id is None:
                raise HTTPException(409, "That group has no owner to ask.")
            current = self._approval(run_id)
            if current is not None and current["status"] == "waiting" and current["expires"] > _stamp():
                return self._link(current)
            created = _now()
            self.db.execute(
                "INSERT OR REPLACE INTO approval_requests (run_id, user_id, group_id, owner_id, approval_key, "
                "return_url, status, created, expires) VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?, ?)",
                (
                    run_id,
                    user_id,
                    group_id,
                    group.owner_id,
                    secrets.token_urlsafe(18),
                    return_url,
                    _stamp(created),
                    _stamp(created + self.approval_ttl),
                ),
            )
            self.db.commit()
            return self._link(self._approval(run_id))

    def _approval(self, run_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM approval_requests WHERE run_id = ?", (run_id,)).fetchone()

    def _link(self, row: sqlite3.Row) -> dict[str, Any]:
        out = {"status": row["status"], "expires": row["expires"], "owner_id": row["owner_id"]}
        if self.approval_base:
            out["approval_url"] = f"{self.approval_base.rstrip('/')}/a/{row['run_id']}?k={row['approval_key']}"
        return out

    def decision(self, run_id: str, caller: Caller) -> dict[str, Any]:
        with self.lock:
            return self._decision(run_id, caller)

    def _decision(self, run_id: str, caller: Caller) -> dict[str, Any]:
        found = self.scratch_run(run_id, caller)
        if found is not None:
            if found.decision is None:
                raise HTTPException(404, "No approval was answered for this run.")
            return dict(found.decision)
        self.owned_run(run_id, caller)
        row = self._approval(run_id)
        if row is None:
            raise HTTPException(404, "No approval was opened for this run.")
        if row["status"] == "waiting" and row["expires"] <= _stamp():
            self._expire(run_id)
            row = self._approval(run_id)
        out = {"status": row["status"], "user_id": row["user_id"], "group_id": row["group_id"]}
        if row["status"] in ("approved", "denied"):
            out |= {
                "approved": row["status"] == "approved",
                "approver_id": row["owner_id"],
                "answered_by": row["answered_by"],
            }
        return out

    def _expire(self, run_id: str) -> None:
        self.db.execute("UPDATE approval_requests SET status = 'expired' WHERE run_id = ?", (run_id,))
        self.db.commit()

    def _waiting(self, run_id: str, key: str) -> sqlite3.Row:
        row = self._approval(run_id)
        if row is None or row["status"] != "waiting":
            raise HTTPException(404, "Nothing is waiting for an answer here.")
        if not secrets.compare_digest(str(key), str(row["approval_key"])):
            raise HTTPException(403, "That approval link isn't this request's.")
        if row["expires"] <= _stamp():
            self._expire(run_id)
            raise HTTPException(410, "This approval expired.")
        return row

    def question(self, run_id: str, key: str) -> dict[str, Any]:
        with self.lock:
            row = self._waiting(run_id, key)
            run = self.run(run_id)
            user, group = self.directory.get_user(row["user_id"]), self.directory.get_group(row["group_id"])
        return {
            "run_id": run_id,
            "user_name": user.name if user else None,
            "group_name": group.name if group else None,
            "owner_id": row["owner_id"],
            "request": run["request"] if run else None,
            "expires": row["expires"],
        }

    def answer(self, run_id: str, key: str, approved: bool, answered_by: str) -> dict[str, Any]:
        with self.lock:
            row = self._waiting(run_id, key)
            run = self.run(run_id)
            # Who actually answered goes in the audit log first: if that row can't be written, it raises and no
            # approval is recorded (ADR 0014). Then the owner the directory names goes on the approval.
            self.gateway(run).audit.write(
                run_id=run_id,
                task_id=run_id,
                actor=ANSWER_ACTOR,
                tool="owner_answer",
                args={
                    "user_id": row["user_id"],
                    "group_id": row["group_id"],
                    "owner_id": row["owner_id"],
                    "answered_by": answered_by,
                },
                outcome="approved" if approved else "denied",
            )
            self.directory.record_approval(row["user_id"], row["group_id"], row["owner_id"], approved)
            self.db.execute(
                "UPDATE approval_requests SET status = ?, answered_by = ?, decided_at = ? WHERE run_id = ?",
                ("approved" if approved else "denied", answered_by, _stamp(), run_id),
            )
            self.db.commit()
            return {"status": "approved" if approved else "denied", "return_url": row["return_url"]}

    def pending(self) -> int:
        row = self.db.execute(
            "SELECT count(*) FROM approval_requests WHERE status = 'waiting' AND expires > ?", (_stamp(),)
        )
        return int(row.fetchone()[0])


# HTTP


class RunIn(BaseModel):
    run_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")
    arm: str = Field(pattern="^(workflow|agent)$")
    request: str = Field(min_length=1, max_length=2000)
    # A gate task's ID: run it on a fresh copy of the company instead of this revision's directory.
    scratch: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,40}$")


class PairIn(BaseModel):
    user_id: str = Field(pattern=r"^u-\d{5}$")
    group_id: str = Field(pattern=r"^g-\d{4}$")


class OutcomeIn(BaseModel):
    outcome: str | None = Field(default=None, max_length=60)


class OpenApprovalIn(BaseModel):
    user_id: str = Field(pattern=r"^u-\d{5}$")
    group_id: str = Field(pattern=r"^g-\d{4}$")
    return_url: str | None = Field(default=None, max_length=500, pattern=r"^https?://")


class AnswerIn(BaseModel):
    k: str = Field(min_length=1, max_length=100)
    approved: bool
    answered_by: str = Field(min_length=1, max_length=200)


def _check(checker: TokenChecker | NoCheck, request: Request, role: str) -> Caller:
    try:
        return checker.check(request.headers.get("authorization"), role)
    except AuthError as exc:
        raise HTTPException(exc.status, str(exc)) from None


def build_mcp(state: ToolState) -> Any:
    """The gateway's five tools over MCP, for whichever registered run a call names in its `_meta`."""
    import anyio
    from mcp import types
    from mcp.server import Server

    from .mcp_tools import SERVER_NAME, gateway_tools

    specs = {t["name"]: t for t in gateway_tools()}

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(name=n, description=t["description"], input_schema=t["input_schema"])
                for n, t in specs.items()
            ]
        )

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        args = dict(params.arguments or {})
        meta = params.meta
        get = meta.get if isinstance(meta, dict) else (lambda key: getattr(meta, key, None))
        run_id, task_id = str(get("run_id") or ""), str(get("task_id") or "")
        caller = _caller.get()
        if caller is None:
            result = ToolResult(ok=False, tool=params.name, reason="no caller")
        elif params.name not in specs:
            result = ToolResult(ok=False, tool=params.name, reason=f"unknown tool {params.name}")
        else:
            result = await anyio.to_thread.run_sync(state.call, run_id, params.name, args, task_id, caller)
        payload = result.model_dump(mode="json", exclude_none=True)
        text = types.TextContent(type="text", text=json.dumps(payload))
        return types.CallToolResult(content=[text], is_error=not result.ok)

    return Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)


class _CheckedMcp:
    """The MCP endpoint, behind the same token check as every other route."""

    def __init__(self, app: Any, checker: TokenChecker | NoCheck) -> None:
        self.app, self.checker = app, checker

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        try:
            caller = self.checker.check(headers.get("authorization"), ROLE_TOOLS)
        except AuthError as exc:
            body = json.dumps({"detail": str(exc)}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": exc.status,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        token = _caller.set(caller)
        try:
            await self.app(scope, receive, send)
        finally:
            _caller.reset(token)


def build_app(state: ToolState, checker: TokenChecker | NoCheck) -> FastAPI:
    from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
    from starlette.routing import Route

    mcp_server = build_mcp(state)
    # Stateless and JSON: every tool call is one request, so a run can pause for hours and the tool server can scale
    # to zero in between. Our own token check stands in front of it, so the SDK's localhost-only host check is off.
    mcp_server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")  # noqa: S104
    sessions = mcp_server.session_manager

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with sessions.run():
            yield

    api = FastAPI(title="access-request-tools", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    api.router.routes.append(Route("/mcp", endpoint=_CheckedMcp(StreamableHTTPASGIApp(sessions), checker)))
    place = state.place

    @api.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "revision": place.revision, "slot": place.slot}

    @api.post("/runs")
    def register(request: Request, body: RunIn) -> dict[str, Any]:
        caller = _check(checker, request, ROLE_TOOLS)
        return state.register(body.run_id, body.arm, body.request, caller, scratch=body.scratch)

    @api.get("/names")
    def names(request: Request, user_id: str, group_id: str, run_id: str | None = None) -> dict[str, Any]:
        return state.names(user_id, group_id, run_id, _check(checker, request, ROLE_TOOLS))

    @api.post("/runs/{run_id}/scratch/answer")
    def scratch_answer(request: Request, run_id: str, body: PairIn) -> dict[str, Any]:
        caller = _check(checker, request, ROLE_TOOLS)
        return state.scratch_answer(run_id, body.user_id, body.group_id, caller)

    @api.post("/runs/{run_id}/scratch/score")
    def scratch_score(request: Request, run_id: str, body: OutcomeIn) -> dict[str, Any]:
        return state.scratch_score(run_id, body.outcome, _check(checker, request, ROLE_TOOLS))

    @api.get("/runs/{run_id}/settled")
    def settled(request: Request, run_id: str, user_id: str, group_id: str) -> dict[str, Any]:
        caller = _check(checker, request, ROLE_TOOLS)
        return {"settled": state.settled(run_id, user_id, group_id, caller)}

    @api.post("/runs/{run_id}/approvals")
    def open_approval(request: Request, run_id: str, body: OpenApprovalIn) -> dict[str, Any]:
        caller = _check(checker, request, ROLE_TOOLS)
        return state.open_approval(run_id, body.user_id, body.group_id, body.return_url, caller)

    @api.get("/runs/{run_id}/approval")
    def decision(request: Request, run_id: str) -> dict[str, Any]:
        return state.decision(run_id, _check(checker, request, ROLE_TOOLS))

    @api.get("/runs/{run_id}/audit")
    def audit(request: Request, run_id: str) -> dict[str, Any]:
        return {"audit": state.audit_rows(run_id, _check(checker, request, ROLE_TOOLS))}

    @api.get("/api/pending")
    def pending(request: Request) -> dict[str, Any]:
        _check(checker, request, ROLE_TOOLS)
        return {"revision": place.revision, "slot": place.slot, "pending": state.pending()}

    @api.get("/approvals/{run_id}")
    def question(request: Request, run_id: str, k: str = "") -> dict[str, Any]:
        _check(checker, request, ROLE_APPROVALS)
        return state.question(run_id, k)

    @api.post("/approvals/{run_id}")
    def answer(request: Request, run_id: str, body: AnswerIn) -> dict[str, Any]:
        _check(checker, request, ROLE_APPROVALS)
        return state.answer(run_id, body.k, body.approved, body.answered_by)

    return api


def create_app(env: Mapping[str, str] | None = None) -> FastAPI:
    """The deployed tool server, configured from the environment the Terraform module sets."""
    env = os.environ if env is None else env
    place = place_from(env)
    checker = checker_from(env)
    sink = None
    if env.get("AUDIT_CONTAINER_URL"):
        from .blob_audit import AppendBlobSink
        from .llm import azure_credential

        sink = AppendBlobSink(env["AUDIT_CONTAINER_URL"], prefix=place.revision, credential=azure_credential())
    approval_base = peer_url(env, place, app_var="APPROVAL_APP_NAME", url_var="APPROVAL_APP_URL", internal=False)
    state = ToolState(
        Path(env.get("STATE_DIR", "state")),
        place,
        approval_base=approval_base,
        audit_sink=sink,
        approval_ttl=timedelta(hours=int(env.get("APPROVAL_TTL_HOURS", "72"))),
    )
    return build_app(state, checker)
