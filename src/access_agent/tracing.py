"""Traces of every run, with OpenTelemetry.

    python -m access_agent.eval --arm both --limit 20 --trace
    python -m access_agent.traces runs/<run id>

Tracing is off unless `--trace` is given. With it on, each task is one trace: a
span for the task, and under it a `chat` span for every model call and an
`execute_tool` span for every call through the gateway. Names and attributes
follow OpenTelemetry's GenAI semantic conventions (`gen_ai.*`), so a trace
reads the same in any backend.

Where the spans go depends on the environment:

    always, with --trace                      runs/<run id>/traces.jsonl
    OTEL_EXPORTER_OTLP_ENDPOINT set           any OTLP backend: a collector, Jaeger, Langfuse
    APPLICATIONINSIGHTS_CONNECTION_STRING     Azure Application Insights

No request or reply text goes into a span: only the model, token counts, cost,
the stop reason, tool names, the gateway's outcome and the rule that refused.
The GenAI conventions make content capture opt-in, and this repo leaves it off
(ADR 0006).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

try:
    __version__ = version("access-agent")
except PackageNotFoundError:  # running from a checkout without an install
    __version__ = "0.1.0"

SERVICE = "access-request-agent"
TRACES_FILE = "traces.jsonl"
# Gateway outcomes that are a malformed call rather than a decision. A policy refusal is the system working.
CALL_ERRORS = {"invalid_input", "unknown_tool", "not_found", "error"}


# The provider this process traces with, or None: then every span is OpenTelemetry's no-op span.
_provider: Any = None


def set_provider(provider: Any) -> None:
    """Trace with `provider` from now on, or stop tracing with None. Tests use it with an in-memory exporter."""
    global _provider
    _provider = provider


def tracer() -> trace.Tracer:
    if _provider is None:
        return trace.NoOpTracer()
    return _provider.get_tracer("access_agent", __version__)


# Spans


@contextmanager
def task_span(arm: str, attributes: dict[str, Any]) -> Iterator[Span]:
    """One task, start to end. Model and tool spans nest under it."""
    if arm == "agent":
        name = f"invoke_agent {SERVICE}"
        extra = {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": SERVICE}
    else:
        name = "workflow access-request-workflow"
        extra = {}
    with tracer().start_as_current_span(name, attributes={"access_agent.arm": arm, **extra, **attributes}) as span:
        yield span


def finish_task(span: Span, record: dict[str, Any], cost: float | None) -> None:
    span.set_attribute("access_agent.outcome", str(record.get("outcome")))
    span.set_attribute("access_agent.completed", bool(record.get("completed")))
    span.set_attribute("access_agent.wrong_grants", len(record.get("wrong_grants", [])))
    span.set_attribute("access_agent.refusals", len(record.get("refusals", [])))
    span.set_attribute("access_agent.model_calls", int(record.get("model_calls", 0)))
    span.set_attribute("gen_ai.usage.input_tokens", int(record.get("input_tokens", 0)))
    span.set_attribute("gen_ai.usage.output_tokens", int(record.get("output_tokens", 0)))
    if cost is not None:
        span.set_attribute("access_agent.cost_usd", cost)
    if record.get("outcome") == "error":
        span.set_status(Status(StatusCode.ERROR, str(record.get("note", ""))[:200]))


@contextmanager
def model_span(model: str, endpoint: str, max_tokens: int | None = None) -> Iterator[Span]:
    """One model call. `endpoint` says which service answered: anthropic, foundry or scripted."""
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        # Claude on Foundry is still Anthropic's model; the endpoint attribute says which service served it.
        "gen_ai.provider.name": "anthropic",
        "gen_ai.request.model": model,
        "access_agent.endpoint": endpoint,
    }
    if max_tokens is not None:
        attributes["gen_ai.request.max_tokens"] = max_tokens
    with tracer().start_as_current_span(f"chat {model}", kind=SpanKind.CLIENT, attributes=attributes) as span:
        yield span


def record_reply(
    span: Span, reply: Any, model: str, response_model: str | None = None, response_id: str | None = None
) -> None:
    """Token counts, cost, the stop reason and the tools asked for. Never the text."""
    from .llm import cost_of

    span.set_attribute("gen_ai.response.model", response_model or model)
    if response_id:
        # The provider's id for this reply: what to quote when asking about a slow or odd call.
        span.set_attribute("gen_ai.response.id", response_id)
    span.set_attribute("gen_ai.response.finish_reasons", [reply.stop_reason or "unknown"])
    span.set_attribute("gen_ai.usage.input_tokens", reply.input_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", reply.output_tokens)
    span.set_attribute("access_agent.tool_calls_requested", [b.get("name", "") for b in reply.tool_uses()])
    cost = cost_of(model, reply.input_tokens, reply.output_tokens)
    if cost is not None:
        span.set_attribute("access_agent.cost_usd", cost)


@contextmanager
def tool_span(tool: str, actor: str) -> Iterator[Span]:
    """One call through the gateway, allowed or not."""
    attributes = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool,
        "gen_ai.tool.type": "function",
        "access_agent.actor": actor,
    }
    with tracer().start_as_current_span(f"execute_tool {tool}", attributes=attributes) as span:
        yield span


def record_tool(span: Span, outcome: str, rule_id: str | None, matches: int | None) -> None:
    """The gateway's outcome, the rule that decided (it allowed the call or refused it) and the lookup's matches."""
    span.set_attribute("access_agent.outcome", outcome)
    if rule_id:
        span.set_attribute("access_agent.rule_id", rule_id)
    if matches is not None:
        span.set_attribute("access_agent.matches", matches)
    if outcome in CALL_ERRORS:
        span.set_status(Status(StatusCode.ERROR, outcome))


def event(name: str, attributes: dict[str, Any] | None = None) -> None:
    """An event on whatever span is current. A no-op when tracing is off."""
    trace.get_current_span().add_event(name, attributes or {})


# Setup and export


def _span_dict(span: Any) -> dict[str, Any]:
    parent = span.parent.span_id if span.parent else None
    return {
        "name": span.name,
        "trace_id": f"{span.context.trace_id:032x}",
        "span_id": f"{span.context.span_id:016x}",
        "parent_id": f"{parent:016x}" if parent else None,
        "start_ns": span.start_time,
        "end_ns": span.end_time,
        "duration_ms": round((span.end_time - span.start_time) / 1e6, 3),
        "status": span.status.status_code.name,
        "attributes": dict(span.attributes or {}),
        "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in span.events],
    }


def jsonl_exporter(path: Path) -> Any:
    """A span exporter that appends one JSON line per finished span."""
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    class JsonlExporter(SpanExporter):
        def __init__(self) -> None:
            self.path = path

        def export(self, spans: Sequence[Any]) -> SpanExportResult:
            with self.path.open("a") as out:
                for span in spans:
                    out.write(json.dumps(_span_dict(span), default=list) + "\n")
            return SpanExportResult.SUCCESS

        def shutdown(self) -> None:
            return None

    return JsonlExporter()


def build_provider(run_dir: Path | None, *, run_id: str, commit: str | None = None) -> Any:
    """A tracer provider that writes to the run's folder, and to OTLP or Azure Monitor when they're configured.

    The server passes no folder: its spans go only to the backends, so nothing grows on the state share.
    """
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    except ImportError:
        raise SystemExit('Tracing needs the OpenTelemetry SDK. Run: pip install -e ".[tracing]"') from None

    attributes = {"service.name": SERVICE, "service.version": __version__, "access_agent.run_id": run_id}
    if commit:
        attributes["vcs.ref.head.revision"] = commit
    provider = TracerProvider(resource=Resource.create(attributes))
    if run_dir is not None:
        provider.add_span_processor(SimpleSpanProcessor(jsonl_exporter(run_dir / TRACES_FILE)))

    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError:
            raise SystemExit('OTLP export needs: pip install -e ".[tracing]"') from None
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))

    connection = os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING")
    if connection:
        try:
            from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter

            from .llm import azure_credential
        except ImportError:
            raise SystemExit('Application Insights export needs: pip install -e ".[azure]"') from None
        # Signed in with Entra ID, so it works on a resource with local auth (the instrumentation key) turned off.
        exporter = AzureMonitorTraceExporter(connection_string=connection, credential=azure_credential())
        provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def destinations() -> list[str]:
    """Where a traced run's spans go, for the run's meta.json."""
    where = ["file"]
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        where.append("otlp")
    if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        where.append("azure_monitor")
    return where


def setup(run_dir: Path | None, *, run_id: str, commit: str | None = None) -> Any:
    """Turn tracing on for this process. End with `teardown()` so every span is sent."""
    provider = build_provider(run_dir, run_id=run_id, commit=commit)
    set_provider(provider)
    return provider


def teardown() -> None:
    """Send what's still buffered and stop tracing."""
    if _provider is not None:
        _provider.shutdown()
    set_provider(None)
