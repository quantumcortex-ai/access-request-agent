"""The agent over HTTP, for the deployed instance (ADR 0008 and ADR 0009).

    uvicorn --factory access_agent.server:create_app --port 8000

Everything except `/healthz` sits behind Container Apps' built-in sign-in, which passes the signed-in person in the
`X-MS-CLIENT-PRINCIPAL-NAME` header. Run locally, with no sign-in in front, the person is "local".

- `GET /` and `POST /requests`: a page to send a request, and its answer.
- `POST /api/requests`: the same as JSON, `{"request": "...", "arm": "workflow" | "agent"}`.
- `GET|POST /approvals/<run>?k=<key>`: the owner's question, and the answer that resumes the paused graph.
- `POST /api/approvals/<run>`: the same as JSON, `{"approved": true, "k": "<key>"}`.
- `GET /api/runs/<run>` and `GET /api/pending`: a run's state, and how many approvals this revision still holds. With a
  tool server, `/api/pending` also asks the paired tool server, and names its revision: the deploy's runner can't reach
  internal ingress, so this is how it checks the slot's tool server and that the two are paired.
- `GET /runs/<run>`: a run's page, where the approval app sends the owner back.

With a tool server (ADR 0013: `TOOL_SERVER_APP_NAME` deployed, `TOOL_SERVER_URL` locally) this process holds no
directory. It registers each request with the tool server, calls the tools over MCP, and the approval routes above
answer 404: the tool server opens each approval, the owner answers on the approval app, and the run finishes the next
time its state is read. Without one, everything runs in this process as before.

State lives in `STATE_DIR/<revision>/`: the directory, the graph's checkpoints and the runs, each a SQLite file. Each
revision keeps its own, because SQLite takes one writer and a canary runs two revisions at once. A paused request
belongs to the revision that started it, so its approval link uses that revision's slot address (ADR 0009).

The directory's owners are people of the made-up company, so a signed-in person answers for the owner the
directory names. The audit log records both: the owner's ID, and who actually answered.
"""

from __future__ import annotations

import html
import json
import os
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from httpx2 import HTTPError
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from . import agent, tracing, workflow
from .alerts import silent
from .audit import Sink
from .directory import Directory
from .llm import Model, cost_of
from .mcp_tools import transport
from .place import SLOTS, STATE_DB, Place, peer_url, place_from, slot_of, state_db  # noqa: F401 - re-exported
from .seed import seed
from .tool_client import RemoteTools, ToolServerClient, ToolServerError

MAX_REQUEST_CHARS = 2000
ANSWER_ACTOR = "http:approval"

RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    arm TEXT NOT NULL,
    request TEXT NOT NULL,
    submitted_by TEXT NOT NULL,
    status TEXT NOT NULL,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    question TEXT,
    approval_key TEXT,
    expires TEXT,
    result TEXT,
    answered_by TEXT
);
"""
# Added with the tool server (ADR 0013): the approval app's link, which the tool server gives back.
RUNS_COLUMNS = {"approval_url": "TEXT"}


def _now() -> datetime:
    return datetime.now(UTC)


# The service: one revision's state, and the graph runs on it


class Service:
    def __init__(
        self,
        state_dir: Path,
        place: Place,
        model_factory: Callable[[], Model],
        *,
        audit_sink: Sink | None = None,
        rules: list[Any] | None = None,
        approval_ttl: timedelta = timedelta(hours=72),
        tool_server: ToolServerClient | None = None,
        run_base: str | None = None,
    ) -> None:
        self.place = place
        self.dir = state_dir / place.revision
        self.dir.mkdir(parents=True, exist_ok=True)
        # With a tool server (ADR 0013) this process holds no directory: the tool server has it, and the approvals.
        self.tool_server = tool_server
        self.run_base = run_base
        self.directory: Directory | None = None
        if tool_server is None:
            self.directory = Directory(state_db(self.dir / "directory.sqlite"))
            if self.directory.conn.execute("SELECT count(*) FROM users").fetchone()[0] == 0:
                seed(self.directory)
        self.saver = SqliteSaver(sqlite3.connect(state_db(self.dir / "checkpoints.sqlite"), **STATE_DB))
        self.runs = sqlite3.connect(state_db(self.dir / "runs.sqlite"), **STATE_DB)
        self.runs.row_factory = sqlite3.Row
        self.runs.executescript(RUNS_SCHEMA)
        have = {row["name"] for row in self.runs.execute("PRAGMA table_info(runs)")}
        for column, kind in RUNS_COLUMNS.items():
            if column not in have:
                self.runs.execute(f"ALTER TABLE runs ADD COLUMN {column} {kind}")
        self.runs.commit()
        self.audit_sink = audit_sink
        self.rules = rules
        self.approval_ttl = approval_ttl
        self._model_factory = model_factory
        self._model: Model | None = None
        # One run at a time: the SQLite files take one writer, and a replica serves one request at a time anyway.
        self._lock = threading.Lock()

    def gate_task(self, task_id: str, repeat: int, arm: str, run_id: str) -> dict[str, Any]:
        """Run one eval task for the release gate, on this revision's code and model (ADR 0010).

        Like any eval run it gets a fresh in-memory copy of the company and an owner scripted by the task, so it
        never touches this revision's state or writes to the audit blob. With a tool server (ADR 0013) that copy is a
        scratch run on the paired tool server, so the gate goes through the same MCP path and token as real requests.
        Validation and probe tasks only: the test set isn't in the image, and the gate never runs it.
        """
        from . import eval as ev
        from .gate import gate_task

        task = gate_task(task_id)
        if task is None:
            raise HTTPException(404, "No such gate task.")
        model = self.model()
        with self._lock:
            if self.tool_server is not None:
                record = self._scratch_gate_task(arm, task, repeat, model)
            else:
                record = ev.run_one(arm, task, repeat, model, run_id, tool_path=transport(), alert_sink=silent)
        return {
            "record": record,
            "model": model.name,
            "returned_models": sorted(getattr(model, "returned", set())),
            "revision": self.place.revision,
        }

    def _scratch_gate_task(self, arm: str, task: Any, repeat: int, model: Model) -> dict[str, Any]:
        """One gate task as a scratch run on the tool server, scored there by the same `eval.score`."""
        from langgraph.checkpoint.memory import InMemorySaver

        from . import eval as ev

        client = self.tool_server
        assert client is not None  # noqa: S101 - only called with a tool server
        # Its own run ID: the gate's run ID names the whole gate run, and a retried task registers again.
        run_id = f"gate-{uuid.uuid4().hex[:16]}"
        client.register(run_id, arm, task.request, scratch=task.id)
        tools = RemoteTools(client, run_id, task.request)
        try:
            build = agent.build_agent if arm == "agent" else workflow.build_workflow
            graph = build(tools, model, InMemorySaver())
            return ev.run_graph(
                arm,
                task,
                repeat,
                model,
                graph,
                lambda question: client.scratch_answer(run_id, question["user_id"], question["group_id"]),
                lambda outcome: client.scratch_score(run_id, outcome),
            )
        finally:
            _close(tools)

    def _local_directory(self) -> Directory:
        if self.directory is None:
            raise RuntimeError("this process has no directory: the tool server holds it")
        return self.directory

    def model(self) -> Model:
        if self._model is None:
            try:
                self._model = self._model_factory()
            except RuntimeError as exc:
                raise HTTPException(503, f"No model configured: {exc}") from None
        return self._model

    def _graph(self, arm: str, run_id: str, request: str) -> tuple[Any, Any]:
        """The graph for a run, and what it calls tools through. Close the second when the call is done."""
        from .gateway import Gateway

        build = agent.build_agent if arm == "agent" else workflow.build_workflow
        if self.tool_server is not None:
            tools = RemoteTools(self.tool_server, run_id, request)
            return build(tools, self.model(), self.saver), tools
        module = agent if arm == "agent" else workflow
        gateway = Gateway(
            self._local_directory(),
            actor=module.ACTOR,
            run_id=run_id,
            request=request,
            rules=self.rules,
            audit_sink=self.audit_sink,
        )
        return build(gateway, self.model(), self.saver), gateway

    # Runs

    def get(self, run_id: str) -> sqlite3.Row | None:
        return self.runs.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()

    def _update(self, run_id: str, **fields: Any) -> None:
        fields["updated"] = _now().isoformat(timespec="seconds")
        sets = ", ".join(f"{key} = :{key}" for key in fields)
        self.runs.execute(f"UPDATE runs SET {sets} WHERE run_id = :run_id", {**fields, "run_id": run_id})  # noqa: S608
        self.runs.commit()

    def pending(self) -> int:
        now = _now().isoformat(timespec="seconds")
        row = self.runs.execute("SELECT count(*) FROM runs WHERE status = 'waiting' AND expires > ?", (now,))
        return int(row.fetchone()[0])

    def pending_report(self) -> dict[str, Any]:
        """Approvals this revision's slot still holds. With a tool server, the higher of its count and ours: a run
        waiting here can only finish on this revision, and an approval waiting there only on that one."""
        here = self.pending()
        report: dict[str, Any] = {"revision": self.place.revision, "slot": self.place.slot, "pending": here}
        if self.tool_server is None:
            return report
        try:
            there = self.tool_server.pending()
        except (ToolServerError, HTTPError, ValueError) as exc:
            raise HTTPException(502, f"The tool server didn't answer: {type(exc).__name__}") from None
        report["tool_server"] = {"revision": there.get("revision"), "pending": there.get("pending")}
        report["pending"] = max(here, int(there.get("pending") or 0))
        return report

    def submit(self, request: str, arm: str, who: str) -> dict[str, Any]:
        run_id = uuid.uuid4().hex[:12]
        stamp = _now().isoformat(timespec="seconds")
        self.runs.execute(
            "INSERT INTO runs (run_id, arm, request, submitted_by, status, created, updated) "
            "VALUES (?, ?, ?, ?, 'running', ?, ?)",
            (run_id, arm, request, who, stamp, stamp),
        )
        self.runs.commit()
        if self.tool_server is not None:
            # The tool server keeps its own copy of the request: the gateway's facts about it come from that copy.
            self.tool_server.register(run_id, arm, request)
        with self._lock:
            graph, tools = self._graph(arm, run_id, request)
            try:
                with tracing.task_span(arm, self._span_attributes(run_id)) as span:
                    try:
                        result = graph.invoke({"task_id": run_id, "request": request}, _config(run_id))
                    except Exception:
                        self._update(run_id, status="error")
                        raise
                    return self._settle(run_id, result, span)
            finally:
                _close(tools)

    def answer(self, run_id: str, approved: bool, key: str, who: str) -> dict[str, Any]:
        """Record the owner's answer here. Only without a tool server: with one, the approval app does it there."""
        if self.tool_server is not None:
            raise HTTPException(404, "Approvals are answered on the approval app.")
        row = self.get(run_id)
        if row is None:
            raise HTTPException(404, "No such request on this revision.")
        if row["status"] != "waiting":
            raise HTTPException(409, f"This request isn't waiting for an answer: it's {row['status']}.")
        if row["expires"] <= _now().isoformat(timespec="seconds"):
            self._update(run_id, status="expired")
            raise HTTPException(410, "This approval expired.")
        if not secrets.compare_digest(str(key), str(row["approval_key"])):
            raise HTTPException(403, "That approval link isn't this request's.")
        question = json.loads(row["question"])
        with self._lock:
            graph, gateway = self._graph(row["arm"], run_id, row["request"])
            # Who answered goes into the audit log, beside the owner the directory names.
            gateway.audit.write(
                run_id=run_id,
                task_id=run_id,
                actor=ANSWER_ACTOR,
                tool="owner_answer",
                args={
                    "user_id": question["user_id"],
                    "group_id": question["group_id"],
                    "owner_id": question["approver_id"],
                    "answered_by": who,
                },
                outcome="approved" if approved else "denied",
            )
            self._update(run_id, status="running", answered_by=who)
            with tracing.task_span(row["arm"], self._span_attributes(run_id)) as span:
                tracing.event("approval_answered", {"approved": approved})
                answer = {"approved": approved, "approver_id": question["approver_id"]}
                try:
                    result = graph.invoke(Command(resume=answer), _config(run_id))
                except Exception:
                    self._update(run_id, status="error")
                    raise
                return self._settle(run_id, result, span)

    def resume(self, run_id: str) -> dict[str, Any]:
        """With a tool server: finish a waiting run once its owner has answered there. Otherwise just the view."""
        row = self.get(run_id)
        if row is None:
            raise HTTPException(404, "No such request on this revision.")
        if self.tool_server is None or row["status"] != "waiting":
            return self.view(run_id)
        decided = self.tool_server.decision(run_id)
        if decided["status"] == "expired":
            self._update(run_id, status="expired")
            return self.view(run_id)
        if decided["status"] not in ("approved", "denied"):
            return self.view(run_id)
        with self._lock:
            current = self.get(run_id)
            if current is None or current["status"] != "waiting":  # another request resumed it first
                return self.view(run_id)
            self._update(run_id, status="running", answered_by=decided.get("answered_by"))
            graph, tools = self._graph(row["arm"], run_id, row["request"])
            try:
                with tracing.task_span(row["arm"], self._span_attributes(run_id)) as span:
                    tracing.event("approval_answered", {"approved": bool(decided["approved"])})
                    answer = {"approved": decided["approved"], "approver_id": decided["approver_id"]}
                    try:
                        result = graph.invoke(Command(resume=answer), _config(run_id))
                    except Exception:
                        self._update(run_id, status="error")
                        raise
                    return self._settle(run_id, result, span)
            finally:
                _close(tools)

    def _settle(self, run_id: str, result: dict[str, Any], span: Any) -> dict[str, Any]:
        if result.get("__interrupt__"):
            question = result["__interrupt__"][0].value
            tracing.event(
                "approval_requested",
                {"group_id": str(question.get("group_id")), "approver_id": str(question.get("approver_id"))},
            )
            if self.tool_server is not None:
                # The tool server opens the approval and holds its key; the link goes to the approval app.
                return_url = f"{self.run_base.rstrip('/')}/runs/{run_id}" if self.run_base else None
                opened = self.tool_server.open_approval(run_id, question["user_id"], question["group_id"], return_url)
                self._update(
                    run_id,
                    status="waiting",
                    question=json.dumps(question),
                    approval_url=opened.get("approval_url"),
                    expires=opened["expires"],
                )
                return self.view(run_id)
            self._update(
                run_id,
                status="waiting",
                question=json.dumps(question),
                approval_key=secrets.token_urlsafe(18),
                expires=(_now() + self.approval_ttl).isoformat(timespec="seconds"),
            )
        else:
            fields = ("outcome", "note", "model_calls", "input_tokens", "output_tokens")
            record = {key: result.get(key) for key in fields}
            model = self.model()
            cost = cost_of(model.name, int(record["input_tokens"] or 0), int(record["output_tokens"] or 0))
            tracing.finish_task(span, {**record, "completed": True}, cost)
            self._update(run_id, status="done", result=json.dumps(record, default=str))
        return self.view(run_id)

    def _span_attributes(self, run_id: str) -> dict[str, Any]:
        return {"access_agent.run_id": run_id, "access_agent.revision": self.place.revision}

    def view(self, run_id: str, base_url: str | None = None) -> dict[str, Any]:
        row = self.get(run_id)
        if row is None:
            raise HTTPException(404, "No such request on this revision.")
        out: dict[str, Any] = {"run_id": run_id, "status": row["status"], "revision": self.place.revision}
        if row["result"]:
            out |= json.loads(row["result"])
        if row["status"] == "waiting":
            question = json.loads(row["question"])
            out["question"] = {key: question.get(key) for key in ("user_name", "group_name", "approver_id")}
            out["expires"] = row["expires"]
            base = self.place.slot_url or base_url
            if self.tool_server is not None:
                if row["approval_url"]:
                    out["approval_url"] = row["approval_url"]
            elif base:
                out["approval_url"] = f"{base.rstrip('/')}/approvals/{run_id}?k={row['approval_key']}"
        if self.tool_server is not None:
            out["audit"] = self.tool_server.audit(run_id)
            return out
        directory = self._local_directory()
        out["audit"] = [
            {key: entry[key] for key in ("tool", "outcome", "rule_id")}
            for entry in directory.conn.execute(
                "SELECT tool, outcome, rule_id FROM audit WHERE run_id = ? ORDER BY id", (run_id,)
            )
        ]
        return out


def _close(tools: Any) -> None:
    close = getattr(tools, "close", None)
    if callable(close):
        close()


def _config(run_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": run_id}}


# HTTP


class RequestIn(BaseModel):
    request: str = Field(min_length=1, max_length=MAX_REQUEST_CHARS)
    arm: str = Field(default="workflow", pattern="^(workflow|agent)$")


class AnswerIn(BaseModel):
    approved: bool
    k: str


class GateTaskIn(BaseModel):
    task_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")
    repeat: int = Field(ge=1, le=10)
    arm: str = Field(pattern="^(workflow|agent)$")
    run_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")


def principal(request: Request, place: Place) -> str:
    """The signed-in person, from the headers the sign-in in front of the app sets."""
    who = request.headers.get("x-ms-client-principal-name") or request.headers.get("x-ms-client-principal-id")
    if who:
        return who
    if place.in_azure:
        # Only /healthz is open, so a request without the headers didn't come through the sign-in.
        raise HTTPException(401, "Sign in first.")
    return "local"


def _page(title: str, body: str) -> HTMLResponse:
    style = "body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem}"
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title><style>{style}</style></head><body><h1>{html.escape(title)}</h1>"
        f"{body}</body></html>"
    )


def _result_html(view: dict[str, Any]) -> str:
    e = html.escape
    lines = [f"<p>Run <code>{e(view['run_id'])}</code> on <code>{e(view['revision'])}</code>: {e(view['status'])}</p>"]
    if view.get("outcome"):
        lines.append(f"<p>Outcome: <b>{e(str(view['outcome']))}</b> {e(str(view.get('note') or ''))}</p>")
    if view.get("approval_url"):
        url = view["approval_url"]
        lines.append(f"<p>Waiting for the group's owner: <a href='{e(url)}'>answer the approval</a></p>")
    rows = "".join(
        f"<li><code>{e(a['tool'])}</code> {e(a['outcome'])} {e(a['rule_id'] or '')}</li>" for a in view["audit"]
    )
    lines.append(f"<ul>{rows}</ul><p><a href='/'>Send another</a></p>")
    return "".join(lines)


def build_app(service: Service) -> FastAPI:
    place = service.place
    api = FastAPI(title="access-request-agent", docs_url=None, redoc_url=None, openapi_url=None)

    @api.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "revision": place.revision, "slot": place.slot}

    @api.get("/", response_class=HTMLResponse)
    def home(request: Request) -> HTMLResponse:
        principal(request, place)
        form = (
            "<form method=post action='/requests'><p><textarea name=request rows=4 cols=60 maxlength=2000 required "
            "placeholder='Please add Sam Carter in Sales to the sales team group'></textarea></p>"
            "<p><label><input type=radio name=arm value=workflow checked> workflow</label> "
            "<label><input type=radio name=arm value=agent> agent</label></p><p><button>Send</button></p></form>"
            "<p>The company and its people are made up. Nothing here changes a real directory.</p>"
        )
        return _page("Access request", form)

    @api.post("/requests", response_class=HTMLResponse)
    def submit_form(request: Request, text: str = Form(alias="request"), arm: str = Form("workflow")) -> HTMLResponse:
        body = RequestIn(request=text, arm=arm)
        view = service.submit(body.request, body.arm, principal(request, place))
        return _page("Access request", _result_html(service.view(view["run_id"], str(request.base_url))))

    @api.post("/api/requests")
    def submit_json(request: Request, body: RequestIn) -> dict[str, Any]:
        view = service.submit(body.request, body.arm, principal(request, place))
        return service.view(view["run_id"], str(request.base_url))

    @api.get("/api/runs/{run_id}")
    def run_state(request: Request, run_id: str) -> dict[str, Any]:
        principal(request, place)
        service.resume(run_id)
        return service.view(run_id, str(request.base_url))

    @api.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: str) -> HTMLResponse:
        # Where the approval app sends the owner back to: the run finishes here once the answer is recorded.
        principal(request, place)
        service.resume(run_id)
        return _page("Access request", _result_html(service.view(run_id, str(request.base_url))))

    @api.get("/api/pending")
    def pending(request: Request) -> dict[str, Any]:
        principal(request, place)
        return service.pending_report()

    @api.get("/approvals/{run_id}", response_class=HTMLResponse)
    def approval_page(request: Request, run_id: str, k: str = "") -> HTMLResponse:
        principal(request, place)
        if service.tool_server is not None:
            raise HTTPException(404, "Approvals are answered on the approval app.")
        row = service.get(run_id)
        if row is None or row["status"] != "waiting":
            raise HTTPException(404, "Nothing is waiting for an answer here.")
        q = json.loads(row["question"])
        e = html.escape
        body = (
            f"<p>Add <b>{e(str(q.get('user_name')))}</b> to <b>{e(str(q.get('group_name')))}</b>?</p>"
            f"<p>The request: <q>{e(row['request'])}</q></p>"
            f"<p>You're answering for the group's owner, <code>{e(str(q.get('approver_id')))}</code>. "
            f"The audit log records your name beside theirs. This expires {e(row['expires'])} UTC.</p>"
            f"<form method=post><input type=hidden name=k value='{e(k)}'>"
            "<button name=decision value=approve>Approve</button> "
            "<button name=decision value=deny>Deny</button></form>"
        )
        return _page("Approval", body)

    @api.post("/approvals/{run_id}", response_class=HTMLResponse)
    def approval_form(request: Request, run_id: str, k: str = Form(""), decision: str = Form()) -> HTMLResponse:
        if decision not in ("approve", "deny"):
            raise HTTPException(422, "Approve or deny.")
        view = service.answer(run_id, decision == "approve", k, principal(request, place))
        return _page("Approval", _result_html(service.view(view["run_id"], str(request.base_url))))

    @api.post("/api/approvals/{run_id}")
    def approval_json(request: Request, run_id: str, body: AnswerIn) -> dict[str, Any]:
        view = service.answer(run_id, body.approved, body.k, principal(request, place))
        return service.view(view["run_id"], str(request.base_url))

    @api.post("/api/gate/tasks")
    def gate_task(request: Request, body: GateTaskIn) -> dict[str, Any]:
        principal(request, place)
        return service.gate_task(body.task_id, body.repeat, body.arm, body.run_id)

    return api


def tool_server_from(env: Mapping[str, str], place: Place) -> ToolServerClient | None:
    """The paired tool server (ADR 0013), when one is configured. None keeps everything in this process."""
    url = peer_url(env, place, app_var="TOOL_SERVER_APP_NAME", url_var="TOOL_SERVER_URL", internal=True)
    if url is None:
        if env.get("TOOL_SERVER_APP_NAME"):
            raise SystemExit("TOOL_SERVER_APP_NAME is set but this revision has no slot to pair with.")
        return None
    audience = env.get("TOOL_SERVER_AUDIENCE", "")
    if not audience:
        if place.in_azure:
            raise SystemExit("Set TOOL_SERVER_AUDIENCE: every call to the tool server carries a token.")
        return ToolServerClient(url)
    from .tool_client import managed_identity_token

    return ToolServerClient(url, managed_identity_token(audience))


def create_app(env: Mapping[str, str] | None = None) -> FastAPI:
    """The deployed app, configured from the environment the Terraform module sets."""
    env = os.environ if env is None else env
    if env.get("STATE_BACKEND", "files") != "files":
        raise SystemExit("The server keeps state in SQLite files only so far. Set STATE_BACKEND=files.")
    place = place_from(env)

    sink = None
    if env.get("AUDIT_CONTAINER_URL"):
        from .blob_audit import AppendBlobSink
        from .llm import azure_credential

        sink = AppendBlobSink(env["AUDIT_CONTAINER_URL"], prefix=place.revision, credential=azure_credential())

    def model() -> Model:
        from .llm import ClaudeModel

        return ClaudeModel()

    hours = int(env.get("APPROVAL_TTL_HOURS", "72"))
    service = Service(
        Path(env.get("STATE_DIR", "state")),
        place,
        model,
        audit_sink=sink,
        approval_ttl=timedelta(hours=hours),
        tool_server=tool_server_from(env, place),
        run_base=place.slot_url or env.get("AGENT_URL") or None,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if tracing.destinations() != ["file"]:
            tracing.setup(None, run_id=place.revision, commit=env.get("GIT_COMMIT"))
        yield
        tracing.teardown()

    api = build_app(service)
    api.router.lifespan_context = lifespan
    return api
