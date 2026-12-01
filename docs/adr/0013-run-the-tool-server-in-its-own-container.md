# 0013. Run the tool server in its own container

- Status: Accepted
- Date: 2026-11-30, accepted 2026-12-01

## Context
ADR 0012 serves the agent's tools over MCP, but in-process: the MCP server, the gateway and the model loop share one
Python process, one container and one managed identity. That was the right first step, because it measured the
protocol alone. On 2026-11-30 the deploy set over MCP passed the gate against the direct baseline, at about 0.15 ms
a call.

A single process means the gateway (ADR 0001) is a boundary for the model and nothing else. A prompt injection can
only ask for tool calls, and the gateway decides those. Code running in the process can skip the gateway. That
includes a compromised dependency or a bug that runs attacker-supplied input. Today that code could reach:

- the directory, a SQLite file of the made-up company in the revision's state on the Azure Files share;
- the approvals table in the same file, which the gateway reads to allow a grant to a restricted group. The
  approval step (`approval.ask_owner`) writes the owner's answer there from inside the agent's graph, so the gateway
  trusts a row the agent's own process wrote;
- the audit log's append role and the model's Foundry role, both on the one identity.

In a real deployment the directory would be Entra ID through Microsoft Graph, and the process holding the gateway
would hold a credential that can change group membership. The Lab piece (2026-12-29) is about where that credential
lives. The honest answer today is "beside the model loop".

## Decision
Three container apps in the one Container Apps environment, each on an identity of its own:

- The tool server holds the gateway, the directory, the approvals table, the per-request state and the audit
  log's append role. It serves the gateway's tools over MCP's Streamable HTTP transport, and a small JSON API for
  runs and approvals. Its ingress is **internal**: it has no public address, and only apps in the same environment
  can reach it, at `<app>---<label>.internal.<environment domain>`. Internal ingress needs no virtual network and
  costs nothing extra.
- The agent keeps the model's Foundry role, the trace publisher and its graph checkpoints and runs. It holds no
  directory state and can't write the audit log or an approval. It registers each request's text with the tool
  server when the run starts, so the gateway's facts about the request (ADR 0003, 0004) never come from the agent's
  later calls.
- The approval app is small and public: the owner's link opens it, Container Apps' sign-in sits in front of it,
  and it shows the question and records the answer by calling the tool server. It runs no model and no graph.
- **Every call to the tool server carries a token, checked by the tool server itself.** Container Apps' built-in
  sign-in covers external ingress only, so the tool server validates the Entra token in its own code: signature,
  issuer, audience and an app role. The audience is the tool server's own registration. The agent's identity holds `Tools.Call`
  and the approval app's identity holds `Approvals.Record`. Neither role can do the other's job.
- **The tool server records the owner's answer.** It checks the approval's key and expiry, and records the owner the
  directory names beside the person who actually answered, as the agent does today. The agent learns the outcome
  from the tool server when the run resumes, and nothing it sends can write an approval.
- **Revisions are paired by slot, not by traffic.** The deploy stages all three apps from one commit into the same
  free slot (ADR 0009). The agent calls the tool server at the tool server's label address for its own slot, and
  approval links use the approval app's label address for that slot. A canary or a rollback is still one traffic
  write, on the agent app; the other two apps' traffic weights don't matter.
- All three scale to zero. The tool server and the approval app run 0.25 vCPU and 0.5 GiB, minimum zero replicas.
- Live requests move to MCP. ADR 0012 kept live requests direct because a request can wait hours for an owner.
  Over HTTP each tool call is its own request and nothing has to stay connected across the wait, so that reason goes
  away.

## A lab, not a production layout
The lab keeps two public addresses, the agent's and the approval app's, both behind Entra sign-in. The company is
made up and the directory is a SQLite file, so that's an acceptable risk here and it keeps the lab at about nothing a
month. A production deployment would put all three apps on a private network: the environment on its own subnet
with internal-only ingress, which the `private_network` switch in `deploy/lab` already does, private endpoints
for storage, Foundry and the logs, and a way in for the people who use it, such as a VPN gateway or the company's
existing network. At Azure's list prices a private endpoint is about $7 a month and this needs about four. The smallest VPN
gateway still sold is about $140 a month. Traffic is extra. We haven't built or measured
it.

## Alternatives
- Keep it in-process (ADR 0012). No cost, no new moving parts. The gateway still stops a prompt injection. Code in
  the process can still reach the directory and write an approval.
- Two apps, with the approval page on the tool server. One app fewer to deploy and pair, but the tool server needs
  external ingress for the page, so the app holding the directory faces the internet behind its token checks. Chosen
  against: internal ingress for the tool server costs nothing.
- A sidecar container in the same app. One revision holds both, so versions pair automatically. As far as we know,
  a Container App's managed identity is available to every container in it, so the identity wouldn't split.
- A second identity in the same process. It changes nothing for code already running in the process, which can
  read any token the process holds.
- The person's own token on every answer, from the approval page signing in with MSAL in the browser, so even the
  approval app couldn't make up an answer. Stronger, and the next step if this were real; it adds a browser sign-in
  library and a second registration with per-slot redirect addresses. The approval app is small and runs no model,
  so for the lab its role is the line we draw.

## Consequences
- The agent's process holds no way to change the directory or to approve a grant. A compromise of that process can
  still send requests to the tool server, and the gateway's rules still decide them.
- The approval app's identity can record an answer, so a compromise of that app could approve a pending request.
  It holds nothing else: no directory, no model, no audit role.
- Cost: about nothing at today's use. All three apps fit in Container Apps' monthly free grant of 180,000
  vCPU-seconds, and calls between apps in the environment aren't billed as requests. A gated deploy keeps the apps
  busy for about 40 minutes, near 2,400 vCPU-seconds. Keeping a tool-server replica warm all month would cost $4-5 at
  Azure's list prices, an estimate we haven't measured.
- Latency: a request after a quiet spell can wake the agent and then the tool server, which adds an estimated 5-15 s
  to its first tool call. Warm, a tool call goes from about 0.15 ms to a few milliseconds, against 3-4 s of model
  time a request. We'll measure both.
- Work, roughly three to four days: the tool server and approval app, the agent's client side, `agent-core` with
  two more apps, identities, roles and the internal ingress, and `rollout.py` staging, gating and rolling back three
  apps as one.
- The approval link changes address, from the agent's slot address to the approval app's, and the approval app's
  sign-in registration needs its redirect addresses.
- Evals and tests keep the in-process path from ADR 0012, so a local run still needs no Azure.
