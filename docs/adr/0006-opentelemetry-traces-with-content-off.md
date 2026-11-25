# 0006. OpenTelemetry traces, with request text left out

- Status: Accepted; content rule superseded by [ADR 0007](0007-trace-content-by-what-the-data-is.md)
- Date: 2026-11-23

## Context
The eval reports totals for a whole run: completions, wrong grants, refusals by rule, tokens and cost. It can't say
where the time in one task went, which model call was slow, or which call through the gateway a rule refused,
without reading the audit log and the records side by side. Running this in production would need that view per
request, in whatever monitoring the team already uses.

## Decision
- Traces use OpenTelemetry and its GenAI semantic conventions (`gen_ai.*`). One task is one trace: a task span,
  with a `chat <model>` span for every model call and an `execute_tool <tool>` span for every call through the
  gateway under it. A rate-limit wait and the approval step are events on the span they happen in.
- Spans carry the model, token counts, cost at list price, the stop reason, the tool names the model asked for, the
  gateway's outcome, the rule that allowed or refused the call, and the number of matches. They never carry the request, the prompts or
  the model's reply. The conventions make that content opt-in, and the habit matters more than the fact that the
  requests here are generated.
- A policy refusal is not an error span. It's the system doing its job. A malformed call or a crashed task is.
- Tracing is off unless `--trace` is given, and the package depends only on the OpenTelemetry API, so a normal run
  and the tests behave as before. With `--trace`, spans always go to `traces.jsonl` in the run's folder, and also to
  an OTLP endpoint or Azure Application Insights when the standard environment variables name one. The code doesn't
  pick a vendor.

## Consequences
- `python -m access_agent.traces runs/<id>` reports latency, cost and refusals per arm from the file, with no
  backend at all.
- A model call's span includes any rate-limit wait, so its latency is the latency the task saw, not the service's.
  The waits are counted beside it.
- The Azure Monitor exporter is still a beta release. It's an optional extra, so nothing else depends on it.
- Seeing why the model chose a tool still means reading the records, since the spans hold no text. A team that
  wants the text in its traces can add it behind a setting, with the data handling that implies.
