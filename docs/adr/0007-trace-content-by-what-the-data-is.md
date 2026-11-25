# 0007. Trace content by what the data is

- Status: Accepted
- Date: 2026-11-25
- Supersedes the content rule in [ADR 0006](0006-opentelemetry-traces-with-content-off.md). The rest of 0006 stands.

## Context
ADR 0006 left the request, the prompts and the model's reply out of every span. Its reason was that the GenAI
conventions make content opt-in, "and the habit matters more than the fact that the requests here are generated."
That's a default, not a decision. It never weighed what leaving text out costs against what putting it in risks.

What it costs is the view we need most. The most useful finding in this repo is that the model's behaviour changed
under the same model name. Given the same input on one validation request, the workflow's model picked a group in
6 of 9 runs from run 4 to run 6, and in none of 12 from run 7 (README, "The conclusion"). A trace with the text
shows that directly. Without it, you read the run records beside the trace. Text is also
what an eval set built from real traces is made of.

What putting text in risks depends on two things 0006 didn't separate:

- **What the data is.** The requests here are generated, at a made-up company. A pipeline that reads public sources
  carries public text, plus a little licensed text, such as paid newsletters. A review of a client's system carries
  that client's data.
- **Where the trace goes.** A local file or a trace store in our own tenant keeps the text under our access and
  retention rules. A third-party service keeps a copy under its rules.

## Decision
- Content capture is a switch, `--trace-content`, off unless given. It's separate from `--trace`, so a run can be
  traced without its text.
- **Generated or public data:** content may go in the trace. Secrets are stripped before export, and the trace
  store's retention is set before the first run.
- **Real user or client data:** content stays out. It goes in only when the trace store sits in the data owner's
  own tenant, with access and retention they set.
- **Where it goes:** a local file or a store in our own tenant first. A third-party service needs a stated reason
  and a retention limit.
- Everything else in ADR 0006 stands: the spans and their attributes, a policy refusal is not an error, `--trace` is
  off by default, and the code doesn't pick a vendor.

## Consequences
- Someone who copies this repo starts with text out of their traces. Turning it on is one flag and a reason.
- With content on, the trace report can show the request and the model's choice beside each refusal.
- A trace with content is data. The strip list for secrets is tested, like the gateway's rules.
- The same rule applies to QuantumCortex.AI's other pipelines: those that read public sources may capture text;
  client work doesn't, except in the client's tenant.
- Until the switch is built, traces stay as ADR 0006 describes them.
