# Build plan: the tool server and approval app (ADR 0013)

Target: running on Azure, gated and measured, in time for the Lab piece on 2026-12-29. Each phase ends green
(`ruff check . && ruff format --check . && pytest -q`) and is pushed as its own commits. Nothing in Azure changes
until the maintainer has seen the Terraform plan and said to apply it.

## Phase 1: the split, in code (about 1.5 days)

1. **An approvals port.** `approval.ask_owner` takes an object with `question(user_id, group_id)` and
   `decision(run_id)` instead of the directory. `LocalApprovals(directory)` keeps today's behaviour for evals and
   tests: it reads the names and records the answer it's given. `RemoteApprovals(client)` reads the names from the
   tool server and, on resume, reads the decision the tool server recorded. It never writes one.
   Check: every existing test passes unchanged in meaning; a new test shows `RemoteApprovals` can't record.
2. **The tool server** (`tool_server.py`, FastAPI, `uvicorn --factory access_agent.tool_server:create_app`).
   - `POST /runs` registers a run: run ID, arm, actor and the request text. The gateway for that run is built from
     this record on every call, so its facts about the request come from the tool server's copy.
   - `/mcp`: the five gateway tools over Streamable HTTP, the same schemas as ADR 0012. The run ID rides in the
     call's `_meta`; an unknown run is a failed call.
   - `POST /runs/{run}/approvals` opens an approval for the pair the gateway named, with a key and an expiry, and
     returns the link on the approval app's slot address. `GET /approvals/{run}?k=` shows the question.
     `POST /approvals/{run}` records the answer and who gave it; `GET /runs/{run}/decision` gives the agent the
     outcome. `GET /api/pending` counts waiting approvals for the deploy's stage check.
   - `auth.py`: validates Entra access tokens with PyJWT against the tenant's published keys (cached): signature,
     issuer, audience, expiry and the app role each route needs (`Tools.Call` or `Approvals.Record`). Locally,
     `TOOL_SERVER_AUTH=off` turns it off, and the server refuses to start that way inside Container Apps.
   Check: tests for every route with good, wrong-audience, wrong-role, expired and unsigned tokens, signed with keys
   the test makes. The gateway's rules and audit rows are the same as the in-process path on the dev set.
3. **The agent's client side.** `RemoteTools` in `mcp_tools.py`: the same `call` and tool list as `McpTools`, over
   Streamable HTTP to `TOOL_SERVER_URL`, with a token from the agent's managed identity. `TOOL_TRANSPORT=remote`
   picks it. `server.py` registers each run, asks the tool server to open the approval instead of making its own
   key, and on `GET /api/runs/{run}` resumes a waiting run whose decision has arrived. The approval app sends the
   owner back to that page. The agent's own `/approvals` routes go.
   Check: an end-to-end test with all three apps in one test process (auth off), a request that pauses, an answer
   through the approval app, and the run finishing with one grant and the same audit rows as today.
4. **The approval app** (`approval_app.py`): `GET /a/{run}?k=` shows the question from the tool server,
   `POST` records the answer with the signed-in person from the sign-in headers, then links back to the run on the
   agent. Token from its own managed identity. Check: tests with a fake tool server, and the escaping tests the
   agent's page has today.
5. **One image, three commands.** The Dockerfile stays one image; each app's command picks its factory. The image
   check is unchanged.

## Phase 2: Terraform (about 1 day)

6. `modules/agent-core`, behind a new `split` variable (null keeps the single app), in `split.tf`.
   - One image for all three apps. `ACCESS_AGENT_APP` picks what a container serves (`src/access_agent/serve.py`, now
     the image's command). A command per app would outlive the placeholder image each new app starts on, because the
     deploy only swaps images.
   - Tool server: internal ingress, its own user-assigned identity, the state share mounted (it writes under
     `/state/<its revision>`), the audit container's append role, `APPROVAL_APP_NAME`, `TOOL_SERVER_TENANT_ID` and
     `TOOL_SERVER_AUDIENCE`. One replica.
   - Approval app: external ingress, its own identity with no Azure role, the agent's sign-in registration (its
     addresses join `sign_in_redirect_uris`), `TOOL_SERVER_APP_NAME` and `TOOL_SERVER_AUDIENCE`.
   - The agent keeps the state mount: its runs and checkpoints live there. It gains `TOOL_SERVER_APP_NAME` and
     `TOOL_SERVER_AUDIENCE`, drops `AUDIT_CONTAINER_URL` and loses the audit role. `split.agent_keeps_audit_role`
     keeps the role while a running deployment moves over, because its serving revision still writes the log; set it
     back to false after the first split deploy.
   - A Terraform change to the agent's template makes a revision with an Azure-made suffix and no traffic: azurerm
     sends the suffix only when it changes, and traffic stays on the slot revisions. The deploy then stages from that
     template.
   - The deploy identity gets Container Apps Contributor on all three apps.
   - Output `split`: the two new app IDs, the approval app's address and the principals the caller assigns roles to.
7. The caller creates the tool server's API registration (directory rights): version 2 tokens, `Tools.Call` and
   `Approvals.Record` as application roles, assignment required, each role assigned to one identity. `deploy/lab`
   does it behind `split_apps` (default true; `use_postgres` turns it off). QC's layer does the same in QC-LandingZone.
8. `terraform fmt`, `validate`, `trivy config` and a plan, shown to the maintainer with the cost. **Apply only on the
   maintainer's word.**

## Phase 3: deploy, gate and roll back as one (about 1 day)

9. `rollout.py stage --peer <tool server> --peer <approval app>` stages the one image on each peer in the agent's
   free slot, in that order, then on the agent. Each peer revision is `<peer>--<slot>-<commit>`, waits for Azure to
   call it healthy, takes the slot's label and, on public ingress, must name itself on its slot's `/healthz`. A
   peer's own address isn't used (the agent and the approval links use the slot's), so its traffic stays on
   `latestRevision` and its revisions with no slot and no traffic are retired as it goes, the placeholder included.
   - Before anything changes, the agent's revision in the slot is asked for `/api/pending`. The agent's answer is the
     higher of its own waiting runs and its paired tool server's waiting approvals, and names the tool server's
     revision: a GitHub runner can't reach internal ingress, so the agent asks for it. Anything held stops the stage.
   - After the agent is staged, its `/api/pending` must name the tool server revision just staged. That one call
     proves the token, the internal address and the role between the two; a mismatch stops before any traffic moves.
   - `canary`, `promote` and `rollback` stay one traffic write on the agent. `promote --peer` also retires idle peer
     revisions; `rollback --peer` turns the restored slot's peer revisions back on first if they'd been turned off.
10. The gate's tasks run against the paired tool server. With a tool server, the agent's `POST /api/gate/tasks`
    registers each task as a scratch run (`POST /runs` with `scratch: <task id>`, a fresh run ID each time): a fresh
    in-memory company set up for the task, no audit sink, the task's scripted owner answering on the tool server
    (`POST /runs/<run>/scratch/answer`, only for a pair the gateway asked about, with the answer taken from the
    task's label), and `POST /runs/<run>/scratch/score` working out grants and calls with the same `eval.score` a local
    eval uses, then dropping the copy. Only validation and probe tasks; the request must be the task's own.
11. `deploy.yml` reads `TOOL_SERVER_APP` and `APPROVAL_APP` from the `production` environment and passes them as
    peers to `stage`, `promote` and `rollback`; with neither set it deploys the single app as before. The gate and the
    decision are unchanged.
    Check: the tests drive the CLI through stage, a 10% canary and a planted failing gate, and every app's live
    release is still up and serving with the agent's traffic back on it. Still to do on Azure: a rollback drill,
    recorded in `results/`.

Before the first split deploy: set the two variables, and after it set `split.agent_keeps_audit_role` back to false
(phase 2, item 6).

## Phase 4: measure and write up (half a day)

12. Run the deploy set over the split against the current baseline; record completion, wrong grants, new refusals,
    cost, per-call latency warm and the first call after a quiet spell. Results folder with a README.
13. Update the README and ADR 0013 with what was measured, and the Lab piece's figures from the results folder.

## Not in this build
- The person's own token on approval answers (MSAL in the browser): named in ADR 0013 as the next step.
- A private network: described in ADR 0013, not built or priced beyond list prices.
