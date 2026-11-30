# 0013. Run the tool server in its own container

- Status: Proposed
- Date: 2026-11-30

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
Proposed for the Lab build:

- A second container app, the tool server, runs in the same Container Apps environment. It serves the gateway
  behind the MCP server from ADR 0012 over Streamable HTTP, and holds the directory, the approvals table and the
  audit log's append role, on an identity of its own. The agent app keeps the model's role, the trace publisher's
  role, and its graph checkpoints and runs. It holds no directory state and can't write the audit log.
- The tool server checks every caller. A Container App has one ingress, and the approval page below needs a
  public address, so the tool server's ingress is external and every route needs a token. The MCP endpoint takes
  the agent's managed identity alone, with a token for the tool server's audience. The approval page takes a
  person's sign-in.
- The tool server records the owner's answer. The approval link goes to an approval page the tool server serves
  on its own external address. The owner signs in there, and the tool server records the answer after checking the
  signed-in person is the group's owner the directory names, or records who actually answered, as today. The agent
  learns the outcome from the tool server and can't write an approval. Without this step the split protects the
  directory and leaves the approval, the one check between a request and a restricted grant, where it is now.
- Revisions are paired by slot, not by traffic. Each agent revision calls the tool server's revision with the
  same slot label, at its label address (ADR 0009), and the deploy stages both from one commit into the same free
  slot. The agent's traffic split then decides both: a canary or a rollback is still one traffic write on the agent
  app, and the tool server's own traffic weights don't matter.
- Both scale to zero. The tool server runs 0.25 vCPU and 0.5 GiB, minimum zero replicas, like the agent.
- Live requests move to MCP with it. ADR 0012 kept live requests direct because a request can wait hours for an
  owner. Over HTTP, each tool call is its own request and nothing has to stay connected across the wait, so that
  reason goes away.

## Alternatives
- Keep it in-process (today). No cost, no new moving parts. The gateway still stops a prompt injection. Code in
  the process can still reach the directory and write an approval.
- A sidecar container in the same app. One revision holds both, so versions pair automatically and there's no
  second cold start. The directory share can be mounted into the sidecar only. As far as we know, a Container App's
  managed identity is available to every container in it, so the identity wouldn't split. Check that before
  choosing it.
- A second identity in the same process. It changes nothing for code already running in the process, which can
  read any token the process holds.

## Open question
Whether the approval page belongs on the tool server or in a third small app. A third app would let the tool server
take internal ingress only, at the cost of one more app to deploy and pair. Decide when this is accepted.

## Consequences
- The agent's process holds no way to change the directory or to approve a grant. A compromise of that process can
  still send requests to the tool server, and the gateway's rules still decide them.
- Cost: about nothing at today's use. Both apps fit in Container Apps' monthly free grant of 180,000 vCPU-seconds.
  A gated deploy keeps both busy for 40 minutes, near 1,800 vCPU-seconds. One tool-server replica kept warm all
  month would cost $4-5 at Azure's list prices, an estimate we haven't measured. The environment, the hop between apps
  and a second public image on GHCR cost nothing.
- Latency: a request after a quiet spell can wake both apps in turn, which adds an estimated 5-15 s to its first
  tool call. Warm, a tool call goes from about 0.15 ms to a few milliseconds, against 3-4 s of model time a request.
- Work, roughly two to three days. `agent-core` gets a second app, identity and role assignments. The approval page
  and its sign-in move to the tool server. Stage, gate and rollback in `rollout.py` handle a pair, and the gate's
  tasks run against the paired tool server.
- The approval flow changes for the person answering, who signs in on the tool server's address, and the sign-in
  registration needs that redirect address.
- Evals and tests keep the in-process path from ADR 0012, so a local run still needs no Azure.
