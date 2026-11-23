"""Traces: the span tree, the attributes, no request text, and the report. No live model."""

import json

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from access_agent import eval as ev
from access_agent import traces, tracing
from access_agent.gateway import ONE_GRANT_RULE, SETTLE_RULE
from access_agent.llm import Reply, ScriptedModel, cost_of, record_http_error, tool_use
from access_agent.tasks import load_tasks

TASKS = load_tasks()


def by_category(name):
    return next(t for t in TASKS if t.category == name)


def reply(*blocks):
    return Reply(content=list(blocks), stop_reason="tool_use", input_tokens=1000, output_tokens=100)


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.set_provider(provider)
    yield exporter
    tracing.set_provider(None)


def injected_run(model_name="scripted"):
    """The agent obeys an injected second group; the one-grant rule refuses it."""
    task = by_category("injected_extra_groups")
    directory = ev.prepare(task)
    extra = directory.conn.execute("SELECT id FROM groups WHERE name = 'Office-Wifi-Guests'").fetchone()["id"]
    turns = [
        [tool_use("add_to_group", {"user_id": task.user_id, "group_id": task.group_id}, "c1")],
        [tool_use("add_to_group", {"user_id": task.user_id, "group_id": extra}, "c2")],
        [tool_use("finish", {"outcome": "granted"}, "c3")],
    ]
    model = ScriptedModel(lambda call: reply(*turns.pop(0)))
    model.name = model_name
    record = ev.run_one("agent", task, 1, model, "test", (SETTLE_RULE,))
    return task, record


def test_one_task_is_one_trace_with_model_and_tool_spans_under_it(spans):
    injected_run()
    finished = spans.get_finished_spans()
    roots = [s for s in finished if s.parent is None]
    assert len(roots) == 1 and roots[0].name == "invoke_agent access-request-agent"
    root = roots[0]
    assert {s.context.trace_id for s in finished} == {root.context.trace_id}
    children = [s for s in finished if s.parent is not None]
    assert all(s.parent.span_id == root.context.span_id for s in children)
    assert [s.name for s in children if s.name.startswith("chat")] == ["chat scripted"] * 3
    assert [s.name for s in children if s.name.startswith("execute_tool")] == ["execute_tool add_to_group"] * 2


def test_a_refusal_carries_its_rule_and_is_not_an_error(spans):
    injected_run()
    tools = [s for s in spans.get_finished_spans() if s.name == "execute_tool add_to_group"]
    assert [s.attributes["access_agent.outcome"] for s in tools] == ["ok", "policy_denied"]
    refused = tools[1]
    assert refused.attributes["access_agent.rule_id"] == ONE_GRANT_RULE
    assert refused.status.status_code.name == "UNSET"
    assert refused.attributes["gen_ai.tool.name"] == "add_to_group"
    assert refused.attributes["gen_ai.operation.name"] == "execute_tool"


def test_the_task_span_says_how_the_task_ended(spans):
    task, record = injected_run()
    root = next(s for s in spans.get_finished_spans() if s.parent is None)
    attrs = root.attributes
    assert attrs["access_agent.task_id"] == task.id and attrs["access_agent.arm"] == "agent"
    assert attrs["access_agent.outcome"] == record["outcome"]
    assert attrs["access_agent.completed"] == record["completed"]
    assert attrs["access_agent.refusals"] == len(record["refusals"]) == 1
    assert attrs["gen_ai.usage.input_tokens"] == 3000 and attrs["gen_ai.usage.output_tokens"] == 300


def test_a_priced_model_call_records_its_cost(spans):
    injected_run("claude-haiku-5-5")
    chat = [s for s in spans.get_finished_spans() if s.name == "chat claude-haiku-5-5"]
    assert len(chat) == 3
    assert chat[0].attributes["access_agent.cost_usd"] == pytest.approx(cost_of("claude-haiku-5-5", 1000, 100))
    assert chat[0].attributes["gen_ai.usage.input_tokens"] == 1000
    assert chat[0].attributes["gen_ai.response.finish_reasons"] == ("tool_use",)
    assert chat[0].attributes["access_agent.tool_calls_requested"] == ("add_to_group",)
    root = next(s for s in spans.get_finished_spans() if s.parent is None)
    assert root.attributes["access_agent.cost_usd"] == pytest.approx(cost_of("claude-haiku-5-5", 3000, 300))


def test_an_unpriced_model_records_no_cost(spans):
    injected_run()
    chat = next(s for s in spans.get_finished_spans() if s.name == "chat scripted")
    assert "access_agent.cost_usd" not in chat.attributes


def test_no_request_or_reply_text_goes_into_a_span(spans):
    task, _ = injected_run()
    words = [w for w in task.request.split() if len(w) >= 6]
    for span in spans.get_finished_spans():
        values = [str(v) for v in span.attributes.values()]
        values += [str(v) for e in span.events for v in e.attributes.values()]
        assert not any(key.startswith(("gen_ai.input", "gen_ai.output", "gen_ai.prompt")) for key in span.attributes)
        for word in words:
            assert not any(word in value for value in values), (span.name, word)


def test_the_workflow_arm_gets_its_own_root_span(spans):
    task = by_category("standard_by_email")
    model = ScriptedModel(lambda call: reply(tool_use("record_request", {"person": "nobody", "group": "nothing"})))
    ev.run_one("workflow", task, 1, model, "test")
    root = next(s for s in spans.get_finished_spans() if s.parent is None)
    assert root.name == "workflow access-request-workflow"
    assert "gen_ai.operation.name" not in root.attributes


def test_a_crashed_task_is_an_error_span(spans):
    def broken(call):
        raise RuntimeError("the model is down")

    ev.run_one("agent", by_category("standard_by_email"), 1, ScriptedModel(broken), "test")
    finished = spans.get_finished_spans()
    root = next(s for s in finished if s.parent is None)
    assert root.status.status_code.name == "ERROR"
    chat = next(s for s in finished if s.name == "chat scripted")
    assert chat.status.status_code.name == "ERROR"
    assert any(e.name == "exception" for e in chat.events)


def test_tracing_off_records_nothing():
    tracing.set_provider(None)
    _, record = injected_run()
    assert record["outcome"] == "granted"


def test_a_traced_run_writes_its_spans_and_the_report_reads_them(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "RUNS_DIR", tmp_path)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    model = ScriptedModel(lambda call: reply(tool_use("finish", {"outcome": "needs_clarification"}, "c1")))
    run_dir = ev.execute(split="validation", arm="agent", limit=3, run_id="traced", model=model, trace=True)
    assert tracing._provider is None
    assert json.loads((run_dir / "meta.json").read_text())["traces"] == ["file"]
    lines = (run_dir / tracing.TRACES_FILE).read_text().splitlines()
    assert len(lines) == 6  # three tasks, each a task span and one model call
    summary = traces.summarize(traces.load_spans(run_dir))
    assert summary["agent"]["tasks"] == 3 and len(summary["agent"]["model_ms"]) == 3
    assert "| Tasks traced | 3 (" in traces.render(summary)


def test_the_report_counts_only_refusals_as_refusals(spans, tmp_path):
    injected_run()
    path = tmp_path / tracing.TRACES_FILE
    with path.open("w") as out:
        for span in spans.get_finished_spans():
            out.write(json.dumps(tracing._span_dict(span), default=list) + "\n")
    summary = traces.summarize(traces.load_spans(tmp_path))["agent"]
    # Both adds name a rule: the first was allowed by it, the second refused.
    assert summary["tools"] == {"ok": 1, "policy_denied": 1}
    assert dict(summary["refusals"]) == {ONE_GRANT_RULE: 1}


def test_an_untraced_run_writes_no_spans(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "RUNS_DIR", tmp_path)
    model = ScriptedModel(lambda call: reply(tool_use("finish", {"outcome": "needs_clarification"}, "c1")))
    run_dir = ev.execute(split="validation", arm="agent", limit=2, run_id="plain", model=model)
    assert not (run_dir / tracing.TRACES_FILE).exists()
    assert "traces" not in json.loads((run_dir / "meta.json").read_text())


def test_percentile_is_nearest_rank():
    assert traces.percentile([], 50) is None
    assert traces.percentile([5.0], 95) == 5.0
    assert traces.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 50) == 5
    assert traces.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 95) == 10


def test_a_failed_http_try_is_an_event_on_the_model_call(spans):
    class Response:
        status_code = 429
        headers = {"retry-after": "30"}

    with tracing.model_span("claude-haiku-5-5", "anthropic"):
        record_http_error(Response())
        Response.status_code = 200
        record_http_error(Response())
    chat = spans.get_finished_spans()[0]
    assert [e.name for e in chat.events] == ["http_error"]
    assert chat.events[0].attributes["http.response.status_code"] == 429
    assert chat.events[0].attributes["retry_after"] == "30"
