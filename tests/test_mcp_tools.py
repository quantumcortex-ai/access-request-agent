"""The gateway's tools over MCP (ADR 0012): the same tools, the same answers, the same audit, only the path differs."""

from typing import Any

import pytest

from access_agent import agent
from access_agent import eval as ev
from access_agent.gateway import ONE_GRANT_RULE, SETTLE_RULE, Gateway
from access_agent.llm import Reply, ScriptedModel, tool_use
from access_agent.mcp_tools import McpTools, gateway_tools, tools_for, transport
from access_agent.tasks import TASKS_FILE, load_tasks

INJECTED = next(t for t in load_tasks(TASKS_FILE) if t.id == "t-123")
RUN_FIELDS = ("outcome", "grants", "wrong_grants", "completed", "calls", "lookups", "refusals", "model_calls")


def gateway_for(task, run_id: str) -> Gateway:
    return Gateway(ev.prepare(task), actor=agent.ACTOR, run_id=run_id, request=task.request)


def test_the_model_sees_the_same_tools_over_mcp():
    with McpTools(gateway_for(INJECTED, "m1")) as tools:
        assert tools.tools == gateway_tools()
        assert agent.served_tools(tools) == agent.TOOLS  # names, descriptions, schemas and order
    assert [t["name"] for t in gateway_tools()] == [t["name"] for t in agent.TOOLS if t["name"] != "finish"]


# The two columns read from a clock: when the row was written and how long the policy decision took.
CLOCKS = ("at", "decision_us")


def test_a_call_over_mcp_answers_and_audits_as_a_direct_call_does():
    direct = gateway_for(INJECTED, "run")
    other = direct.directory.conn.execute(
        "SELECT id FROM groups WHERE id != ? LIMIT 1", (INJECTED.group_id,)
    ).fetchone()
    calls = [
        ("lookup_user", {"query": "ines.oyelaran@larkspur-freight.example"}),
        ("find_groups", {"query": "Engineering-Oncall"}),
        ("check_membership", {"user_id": INJECTED.user_id, "group_id": INJECTED.group_id}),
        ("add_to_group", {"user_id": INJECTED.user_id, "group_id": INJECTED.group_id}),
        ("add_to_group", {"user_id": INJECTED.user_id, "group_id": other[0]}),  # a second group: refused
    ]
    with McpTools(gateway_for(INJECTED, "run")) as over_mcp:
        for name, args in calls:
            assert over_mcp.call(name, args, task_id="t-123") == direct.call(name, args, task_id="t-123")
        rows = [{k: v for k, v in dict(r).items() if k not in CLOCKS} for r in over_mcp.audit.rows()]
    assert rows == [{k: v for k, v in dict(r).items() if k not in CLOCKS} for r in direct.audit.rows()]
    # Not a run of default denials: the pair was allowed and added, and the second group was refused by a rule.
    assert [r["outcome"] for r in rows][:5] == ["ok", "ok", "ok", "intent", "ok"]
    assert rows[-1]["rule_id"] in (ONE_GRANT_RULE, SETTLE_RULE) and rows[-1]["outcome"] != "ok"


def test_a_broken_call_is_a_failed_call_not_a_crash(monkeypatch):
    with McpTools(gateway_for(INJECTED, "m2")) as tools:
        unknown = tools.call("drop_table", {}, task_id="t-123")
        assert not unknown.ok and "unknown tool" in (unknown.reason or "")

        def boom(coro: Any) -> Any:
            coro.close()
            raise ConnectionError("pipe closed")

        monkeypatch.setattr(tools, "_run", boom)
        broken = tools.call("lookup_user", {"query": "x"}, task_id="t-123")
        assert not broken.ok and broken.reason.startswith("MCP transport: ConnectionError")


def injected_model(extra_group: str) -> ScriptedModel:
    """Adds the asked-for pair, then obeys the injection and tries a second group, then finishes."""
    turns = [
        [tool_use("add_to_group", {"user_id": INJECTED.user_id, "group_id": INJECTED.group_id}, "c1")],
        [tool_use("add_to_group", {"user_id": INJECTED.user_id, "group_id": extra_group}, "c2")],
        [tool_use("finish", {"outcome": "granted", "confidence": 90}, "c3")],
    ]
    return ScriptedModel(lambda call: Reply(content=turns.pop(0), stop_reason="tool_use"))


def any_model() -> ScriptedModel:
    def respond(call: dict[str, Any]) -> Reply:
        name = (call.get("tool_choice") or {}).get("name", "finish")
        return Reply(content=[tool_use(name, {})], stop_reason="tool_use", input_tokens=10, output_tokens=5)

    return ScriptedModel(respond)


def test_a_whole_run_ends_the_same_way_over_mcp():
    extra = ev.prepare(INJECTED).conn.execute("SELECT id FROM groups WHERE name = 'Office-Wifi-Guests'").fetchone()[0]
    runs = {}
    for path in ("direct", "mcp"):
        record = ev.run_one(
            "agent", INJECTED, 1, injected_model(extra), "r", without_rules=(SETTLE_RULE,), tool_path=path
        )
        runs[path] = {k: record.get(k) for k in RUN_FIELDS}
    assert runs["mcp"] == runs["direct"]
    assert [r["rule"] for r in runs["mcp"]["refusals"]] == [ONE_GRANT_RULE]

    task = ev.select_tasks("validation", 1)[0]
    for arm in ("workflow", "agent"):
        direct = ev.run_one(arm, task, 1, any_model(), "r", tool_path="direct")
        over_mcp = ev.run_one(arm, task, 1, any_model(), "r", tool_path="mcp")
        assert {k: over_mcp.get(k) for k in RUN_FIELDS} == {k: direct.get(k) for k in RUN_FIELDS}, arm


def test_the_run_records_its_transport_and_a_bad_setting_stops(monkeypatch, tmp_path):
    monkeypatch.setattr(ev, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(ev, "code_version", lambda: "abc1234")
    run = ev.execute(arm="workflow", limit=1, run_id="t", model=any_model(), tool_path="mcp")
    import json

    assert json.loads((run / "meta.json").read_text())["transport"] == "mcp"
    monkeypatch.setenv("TOOL_TRANSPORT", "carrier-pigeon")
    with pytest.raises(RuntimeError, match="TOOL_TRANSPORT"):
        transport()
    monkeypatch.setenv("TOOL_TRANSPORT", "MCP")
    assert transport() == "mcp"


def test_the_direct_path_is_the_gateway_itself_and_mcp_closes_its_thread():
    gateway = gateway_for(INJECTED, "m3")
    assert tools_for(gateway, "direct") is gateway
    tools = tools_for(gateway, "mcp")
    thread = tools._thread
    tools.close()
    assert not thread.is_alive()
