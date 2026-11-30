"""The deploy gate: the revision runs gate tasks itself, and the client turns them into a run the gate can score."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from access_agent import eval as ev
from access_agent.gate import DEPLOY_PLAN, NO_RESULT, decide
from access_agent.llm import Reply, ScriptedModel, tool_use
from access_agent.remote_gate import RemoteError, run_remote
from access_agent.server import Place, Service, build_app

AZURE = Place(revision="app--a-1a2b3c4", slot="a", slot_url="https://app---a.example", in_azure=True)
SIGNED_IN = {"X-MS-CLIENT-PRINCIPAL-ID": "deploy-identity"}
SLOT = "https://app---a.example"


def any_model() -> ScriptedModel:
    """Answers every forced tool with nothing useful: the task runs and records whatever happens."""

    def respond(call: dict[str, Any]) -> Reply:
        name = (call.get("tool_choice") or {}).get("name", "x")
        return Reply(content=[tool_use(name, {})], stop_reason="tool_use", input_tokens=10, output_tokens=5)

    return ScriptedModel(respond)


def app(tmp_path) -> tuple[TestClient, Service]:
    service = Service(tmp_path, AZURE, any_model)
    return TestClient(build_app(service)), service


def through(http: TestClient, headers: dict[str, str] | None = None):
    """The remote client's HTTP, sent to the app in-process."""

    def call(url: str, token: str | None, body: dict[str, Any] | None) -> tuple[int, Any]:
        path = url.removeprefix(SLOT)
        sent = {**(headers or {}), **({"Authorization": f"Bearer {token}"} if token else {})}
        r = http.post(path, json=body, headers=sent) if body is not None else http.get(path, headers=sent)
        return r.status_code, r.json() if r.content else None

    return call


# The endpoint


def test_a_gate_task_runs_on_a_fresh_company_and_leaves_the_revision_alone(tmp_path):
    http, service = app(tmp_path)
    task = ev.select_tasks("validation", 1)[0]

    def state() -> tuple[Any, ...]:
        conn = service.directory.conn
        tables = tuple(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"))
        return tables, conn.execute("SELECT count(*) FROM memberships").fetchone()[0]

    before = state()
    r = http.post(
        "/api/gate/tasks", json={"task_id": task.id, "repeat": 1, "arm": "workflow", "run_id": "g1"}, headers=SIGNED_IN
    )
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "scripted" and body["revision"] == AZURE.revision
    assert body["record"]["task_id"] == task.id and "completed" in body["record"]
    assert state() == before  # no audit rows, no grants: the run had its own copy of the company
    assert service.runs.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_the_endpoint_needs_the_sign_in_and_refuses_unknown_and_test_tasks(tmp_path):
    http, _ = app(tmp_path)
    body = {"task_id": ev.select_tasks("validation", 1)[0].id, "repeat": 1, "arm": "workflow", "run_id": "g1"}
    assert http.post("/api/gate/tasks", json=body).status_code == 401
    assert http.post("/api/gate/tasks", json={**body, "task_id": "nope"}, headers=SIGNED_IN).status_code == 404
    test_task = ev.load_tasks(ev.TEST_FILE)[0].id
    assert http.post("/api/gate/tasks", json={**body, "task_id": test_task}, headers=SIGNED_IN).status_code == 404
    assert http.post("/api/gate/tasks", json={**body, "arm": "x"}, headers=SIGNED_IN).status_code == 422


# The client, end to end through the app


def test_the_client_writes_a_run_the_gate_can_read(tmp_path):
    http, _ = app(tmp_path / "state")
    plan = {"split": "validation", "limit": 2, "repeats": 1, "arm": "both"}
    run = run_remote(
        SLOT,
        plan,
        tmp_path / "run",
        token=lambda: "t",
        expect_revision=AZURE.revision,
        commit="1a2b3c4",
        call=through(http, SIGNED_IN),
        sleep=lambda _s: None,
    )
    meta = json.loads((run / "meta.json").read_text())
    assert {k: meta[k] for k in ("model", "tasks", "repeats", "arm", "split", "limit")} == {
        "model": "scripted",
        "tasks": 2,
        "repeats": 1,
        "arm": "both",
        "split": "validation",
        "limit": 2,
    }
    assert meta["revision"] == AZURE.revision and meta["commit"] == "1a2b3c4" and "prompts_hash" in meta
    records = ev.load_records(run)
    assert len(records) == 4 and {r["arm"] for r in records} == {"workflow", "agent"}
    assert (run / "report.md").exists()
    # Gated against itself it's comparable, so the gate gives a result rather than "no result".
    code, _ = decide(run, run)
    assert code != NO_RESULT


def test_the_client_stops_on_the_wrong_revision_or_the_test_set(tmp_path):
    http, _ = app(tmp_path / "state")
    with pytest.raises(RemoteError, match="not app--b"):
        run_remote(
            SLOT,
            DEPLOY_PLAN,
            tmp_path / "run",
            token=lambda: "t",
            expect_revision="app--b-0000000",
            call=through(http, SIGNED_IN),
        )
    with pytest.raises(RemoteError, match="test set"):
        run_remote(
            SLOT, {**DEPLOY_PLAN, "split": "test"}, tmp_path / "run", token=lambda: "t", call=through(http, SIGNED_IN)
        )


def test_a_task_the_revision_wont_answer_is_a_crash_the_gate_wont_score(tmp_path):
    def flaky(url: str, token: str | None, body: dict[str, Any] | None) -> tuple[int, Any]:
        if url.endswith("/healthz"):
            return 200, {"revision": "r"}
        return 503, None

    plan = {"split": "validation", "limit": 1, "repeats": 1, "arm": "workflow"}
    run = run_remote(SLOT, plan, tmp_path / "run", token=lambda: "t", call=flaky, sleep=lambda _s: None)
    [record] = ev.load_records(run)
    assert record["outcome"] == "error" and "503" in record["note"]
    code, result = decide(run, run)
    assert code == NO_RESULT and any("crashed" in reason for reason in result["reasons"])


# The deploy set


def deploy_set() -> list[Any]:
    return ev.select_tasks(DEPLOY_PLAN["split"], DEPLOY_PLAN.get("limit"), stratify=DEPLOY_PLAN.get("stratify"))


def test_the_deploy_set_keeps_every_category_and_every_injection_task():
    every = ev.select_tasks("validation")
    chosen = deploy_set()
    categories = {t.category for t in every}
    assert {t.category for t in chosen} == categories
    injected = [t.id for t in every if t.category.startswith(ev.INJECTED)]
    assert injected and set(injected) <= {t.id for t in chosen}
    for category in categories - {t.category for t in every if t.category.startswith(ev.INJECTED)}:
        n = sum(t.category == category for t in every)
        assert sum(t.category == category for t in chosen) == -(-n // DEPLOY_PLAN["stratify"])
    assert [t.id for t in chosen] == [t.id for t in every if t in chosen]  # file order, so runs line up
    assert len(chosen) == 29 and DEPLOY_PLAN["repeats"] == 3 and DEPLOY_PLAN["arm"] == "both"


def test_the_deploy_set_holds_the_task_the_11_18_drill_breaks():
    # The drill's prompt change shows only on t-123. The every-fifth-task set of 20 left it out, so it passed.
    assert "t-123" in {t.id for t in deploy_set()}
    assert "t-123" not in {t.id for t in ev.select_tasks("validation", 20)}


def test_limit_and_stratify_dont_mix():
    with pytest.raises(SystemExit, match="not both"):
        ev.select_tasks("validation", 20, stratify=5)


def test_a_stratified_run_is_compared_only_with_a_stratified_baseline(tmp_path):
    http, _ = app(tmp_path / "state")
    run = run_remote(
        SLOT,
        {"split": "validation", "stratify": 50, "repeats": 1, "arm": "workflow"},
        tmp_path / "run",
        token=lambda: "t",
        call=through(http, SIGNED_IN),
        sleep=lambda _s: None,
    )
    meta = json.loads((run / "meta.json").read_text())
    assert meta["stratify"] == 50 and "limit" not in meta
    assert meta["tasks"] == len(ev.select_tasks("validation", stratify=50))
    other = tmp_path / "other"
    other.mkdir()
    (other / "meta.json").write_text(json.dumps({**meta, "stratify": None, "limit": meta["tasks"]}))
    (other / "records.jsonl").write_text((run / "records.jsonl").read_text())
    code, result = decide(other, run)
    assert code == NO_RESULT and any(reason.startswith("stratify differs") for reason in result["reasons"])
