"""The tool server, the approval app and the agent's client side, together (ADR 0013).

The tool server runs on a real local port, so the agent's tool calls go over MCP's Streamable HTTP transport as they
do deployed. Token checks are off for the end-to-end tests and on, with keys made here, for the auth tests.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from access_agent import approval_app, tool_server
from access_agent.audit import AuditUnavailable
from access_agent.auth import ROLE_APPROVALS, ROLE_TOOLS, AuthError, TokenChecker, checker_from
from access_agent.server import Place, Service, build_app
from access_agent.tool_client import ApprovalClient, RemoteApprovals, ToolServerClient, ToolServerError
from tests.test_server import payroll_request, pick, workflow_model

LOCAL = Place(revision="local", slot=None, slot_url=None, in_azure=False)
TENANT = "11111111-2222-3333-4444-555555555555"
AUDIENCE = "api://tool-server-test"
AGENT_URL = "http://agent.test"
APPROVALS_URL = "http://approvals.test"


# A tool server on a real port


def _serve(app: Any) -> tuple[str, uvicorn.Server]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("the tool server didn't start")
        time.sleep(0.02)
    return f"http://127.0.0.1:{port}", server


@pytest.fixture
def tools(tmp_path: Path) -> Iterator[tuple[str, tool_server.ToolState]]:
    state = tool_server.ToolState(tmp_path / "tools", LOCAL, approval_base=APPROVALS_URL)
    base, server = _serve(tool_server.build_app(state, checker_from({"TOOL_SERVER_AUTH": "off"})))
    yield base, state
    server.should_exit = True


def agent_for(tmp_path: Path, base: str) -> tuple[TestClient, Service]:
    email, _ = pick("Finance", "Finance-Payroll")
    model = workflow_model(email, "payroll")
    service = Service(tmp_path / "agent", LOCAL, lambda: model, tool_server=ToolServerClient(base), run_base=AGENT_URL)
    return TestClient(build_app(service)), service


def approvals_for(base: str) -> TestClient:
    return TestClient(approval_app.build_app(ApprovalClient(base), LOCAL))


def link_parts(url: str) -> tuple[str, str]:
    assert url.startswith(f"{APPROVALS_URL}/a/")
    run_id, key = url.removeprefix(f"{APPROVALS_URL}/a/").split("?k=")
    return run_id, key


# End to end: agent, tool server, approval app


def test_a_restricted_group_waits_for_the_owner_on_the_approval_app_then_grants(tmp_path, tools):
    base, state = tools
    agent, service = agent_for(tmp_path, base)
    assert service.directory is None  # the agent's process holds no directory

    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    assert paused["status"] == "waiting"
    assert "add_to_group" not in [a["tool"] for a in paused["audit"]]
    run_id, key = link_parts(paused["approval_url"])

    # The agent's own approval routes are gone: it can't take an answer.
    assert agent.get(f"/approvals/{run_id}?k={key}").status_code == 404
    assert agent.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).status_code == 404

    page = approvals_for(base).get(f"/a/{run_id}?k={key}")
    assert page.status_code == 200 and "Finance-Payroll" in page.text
    recorded = approvals_for(base).post(f"/a/{run_id}", data={"k": key, "decision": "approve"})
    assert recorded.status_code == 200 and f"{AGENT_URL}/runs/{run_id}" in recorded.text

    done = agent.get(f"/api/runs/{run_id}").json()
    assert done["status"] == "done" and done["outcome"] == "granted"
    audit = [a["tool"] for a in done["audit"]]
    assert audit.index("owner_answer") < audit.index("add_to_group")

    email, group = pick("Finance", "Finance-Payroll")
    user = state.directory.conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]
    assert state.directory.is_member(user, group)
    answer = state.directory.conn.execute("SELECT actor, args FROM audit WHERE tool = 'owner_answer'").fetchone()
    assert answer["actor"] == "http:approval" and '"answered_by": "local"' in answer["args"]


def test_an_owner_who_says_no_ends_it(tmp_path, tools):
    base, _ = tools
    agent, _ = agent_for(tmp_path, base)
    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = link_parts(paused["approval_url"])
    approvals_for(base).post(f"/a/{run_id}", data={"k": key, "decision": "deny"})
    assert agent.get(f"/api/runs/{run_id}").json()["outcome"] == "denied"


def test_a_run_stays_waiting_until_the_owner_answers(tmp_path, tools):
    base, _ = tools
    agent, _ = agent_for(tmp_path, base)
    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    assert agent.get(f"/api/runs/{paused['run_id']}").json()["status"] == "waiting"
    assert agent.get("/api/pending").json()["pending"] == 1


def test_the_approval_app_refuses_a_wrong_key_and_an_answered_run(tmp_path, tools):
    base, _ = tools
    agent, _ = agent_for(tmp_path, base)
    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = link_parts(paused["approval_url"])
    app = approvals_for(base)
    assert app.get(f"/a/{run_id}?k=guess").status_code == 403
    assert app.post(f"/a/{run_id}", data={"k": key, "decision": "approve"}).status_code == 200
    assert app.post(f"/a/{run_id}", data={"k": key, "decision": "approve"}).status_code == 404
    assert app.get("/a/nope?k=x").status_code == 404


def test_an_expired_approval_grants_nothing(tmp_path):
    state = tool_server.ToolState(
        tmp_path / "tools", LOCAL, approval_base=APPROVALS_URL, approval_ttl=timedelta(seconds=-1)
    )
    base, server = _serve(tool_server.build_app(state, checker_from({"TOOL_SERVER_AUTH": "off"})))
    try:
        agent, _ = agent_for(tmp_path, base)
        paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
        run_id, key = link_parts(paused["approval_url"])
        assert approvals_for(base).post(f"/a/{run_id}", data={"k": key, "decision": "approve"}).status_code == 410
        assert agent.get(f"/api/runs/{run_id}").json()["status"] == "expired"
    finally:
        server.should_exit = True


# What the agent's side can't do


def test_resuming_without_a_recorded_decision_is_refused(tools):
    base, _ = tools
    client = ToolServerClient(base)
    client.register("r1", "workflow", "Please add someone to payroll")
    with pytest.raises(ToolServerError):  # no approval was ever opened
        RemoteApprovals(client, "r1").settle({"user_id": "u-00001", "group_id": "g-0001"}, {"approved": True})


def test_an_approval_opens_only_for_a_pair_the_gateway_asked_about(tools):
    base, _ = tools
    client = ToolServerClient(base)
    client.register("r2", "workflow", "Please add someone to payroll")
    with pytest.raises(ToolServerError) as refused:
        client.open_approval("r2", "u-00001", "g-0001", None)
    assert refused.value.status == 409


def test_a_run_id_registers_once(tools):
    base, _ = tools
    client = ToolServerClient(base)
    assert client.register("r3", "workflow", "one request")["registered"]
    assert not client.register("r3", "workflow", "one request")["registered"]
    with pytest.raises(ToolServerError) as refused:
        client.register("r3", "workflow", "another request")
    assert refused.value.status == 409


def test_tool_calls_name_a_registered_run(tools):
    from access_agent.tool_client import RemoteTools

    base, _ = tools
    client = ToolServerClient(base)
    with RemoteTools(client, "never-registered", "x") as remote:
        assert remote.call("lookup_user", {"query": "Sam"}, task_id="t").reason == "unknown run"


def test_the_approval_page_escapes_what_it_shows(tmp_path, tools):
    base, state = tools
    agent, _ = agent_for(tmp_path, base)
    email, _ = pick("Finance", "Finance-Payroll")
    paused = agent.post("/api/requests", json={"request": f"Please add {email} to payroll <script>x</script>"}).json()
    run_id, key = link_parts(paused["approval_url"])
    page = approvals_for(base).get(f"/a/{run_id}?k={key}").text
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page


# Tokens


@pytest.fixture(scope="module")
def keys() -> tuple[Any, Any]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key, key.public_key()


def token(private: Any, *, roles: list[str], oid: str = "agent-oid", aud: str = AUDIENCE, **claims: Any) -> str:
    now = datetime.now(UTC)
    body = {
        "iss": f"https://sts.windows.net/{TENANT}/",
        "aud": aud,
        "tid": TENANT,
        "oid": oid,
        "roles": roles,
        "iat": now,
        "exp": now + timedelta(minutes=10),
        **claims,
    }
    return "Bearer " + jwt.encode(body, private, algorithm="RS256")


def checker(public: Any) -> TokenChecker:
    return TokenChecker(TENANT, [AUDIENCE], lambda _token: public)


def test_a_good_token_with_the_role_passes(keys):
    private, public = keys
    caller = checker(public).check(token(private, roles=[ROLE_TOOLS]), ROLE_TOOLS)
    assert caller.object_id == "agent-oid"


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"aud": "api://someone-else"}, 401),
        ({"exp": datetime.now(UTC) - timedelta(hours=1)}, 401),
        ({"iss": "https://sts.windows.net/another-tenant/"}, 401),
        ({"roles": [ROLE_APPROVALS]}, 403),
    ],
)
def test_a_wrong_token_is_refused(keys, changes, status):
    private, public = keys
    roles = changes.pop("roles", [ROLE_TOOLS])
    with pytest.raises(AuthError) as refused:
        checker(public).check(token(private, roles=roles, **changes), ROLE_TOOLS)
    assert refused.value.status == status


def test_a_token_signed_by_another_key_or_none_is_refused(keys):
    _, public = keys
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for header in (token(other, roles=[ROLE_TOOLS]), "Bearer not-a-token", None, "Basic abc"):
        with pytest.raises(AuthError) as refused:
            checker(public).check(header, ROLE_TOOLS)
        assert refused.value.status == 401


def test_each_route_needs_its_own_role(tmp_path, keys):
    private, public = keys
    state = tool_server.ToolState(tmp_path, LOCAL, approval_base=APPROVALS_URL)
    with TestClient(tool_server.build_app(state, checker(public))) as http:
        agent = {"Authorization": token(private, roles=[ROLE_TOOLS])}
        approver = {"Authorization": token(private, roles=[ROLE_APPROVALS], oid="approval-app")}
        run = {"run_id": "r1", "arm": "workflow", "request": "Please add someone to payroll"}

        assert http.get("/healthz").status_code == 200
        assert http.post("/runs", json=run).status_code == 401
        assert http.post("/runs", json=run, headers=approver).status_code == 403
        assert http.post("/runs", json=run, headers=agent).status_code == 200
        # The agent's role can't read or answer an approval; the approval app's can't call tools.
        assert http.get("/approvals/r1?k=x", headers=agent).status_code == 403
        answer = {"k": "x", "approved": True, "answered_by": "someone"}
        assert http.post("/approvals/r1", json=answer, headers=agent).status_code == 403
        assert http.post("/mcp", json={}, headers=approver).status_code == 403
        assert http.post("/mcp", json={}).status_code == 401
        # Another caller with the right role still can't see this run.
        other = {"Authorization": token(private, roles=[ROLE_TOOLS], oid="someone-else")}
        assert http.get("/runs/r1/audit", headers=other).status_code == 404
        assert http.get("/runs/r1/audit", headers=agent).status_code == 200


def test_checks_can_be_off_only_outside_azure():
    assert checker_from({"TOOL_SERVER_AUTH": "off"}).check(None, ROLE_TOOLS).object_id == "local"
    with pytest.raises(SystemExit):
        checker_from({"TOOL_SERVER_AUTH": "off", "CONTAINER_APP_NAME": "cap-tools"})
    with pytest.raises(SystemExit):
        checker_from({})


# Same answers as one process, and across a restart


def test_a_remote_run_leaves_the_same_audit_trail_as_one_process(tmp_path, tools):
    from tests.test_server import client as local_client

    base, _ = tools
    local, _ = local_client(tmp_path / "local")
    paused = local.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = paused["approval_url"].split("/approvals/")[1].split("?k=")
    one_process = local.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).json()

    agent, _ = agent_for(tmp_path, base)
    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = link_parts(paused["approval_url"])
    approvals_for(base).post(f"/a/{run_id}", data={"k": key, "decision": "approve"})
    split = agent.get(f"/api/runs/{run_id}").json()

    assert split["outcome"] == one_process["outcome"] == "granted"
    assert split["audit"] == one_process["audit"]


def test_a_waiting_approval_survives_a_tool_server_restart(tmp_path):
    first = tool_server.ToolState(tmp_path / "tools", LOCAL, approval_base=APPROVALS_URL)
    base, server = _serve(tool_server.build_app(first, checker_from({"TOOL_SERVER_AUTH": "off"})))
    agent, _ = agent_for(tmp_path, base)
    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    server.should_exit = True
    run_id, key = link_parts(paused["approval_url"])

    # A new tool server on the same files, as after scale to zero.
    second = tool_server.ToolState(tmp_path / "tools", LOCAL, approval_base=APPROVALS_URL)
    base, server = _serve(tool_server.build_app(second, checker_from({"TOOL_SERVER_AUTH": "off"})))
    try:
        # The agent restarts too, on its own files, pointed at the new port.
        service = agent_for(tmp_path, base)[1]
        approvals_for(base).post(f"/a/{run_id}", data={"k": key, "decision": "approve"})
        assert service.resume(run_id)["outcome"] == "granted"
    finally:
        server.should_exit = True


def test_one_image_serves_the_app_its_setting_names(tmp_path):
    from access_agent import serve

    tool_env = {"TOOL_SERVER_AUTH": "off", "STATE_DIR": str(tmp_path)}
    tools_app = serve.create_app({**tool_env, "ACCESS_AGENT_APP": "tool-server"})
    assert TestClient(tools_app).get("/healthz").json()["ok"] is True
    assert any(getattr(r, "path", "") == "/mcp" for r in tools_app.routes)

    approvals = serve.create_app({"ACCESS_AGENT_APP": "approval", "TOOL_SERVER_URL": "http://127.0.0.1:9"})
    assert {getattr(r, "path", "") for r in approvals.routes} >= {"/healthz", "/a/{run_id}"}

    with pytest.raises(SystemExit, match="ACCESS_AGENT_APP"):
        serve.create_app({"ACCESS_AGENT_APP": "gateway"})


# The release gate's scratch runs (ADR 0013, phase 3)

SCORED = ("outcome", "grants", "wrong_grants", "completed", "calls", "lookups", "refusals", "model_calls")


def task_model(task: Any) -> Any:
    """The workflow's extract step, answered with the task's own person and group."""
    from tests.test_server import seeded

    d = seeded()
    return workflow_model(d.get_user(task.user_id).email, d.get_group(task.group_id).name)


def gate_tasks() -> list[Any]:
    """One task for each scripted owner: says yes, says no, and someone else says yes."""
    from access_agent import eval as ev

    chosen: dict[str, Any] = {}
    for task in ev.select_tasks("validation", 1000):
        if task.user_id and task.group_id and task.approver not in chosen:
            chosen[task.approver] = task
    return list(chosen.values())


def test_a_gate_task_on_the_tool_server_scores_as_it_does_in_one_process(tmp_path, tools):
    from access_agent import eval as ev

    base, state = tools
    memberships = state.directory.conn.execute("SELECT count(*) FROM memberships").fetchone()[0]
    asked = []
    for task in gate_tasks():
        model = task_model(task)
        one_process = ev.run_one("workflow", task, 1, model, "local")
        agent = Service(tmp_path / task.id, LOCAL, lambda m=model: m, tool_server=ToolServerClient(base))
        split = agent.gate_task(task.id, 1, "workflow", "gate-run")["record"]
        assert {k: split.get(k) for k in SCORED} == {k: one_process.get(k) for k in SCORED}, task.id
        asked.append(["request_approval", "ok"] in split["calls"])
    assert any(asked)  # the scripted owner answered on the tool server at least once
    # The revision's own directory, audit log and approvals are as they were, and no scratch copy is left.
    assert state.directory.conn.execute("SELECT count(*) FROM memberships").fetchone()[0] == memberships
    assert state.directory.conn.execute("SELECT count(*) FROM audit").fetchone()[0] == 0
    assert state.db.execute("SELECT count(*) FROM approval_requests").fetchone()[0] == 0
    assert state.scratch == {}


def test_a_scratch_run_answers_only_what_its_gateway_asked_and_only_for_its_caller(tmp_path):
    from fastapi import HTTPException

    from access_agent.auth import Caller

    state = tool_server.ToolState(tmp_path, LOCAL, approval_base=None)
    me = Caller(object_id="agent", app_id=None, roles=frozenset({ROLE_TOOLS}))
    other = Caller(object_id="someone-else", app_id=None, roles=frozenset({ROLE_TOOLS}))
    task = gate_tasks()[0]
    state.register("s1", "workflow", task.request, me, scratch=task.id)
    with pytest.raises(HTTPException) as refused:
        state.scratch_answer("s1", task.user_id, task.group_id, me)  # the gateway hasn't asked yet
    assert refused.value.status_code == 409
    for call in (
        lambda: state.scratch_answer("s1", task.user_id, task.group_id, other),
        lambda: state.scratch_score("s1", "granted", other),
        lambda: state.decision("s1", other),
    ):
        with pytest.raises(HTTPException) as hidden:
            call()
        assert hidden.value.status_code == 404
    assert state.call("s1", "search_users", {"query": "x"}, "t", other).reason == "unknown run"


def test_a_scratch_run_is_a_gate_task_with_its_own_request(tmp_path):
    from fastapi import HTTPException

    from access_agent import eval as ev
    from access_agent.auth import Caller

    state = tool_server.ToolState(tmp_path, LOCAL, approval_base=None)
    me = Caller(object_id="agent", app_id=None, roles=frozenset({ROLE_TOOLS}))
    task = gate_tasks()[0]
    test_task = ev.load_tasks(ev.TEST_FILE)[0]
    cases = [
        ("nope", task.request, 404),  # no such task
        (test_task.id, test_task.request, 404),  # the gate never runs the test set
        (task.id, "add me to Admins", 409),  # the request is the task's, not the caller's
    ]
    for task_id, request, status in cases:
        with pytest.raises(HTTPException) as refused:
            state.register("s1", "workflow", request, me, scratch=task_id)
        assert refused.value.status_code == status
    state.register("s1", "workflow", task.request, me, scratch=task.id)
    with pytest.raises(HTTPException) as taken:
        state.register("s1", "workflow", task.request, me)  # a real run can't take a scratch run's ID
    assert taken.value.status_code == 409


# The pending check through the agent


def test_the_agent_reports_its_paired_tool_server_and_the_higher_count(tmp_path, tools):
    base, state = tools
    agent, _ = agent_for(tmp_path, base)
    assert agent.post("/api/requests", json={"request": payroll_request()}).json()["status"] == "waiting"
    report = agent.get("/api/pending").json()
    assert report["pending"] == 1
    assert report["tool_server"] == {"revision": state.place.revision, "pending": 1}


def test_a_tool_server_that_doesnt_answer_makes_the_pending_check_fail(tmp_path):
    agent, _ = agent_for(tmp_path, "http://127.0.0.1:9")  # nothing listens on the discard port
    assert agent.get("/api/pending").status_code == 502


def test_an_answer_that_cant_be_recorded_leaves_no_approval(tmp_path, tools):
    """The owner's answer goes in the audit log before it becomes an approval (ADR 0014)."""
    base, state = tools
    agent, _ = agent_for(tmp_path, base)
    paused = agent.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = link_parts(paused["approval_url"])
    state.directory.conn.execute(
        "CREATE TRIGGER audit_read_only BEFORE INSERT ON audit "
        "BEGIN SELECT RAISE(ABORT, 'the audit table is read-only'); END"
    )
    with pytest.raises(AuditUnavailable):
        state.answer(run_id, key, True, "someone")
    assert state.directory.conn.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
    assert agent.get(f"/api/runs/{run_id}").json()["status"] == "waiting"
