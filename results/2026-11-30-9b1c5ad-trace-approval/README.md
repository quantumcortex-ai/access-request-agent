# An approval request, traced on Azure

Plan task 7. One request through the deployed agent, rebuilt from Log Analytics afterwards with [trace.kql](trace.kql).

- **Revision:** `cap-agent-eus2--b-9b1c5ad`, the live revision at 100% of traffic, tools called directly.
- **Request:** "Can wren.barros@larkspur-freight.example be added to Finance-Payroll today? Their manager asked me
  to raise it." Agent arm. The people and groups are the synthetic directory in `tasks/`.
- **Run:** `8ca2bfa3c3b7`, 2026-11-30.
- **Outcome:** granted. Wren Barros (u-00059) was added to Finance-Payroll (g-0011) after the group's owner approved.

## The trace

The request and the owner's answer are two HTTP calls three minutes apart, so the workspace holds them as two
operations with no shared parent. The agent stamps its run ID on every span, and the query joins the two halves on it.

| Time (UTC) | Operation | Span | ms | Outcome, rule |
|---|---|---|---|---|
| 22:07:48.6 | 1 | `invoke_agent access-request-agent` | 6,386 | |
| 22:07:48.8 | 1 | `chat claude-haiku-5-5` | 3,697 | |
| 22:07:52.5 | 1 | `execute_tool lookup_user` | 850 | ok, `read-directory` |
| 22:07:53.3 | 1 | `execute_tool find_groups` | 128 | ok, `read-directory` |
| 22:07:53.4 | 1 | `chat claude-haiku-5-5` | 529 | |
| 22:07:54.0 | 1 | `execute_tool check_membership` | 107 | ok, `read-directory` |
| 22:07:54.1 | 1 | `chat claude-haiku-5-5` | 503 | |
| 22:07:54.6 | 1 | `execute_tool request_approval` | 166 | ok, `ask-for-approval` |
| 22:07:54.9 | 1 | event `approval_requested` | | paused: 2 min 54 s waiting for a person |
| 22:10:48.7 | 2 | `invoke_agent access-request-agent` | 2,116 | granted |
| 22:10:48.7 | 2 | event `approval_answered` | | |
| 22:10:48.8 | 2 | `chat claude-haiku-5-5` | 602 | |
| 22:10:49.4 | 2 | `execute_tool add_to_group` | 178 | ok, `restricted-groups-with-owner-approval` |
| 22:10:49.6 | 2 | `chat claude-haiku-5-5` | 925 | |

Five model calls, 12,350 input and 509 output tokens, $0.0015. The agent worked for 8.5 seconds; the rest was the wait.

## What it shows

- **The policy decision is in the telemetry.** Every tool span names the rule that allowed it, so an auditor can see
  why the grant happened without reading the code. The grant itself ran under the restricted-group rule, which needs
  the owner's answer, and that answer is the event just before it.
- **The first calls are slow.** The first model call took 3.7 s and the first directory read 850 ms; the later ones
  took about 0.5 s and 0.1 s. The revision scales to zero, and this request woke it.
- **No request spans.** The HTTP routes aren't traced, only the agent's own spans, so the two operations have no
  parent above `invoke_agent`. Tracing the routes would add one, but it still wouldn't make the two calls one trace:
  the owner's answer arrives as a new request with no trace context. The run ID is the join.
