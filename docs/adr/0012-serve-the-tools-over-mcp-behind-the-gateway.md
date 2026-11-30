# 0012. Serve the tools over MCP, behind the gateway

- Status: Proposed
- Date: 2026-11-30

## Context
The Execution piece (QuantumCortex.AI, 2026-12-08) covers typed tool contracts, gateways and MCP. Its worked example
is this agent, whose five tools are Python methods on the gateway (ADR 0001): both arms call `gateway.call(name,
args)`, and the agent arm hands the model the schemas in `agent.TOOLS`. Nothing is served over MCP, so the piece
could only say what MCP would change. We chose to build it and measure instead.

Two things shape how. The comparison only means something if the transport is the one difference: the model must
see the same tool names, descriptions and schemas, and the gateway must stay the only path to the directory, with
its rules, audit rows and per-request state unchanged. And both arms are synchronous LangGraph graphs, while the MCP
client in the `mcp` SDK is asynchronous.

## Decision
- `mcp_tools.py` builds an MCP server for one run: the low-level `mcp.server.Server`, listing the five gateway
  tools with exactly the input schemas in `agent.TOOLS`, and answering each call with `gateway.call`. Its result is
  the gateway's `ToolResult` as JSON text, with `isError` set when the call failed or was refused. `finish` isn't
  served: it ends the run and touches no data.
- A client, `McpTools`, connects to that server in-process with `mcp.Client`, on an event loop in its own thread,
  and gives the graphs the same two things they use today: the tool schemas, read with `list_tools`, and a
  synchronous `call` that returns a `ToolResult`. The agent arm builds the model's tool list from `list_tools` plus
  `finish`.
- `TOOL_TRANSPORT=direct|mcp` (and `--transport` on the eval) picks the path for eval runs and for the deploy
  gate's tasks (`POST /api/gate/tasks`). `direct` stays the default. Live requests stay direct for now: one can
  wait hours for an owner's answer, and the connection's lifetime would have to cover that. Each run's
  `meta.json` records the transport. It isn't one of the fields two runs must share, so the gate compares an MCP run
  with a direct baseline, and that comparison is the measurement.
- The approval step doesn't change. `request_approval` over MCP returns the same "needed" result and the graph
  pauses as before. MCP's Elicitation would ask the client's user, and the person who answers is the group's owner,
  not whoever runs the agent.
- Not in this decision: an MCP endpoint on the deployed app for outside clients such as Claude Code. That needs its
  own sign-in decision and comes later, if at all.

## Consequences
- The piece can report what serving tools over MCP changed, from runs: completion, wrong grants, refusals, cost,
  and the time each tool call adds.
- MCP adds a hop and a serialisation step to every tool call, inside the process. A failure there shows as a tool
  error, not a crash, so the gate still counts it.
- The schemas have one source, `agent.TOOLS`. The server can't drift from what the direct path shows the model.
- Anything an MCP client can reach still goes through the gateway: MCP changes how a tool is reached, not who
  decides.
- One more dependency, `mcp`, pinned to a minor range like the others.
