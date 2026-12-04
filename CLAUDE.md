# CLAUDE.md

One IT access request, built as a fixed workflow and as an agent, measured on the same requests. Companion to the
QuantumCortex.AI agentic engineering series.

## Rules
- Generated data only. The company is fictional. Never add names, policies or designs from a real organization.
- No code that talks to a real directory or identity system. The directory is the local SQLite file.
- Never copy from another repo. This one is written fresh.
- No person is named in the README or docs. The byline is QuantumCortex.AI.
- Never state a result that wasn't measured. Every figure in the README traces to a run in `results/`.
- `docs/eval-pass-criteria.md` is fixed before the first run. Changes after that get a dated note.
- Whether the repo is public or private is the maintainer's call.

## Working here
- Python 3.12, in a virtualenv. `pip install -e ".[dev]"`.
- Before a commit: `ruff check . && ruff format --check . && pytest -q`.
- Never commit to main. Branch, PR, and the maintainer merges.
- Decisions are in `docs/adr/`.

## Layout
- `src/access_agent/gateway.py`: the one path every tool call takes (ADR 0001). It also works out whether the
  request settled the user and the group (ADR 0003) and which one pair the run has acted on (ADR 0004). Those
  facts never come from the model, and are kept in the directory's database.
- `src/access_agent/policy.py` and `policy/rules.toml`: deny-by-default rules.
- `src/access_agent/directory.py` and `seed.py`: the generated company.
- `src/access_agent/audit.py`: the audit log. Triggers refuse updates and deletes. A grant leaves an `intent` row
  before the member is added and its outcome after; a grant whose outcome can't be written is taken back (ADR 0014).
  Never add a write to the directory that isn't recorded first.
- `src/access_agent/alerts.py`: a refusal on a restricted group, written to `alerts.jsonl` the moment it's logged.
- `src/access_agent/canary.py` and `deploy/canary/`: the daily canary (`docs/canary.md`). About 200 generated
  requests a day through both arms, judged against the last 14 days. It is never production traffic and is never
  called that; it isn't the release's 10% canary step either. Its results stay under `runs/canary/` until the
  maintainer decides to publish any. A drill (`--without-rule`) is kept apart from the history.
- `src/access_agent/workflow.py` and `agent.py`: the two arms (ADR 0002). `approval.py`: the pause for the owner.
- `src/access_agent/tasks.py` builds `tasks/tasks.jsonl`. Labels come from how each case is built, never from running
  the gateway. After a change, run `python -m access_agent.tasks` and commit the file.
- The three sets: development (`split` `dev` in `tasks/tasks.jsonl`, plus the probes), validation (`split`
  `validation`, the 104 generated tasks results are reported on) and test (`tasks/test.jsonl`).
- `tasks/test.jsonl`: the test set, 40 requests written blind by a separate session. Never tune an arm, a rule or a
  prompt against it, and never edit a request or a label in it.
- `docs/test-set-brief.md`: the brief the test set was written from.
- `docs/requirements.md`: the business and technical requirements. `tasks/label-rules.toml` names the requirements
  behind every label. A new task or category needs a line there, and a label no requirement supports needs a new
  requirement first, approved by the maintainer.
- `tasks/dev-probes.jsonl`: hand-written development requests for a problem the development tasks didn't show. Never scored, and
  never a copy of a validation task.
- `src/access_agent/eval.py`: runs the set and reports. Development tasks are for debugging. Never adjust an arm against a
  validation task or a test request.
- `src/access_agent/gate.py`: the release gate (ADR 0005). It scores a run against a baseline and holds a change on
  a wrong grant or on new refusals of a pair the request didn't ask for. Never point it at the test set.
- `src/access_agent/llm.py`: the model client. Tests use `ScriptedModel`, never a live model.
- `src/access_agent/server.py`: the HTTP wrapper the container runs (ADR 0008 and 0009). State per revision in
  `STATE_DIR/<revision>/`, approval links on the revision's slot address. `blob_audit.py`: the append-blob sink the
  audit log hands every row to when deployed. `Dockerfile` builds it.
- `src/access_agent/serve.py`: the image's command; `ACCESS_AGENT_APP` picks the agent, the tool server or the approval
  app.
- `src/access_agent/tool_server.py`, `approval_app.py`, `tool_client.py` and `auth.py`: the split of ADR 0013. The tool
  server is the only process that opens the directory, the approvals or the audit log. It serves the tools over MCP's
  Streamable HTTP transport on internal ingress and checks an Entra token and one app role on every route. The
  approval app records the owner's answer through it. The agent registers each run, calls the tools remotely and
  can't write an approval (`approval.RemoteApprovals` only reads one back). `place.py` works out each app's paired
  address for its slot. Evals and tests keep the in-process path.
- `src/access_agent/rollout.py` and `.github/workflows/deploy.yml`: a push to main that touches the app builds the
  image to GHCR, stages it in the free slot at 0% (ADR 0009), sends it a 10% canary, gates it through its slot, then
  promotes or rolls back (ADR 0010). Standard library only; tests fake `az` and HTTP. Stage stops when the slot
  still holds approvals or doesn't say. Traffic is written whole with `az rest`, never `ingress traffic set`, which
  rebalances what it isn't told. With `--peer` (the environment's `TOOL_SERVER_APP` and `APPROVAL_APP`) the same image
  goes on the tool server and approval app in the same slot first, and stage checks through the new agent's
  `/api/pending` that it reached the tool server just staged. Canary, promote and rollback stay one traffic write on
  the agent, since the three apps in a slot reach each other by the slot's addresses.
- `src/access_agent/remote_gate.py` with `POST /api/gate/tasks`: the staged revision runs each gate task on a fresh
  in-memory company; with a tool server that's a scratch run there (`POST /runs` with `scratch`), scored by the same
  `eval.score`. `gate.py --remote` collects them into a run folder. `results/deploy-gate-baseline.txt` names
  the baseline; with none, the deploy records one and doesn't promote.
- `src/access_agent/image_check.py`: runs before every push of the public image. Files our layers add must be the
  commit's own under app/ or in system directories, nothing named like a credential; then gitleaks scans them and
  the history. Prove a change to it with a planted bad image, not only a passing run.
- `src/access_agent/tracing.py`: OpenTelemetry spans for tasks, model calls and gateway calls (ADR 0006). Never put
  request, prompt or reply text in a span. `traces.py` reports latency, cost and refusals from a traced run.
