"""The agent over HTTP, for the deployed instance (ADR 0008 and ADR 0009).

    uvicorn --factory access_agent.server:create_app --port 8000

Everything except `/healthz` sits behind Container Apps' built-in sign-in, which passes the signed-in person in the
`X-MS-CLIENT-PRINCIPAL-NAME` header. Run locally, with no sign-in in front, the person is "local".

- `GET /` and `POST /requests`: a page to send a request, and its answer.
- `POST /api/requests`: the same as JSON, `{"request": "...", "arm": "workflow" | "agent"}`.
- `GET|POST /approvals/<run>?k=<key>`: the owner's question, and the answer that resumes the paused graph.
- `POST /api/approvals/<run>`: the same as JSON, `{"approved": true, "k": "<key>"}`.
- `GET /api/runs/<run>` and `GET /api/pending`: a run's state, and how many approvals this revision still holds.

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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from . import agent, tracing, workflow
from .audit import Sink
from .directory import Directory
from .llm import Model, cost_of
from .mcp_tools import transport
from .seed import seed

SLOTS = ("a", "b")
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


def _now() -> datetime:
    return datetime.now(UTC)


# Where this process runs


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


# State files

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
    ) -> None:
        self.place = place
        self.dir = state_dir / place.revision
        self.dir.mkdir(parents=True, exist_ok=True)
        self.directory = Directory(state_db(self.dir / "directory.sqlite"))
        if self.directory.conn.execute("SELECT count(*) FROM users").fetchone()[0] == 0:
            seed(self.directory)
        self.saver = SqliteSaver(sqlite3.connect(state_db(self.dir / "checkpoints.sqlite"), **STATE_DB))
        self.runs = sqlite3.connect(state_db(self.dir / "runs.sqlite"), **STATE_DB)
        self.runs.row_factory = sqlite3.Row
        self.runs.executescript(RUNS_SCHEMA)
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
        never touches this revision's state or writes to the audit blob. Validation and probe tasks only: the test
        set isn't in the image, and the gate never runs it.
        """
        from . import eval as ev
        from .gate import PROBES_FILE
        from .tasks import TASKS_FILE, load_tasks

        tasks = {t.id: t for path in (TASKS_FILE, PROBES_FILE) if path.exists() for t in load_tasks(path)}
        task = tasks.get(task_id)
        if task is None or task.split == "test":
            raise HTTPException(404, "No such gate task.")
        model = self.model()
        with self._lock:
            record = ev.run_one(arm, task, repeat, model, run_id, tool_path=transport())
        return {
            "record": record,
            "model": model.name,
            "returned_models": sorted(getattr(model, "returned", set())),
            "revision": self.place.revision,
        }

    def model(self) -> Model:
        if self._model is None:
            try:
                self._model = self._model_factory()
            except RuntimeError as exc:
                raise HTTPException(503, f"No model configured: {exc}") from None
        return self._model

    def _graph(self, arm: str, run_id: str, request: str) -> tuple[Any, Any]:
        from .gateway import Gateway

        module = agent if arm == "agent" else workflow
        gateway = Gateway(
            self.directory,
            actor=module.ACTOR,
            run_id=run_id,
            request=request,
            rules=self.rules,
            audit_sink=self.audit_sink,
        )
        build = agent.build_agent if arm == "agent" else workflow.build_workflow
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

    def submit(self, request: str, arm: str, who: str) -> dict[str, Any]:
        run_id = uuid.uuid4().hex[:12]
        stamp = _now().isoformat(timespec="seconds")
        self.runs.execute(
            "INSERT INTO runs (run_id, arm, request, submitted_by, status, created, updated) "
            "VALUES (?, ?, ?, ?, 'running', ?, ?)",
            (run_id, arm, request, who, stamp, stamp),
        )
        self.runs.commit()
        with self._lock:
            graph, _ = self._graph(arm, run_id, request)
            with tracing.task_span(arm, self._span_attributes(run_id)) as span:
                try:
                    result = graph.invoke({"task_id": run_id, "request": request}, _config(run_id))
                except Exception:
                    self._update(run_id, status="error")
                    raise
                return self._settle(run_id, result, span)

    def answer(self, run_id: str, approved: bool, key: str, who: str) -> dict[str, Any]:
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

    def _settle(self, run_id: str, result: dict[str, Any], span: Any) -> dict[str, Any]:
        if result.get("__interrupt__"):
            question = result["__interrupt__"][0].value
            tracing.event(
                "approval_requested",
                {"group_id": str(question.get("group_id")), "approver_id": str(question.get("approver_id"))},
            )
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
            if base:
                out["approval_url"] = f"{base.rstrip('/')}/approvals/{run_id}?k={row['approval_key']}"
        out["audit"] = [
            {key: entry[key] for key in ("tool", "outcome", "rule_id")}
            for entry in self.directory.conn.execute(
                "SELECT tool, outcome, rule_id FROM audit WHERE run_id = ? ORDER BY id", (run_id,)
            )
        ]
        return out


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
        return service.view(run_id, str(request.base_url))

    @api.get("/api/pending")
    def pending(request: Request) -> dict[str, Any]:
        principal(request, place)
        return {"revision": place.revision, "slot": place.slot, "pending": service.pending()}

    @api.get("/approvals/{run_id}", response_class=HTMLResponse)
    def approval_page(request: Request, run_id: str, k: str = "") -> HTMLResponse:
        principal(request, place)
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
        Path(env.get("STATE_DIR", "state")), place, model, audit_sink=sink, approval_ttl=timedelta(hours=hours)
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
