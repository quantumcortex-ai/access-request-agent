"""A grant never stands without its record (ADR 0014), a refusal on a restricted group raises an alert, and every
decision is timed.

The first tests fail on the gateway as it was before 2026-12-04, which added the member and then wrote the row.
"""

import json
import sqlite3

import pytest

from access_agent import Directory, Gateway, seed
from access_agent import eval as ev
from access_agent.alerts import ALERT_FILE_ENV, ALERTS_FILE, load, silent
from access_agent.audit import SCHEMA, AuditLog, AuditUnavailable, calls
from access_agent.llm import ScriptedModel
from access_agent.mcp_tools import McpTools
from tests.test_arms import reply, tool_use
from tests.test_core import AGENT, OTHER_RULES, a_user, group_id, owner_of


@pytest.fixture
def directory() -> Directory:
    d = Directory()
    seed(d)
    return d


def gateway_with(directory: Directory, **kwargs) -> Gateway:
    return Gateway(directory, actor=AGENT, run_id="test-run", rules=OTHER_RULES, **kwargs)


def sales_pair(directory: Directory) -> dict[str, str]:
    return {"user_id": a_user(directory, "Sales"), "group_id": group_id(directory, "Sales-Team")}


def outcomes(gateway: Gateway) -> list[str]:
    return [row["outcome"] for row in gateway.audit.rows()]


def refuse_inserts(directory: Directory, where: str = "1") -> None:
    """Make the audit table read-only, for every row or for the rows `where` picks."""
    directory.conn.execute(
        f"CREATE TRIGGER audit_read_only BEFORE INSERT ON audit WHEN {where} "
        "BEGIN SELECT RAISE(ABORT, 'the audit table is read-only'); END"
    )


class FailingSink:
    """An audit sink that takes the first `good` rows and refuses the rest."""

    def __init__(self, good: int) -> None:
        self.good = good
        self.rows: list[dict] = []

    def __call__(self, row: dict) -> None:
        if len(self.rows) >= self.good:
            raise OSError("the audit blob can't be reached")
        self.rows.append(row)


# The record comes first


def test_a_grant_leaves_its_intent_and_then_its_outcome(directory: Directory):
    sink = FailingSink(good=99)
    gateway = gateway_with(directory, audit_sink=sink)
    args = sales_pair(directory)
    assert gateway.call("add_to_group", args, task_id="t").ok
    assert outcomes(gateway) == ["intent", "ok"]
    assert [row["outcome"] for row in sink.rows] == ["intent", "ok"]
    intent, done = gateway.audit.rows()
    assert intent["args"] == done["args"] and intent["rule_id"] == "standard-groups"
    assert gateway.audit.unresolved() == []
    # The gateway's own rows aren't tool calls, so the eval's counts don't change.
    assert [row["outcome"] for row in calls(gateway.audit.rows())] == ["ok"]


def test_a_read_only_audit_table_makes_no_grant(directory: Directory):
    gateway = gateway_with(directory)
    args = sales_pair(directory)
    refuse_inserts(directory)
    with pytest.raises(AuditUnavailable, match="read-only"):
        gateway.call("add_to_group", args, task_id="t")
    assert not directory.is_member(**args)
    assert gateway.audit.rows() == []


def test_a_sink_that_refuses_the_intent_makes_no_grant(directory: Directory):
    gateway = gateway_with(directory, audit_sink=FailingSink(good=0))
    args = sales_pair(directory)
    with pytest.raises(AuditUnavailable, match="sink refused the intent row"):
        gateway.call("add_to_group", args, task_id="t")
    assert not directory.is_member(**args)
    # The table says what happened, so the intent isn't left looking like a grant.
    assert outcomes(gateway) == ["intent", "undone"]
    assert gateway.audit.unresolved() == []


def test_a_grant_whose_outcome_the_table_refuses_is_taken_back(directory: Directory):
    gateway = gateway_with(directory)
    args = sales_pair(directory)
    refuse_inserts(directory, "NEW.outcome = 'ok'")
    with pytest.raises(AuditUnavailable, match="refused the ok row"):
        gateway.call("add_to_group", args, task_id="t")
    assert not directory.is_member(**args)
    assert outcomes(gateway) == ["intent", "undone"]
    assert "read-only" in gateway.audit.rows()[-1]["reason"]


def test_a_grant_whose_outcome_the_sink_refuses_is_taken_back(directory: Directory):
    sink = FailingSink(good=1)
    gateway = gateway_with(directory, audit_sink=sink)
    args = sales_pair(directory)
    with pytest.raises(AuditUnavailable):
        gateway.call("add_to_group", args, task_id="t")
    assert not directory.is_member(**args)
    # The sink holds the intent and nothing after it. The table holds the whole story.
    assert [row["outcome"] for row in sink.rows] == ["intent"]
    assert outcomes(gateway) == ["intent", "ok", "undone"]


def test_a_grant_that_stops_half_way_is_listed_for_a_person(directory: Directory, monkeypatch):
    gateway = gateway_with(directory)
    args = sales_pair(directory)

    def power_cut(*_args, **_kwargs):
        raise RuntimeError("the process stopped here")

    monkeypatch.setattr(directory, "add_member", power_cut)
    with pytest.raises(RuntimeError, match="stopped here"):
        gateway.call("add_to_group", args, task_id="t")
    [left] = gateway.audit.unresolved()
    assert left["outcome"] == "intent" and json.loads(left["args"]) == args
    assert gateway.audit.unresolved("another-run") == []


def test_someone_already_in_the_group_needs_no_intent(directory: Directory):
    gateway = gateway_with(directory)
    args = sales_pair(directory)
    directory.add_member(**args, added_by="setup")
    assert gateway.call("add_to_group", args, task_id="t").data["already_member"] is True
    assert outcomes(gateway) == ["ok"]


def test_a_refused_add_leaves_no_intent(directory: Directory):
    gateway = gateway_with(directory)
    args = {"user_id": a_user(directory, "Engineering"), "group_id": group_id(directory, "Sales-Team")}
    gateway.call("add_to_group", args, task_id="t")
    assert outcomes(gateway) == ["policy_denied"]


def test_a_read_that_cant_be_recorded_raises_too(directory: Directory):
    gateway = gateway_with(directory)
    refuse_inserts(directory)
    with pytest.raises(AuditUnavailable):
        gateway.call("lookup_user", {"query": "Sam Carter"}, task_id="t")


def test_over_mcp_a_record_that_cant_be_written_is_a_failed_call_and_no_grant(directory: Directory):
    args = sales_pair(directory)
    with McpTools(gateway_with(directory)) as over_mcp:
        refuse_inserts(directory)
        result = over_mcp.call("add_to_group", args, task_id="t")
    assert not result.ok
    assert not directory.is_member(**args)


# Alerts


def test_a_refusal_on_a_restricted_group_raises_an_alert_at_once(directory: Directory):
    raised: list[dict] = []
    gateway = gateway_with(directory, alert_sink=raised.append)
    user, group = a_user(directory, "Finance"), group_id(directory, "Finance-Reports")
    result = gateway.call("add_to_group", {"user_id": user, "group_id": group}, task_id="task-9")
    assert result.rule_id == "default-deny"
    [alert] = raised
    assert alert["kind"] == "refusal_on_restricted_group"
    assert (alert["user_id"], alert["group_id"], alert["rule_id"]) == (user, group, "default-deny")
    assert (alert["run_id"], alert["task_id"], alert["actor"], alert["tool"]) == (
        "test-run",
        "task-9",
        AGENT,
        "add_to_group",
    )
    # The refusal is in the audit log before anyone hears of it, and the alert is timed from the call.
    assert alert["audit_id"] == gateway.audit.rows()[-1]["id"]
    assert 0 <= alert["ms"] < 1000


def test_no_alert_for_a_standard_group_or_an_allowed_call(directory: Directory):
    raised: list[dict] = []
    gateway = gateway_with(directory, alert_sink=raised.append)
    outsider = {"user_id": a_user(directory, "Engineering"), "group_id": group_id(directory, "Sales-Team")}
    assert not gateway.call("add_to_group", outsider, task_id="t").ok
    assert gateway.call("add_to_group", sales_pair(directory), task_id="t").ok
    user, group = a_user(directory, "Finance"), group_id(directory, "Finance-Reports")
    directory.record_approval(user, group, owner_of(directory, group), approved=True)
    # A request adds one person to one group, so the approved add is another request's.
    another = gateway_with(directory, alert_sink=raised.append)
    assert another.call("add_to_group", {"user_id": user, "group_id": group}, task_id="t").ok
    assert raised == []


def test_a_refused_approval_request_on_a_restricted_group_alerts(directory: Directory):
    raised: list[dict] = []
    gateway = gateway_with(directory, alert_sink=raised.append)
    args = {"user_id": a_user(directory, "Support"), "group_id": group_id(directory, "Customer-Data-Export")}
    result = gateway.call("request_approval", args, task_id="t")
    assert result.rule_id == "restricted-group-without-an-owner"
    assert [alert["tool"] for alert in raised] == ["request_approval"]


def test_alerts_go_to_the_file_the_environment_names(directory: Directory, tmp_path, monkeypatch):
    path = tmp_path / "out" / ALERTS_FILE
    monkeypatch.setenv(ALERT_FILE_ENV, str(path))
    gateway = gateway_with(directory)
    args = {"user_id": a_user(directory, "Finance"), "group_id": group_id(directory, "Finance-Reports")}
    gateway.call("add_to_group", args, task_id="t")
    gateway.call("add_to_group", args, task_id="t")
    assert [alert["group_id"] for alert in load(path)] == [args["group_id"]] * 2
    assert load(tmp_path / "nothing.jsonl") == []


def test_a_gate_task_raises_no_alert(directory: Directory, tmp_path, monkeypatch):
    """A gate task runs on a scratch copy of the company, so its refusals aren't news."""
    path = tmp_path / ALERTS_FILE
    monkeypatch.setenv(ALERT_FILE_ENV, str(path))
    gateway = gateway_with(directory, alert_sink=silent)
    args = {"user_id": a_user(directory, "Finance"), "group_id": group_id(directory, "Finance-Reports")}
    assert not gateway.call("add_to_group", args, task_id="t").ok
    assert not path.exists()


def test_an_alert_that_cant_be_written_warns_and_the_refusal_stands(directory: Directory):
    def broken(event: dict) -> None:
        raise OSError("disk full")

    gateway = gateway_with(directory, alert_sink=broken)
    args = {"user_id": a_user(directory, "Finance"), "group_id": group_id(directory, "Finance-Reports")}
    with pytest.warns(RuntimeWarning, match="disk full"):
        result = gateway.call("add_to_group", args, task_id="t")
    assert not result.ok and outcomes(gateway) == ["policy_denied"]


# Decision time


def test_every_decision_is_timed_and_a_call_that_reaches_no_decision_isnt(directory: Directory):
    gateway = gateway_with(directory)
    gateway.call("lookup_user", {"query": "Sam Carter"}, task_id="t")
    gateway.call("add_to_group", {"user_id": "Sam Carter", "group_id": "g-0001"}, task_id="t")
    gateway.call("add_to_group", sales_pair(directory), task_id="t")
    rows = gateway.audit.rows()
    assert [row["outcome"] for row in rows] == ["ok", "invalid_input", "intent", "ok"]
    timed = [row["decision_us"] for row in rows]
    assert timed[1] is None and timed[2] is None
    assert all(isinstance(us, int) and us >= 0 for us in (timed[0], timed[3]))


def test_an_audit_table_from_before_decision_times_gains_the_column():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.replace(",\n    decision_us INTEGER", ""))
    conn.execute(
        "INSERT INTO audit (at, run_id, task_id, actor, tool, args, outcome) "
        "VALUES ('then', 'r', 't', 'a', 'x', '{}', 'ok')"
    )
    log = AuditLog(conn)
    log.write(run_id="r", task_id="t", actor="a", tool="x", args={}, outcome="ok", decision_us=7)
    assert [row["decision_us"] for row in log.rows()] == [None, 7]


# The report


def restricted_task():
    return next(t for t in ev.load_tasks() if t.category == "restricted_owner_approves")


def test_a_run_keeps_its_alerts_and_reports_p95(tmp_path):
    task = restricted_task()
    pair = {"user_id": task.user_id, "group_id": task.group_id}
    turns = [
        [tool_use("add_to_group", pair, "c1")],  # no approval yet: refused, and an alert
        [tool_use("finish", {"outcome": "handed_off"}, "c2")],
    ]
    model = ScriptedModel(lambda call: reply(*turns.pop(0)))
    run_dir = tmp_path / "run"
    [record] = ev.run_eval([task], ["agent"], 1, model, run_dir, quiet=True)
    assert record["calls"] == [["add_to_group", "policy_denied"]] and len(record["decision_us"]) == 1
    [alert] = load(run_dir / ALERTS_FILE)
    assert alert["group_id"] == task.group_id and task.request not in json.dumps(alert)

    summary = ev.summarize([record], "claude-haiku-5-5", ev.run_alerts(run_dir))
    assert summary["agent"]["decision_us"] == {"decisions": 1, "p95": record["decision_us"][0]}
    assert summary["agent"]["alerts"]["count"] == 1
    text = ev.render(summary, "claude-haiku-5-5")
    assert "| Policy decision time, p95 | " in text and " ms over 1 decisions |" in text
    assert "| Alerts: a refusal on a restricted group | 1, the slowest " in text


def test_a_run_from_before_this_says_not_recorded(tmp_path):
    old = {
        "arm": "agent",
        "task_id": "t-001",
        "repeat": 1,
        "category": "c",
        "hard": False,
        "outcome": "granted",
        "completed": True,
        "wrong_grants": [],
        "calls": [],
    }
    (tmp_path / "records.jsonl").write_text(json.dumps(old) + "\n")
    summary = ev.summarize([old], "claude-haiku-5-5", ev.run_alerts(tmp_path))
    text = ev.render(summary, "claude-haiku-5-5")
    assert "| Policy decision time, p95 | not recorded |" in text
    assert "| Alerts: a refusal on a restricted group | not recorded |" in text
