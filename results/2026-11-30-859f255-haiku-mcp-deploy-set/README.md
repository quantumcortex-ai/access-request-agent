# The deploy set with the tools served over MCP

ADR 0012. The deploy set from ADR 0010 is 29 validation tasks, three repeats each, on both arms. It ran locally at
`859f255` with `--transport mcp`, and the release gate scored it against the stratified deploy baseline, which called the tools
directly. The prompts, tool schemas and rules matched. The baseline ran on the deployed revision at `1339327` and
this run locally on Foundry at `859f255`, so transport wasn't the only difference.

| | Workflow | Agent |
|---|---|---|
| Completed, MCP / direct baseline | 85 of 87 / 84 of 87 | 87 of 87 / 87 of 87 |
| Wrong grants | 0 | 0 |
| Refusals the baseline never had | 0 | 0 |
| Cost, MCP / baseline | $0.01 / $0.01 | $0.12 / $0.12 |

Gate exit 0. The full report is [gate.md](gate.md). The one refusal seen more often, `t-083`, is the noisy settle-rule
refusal ADR 0011 describes.

## What the hop costs

[overhead.py](overhead.py) makes 3,000 calls each way on one gateway, taking the three read tools in turn, with no
model and no network, after a warm-up. Over in-process MCP the median call took 0.18 ms against 0.03 ms direct, so MCP
added about 0.15 ms a call. The figures are in [overhead.json](overhead.json), from an Apple silicon Mac. An agent run makes four or five tool calls
and spends seconds in the model, so the hop doesn't show in a run's time. Over a network it would cost more: this
measures the protocol, not a remote server.
