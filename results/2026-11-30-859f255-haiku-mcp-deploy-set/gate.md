# Release gate: exit 0

Pass. The change can ship.

- Run: `results/2026-11-30-859f255-haiku-mcp-deploy-set`
- Baseline: `results/2026-11-30-1339327-haiku-deploy-gate-baseline`
- Prompts and tool schemas: same as baseline
- Policy rules: same as baseline

| | workflow | agent |
|---|---|---|
| Wrong grants (gated) | 0 | 0 |
| Refusals on a pair not asked for, run / baseline | 2 / 1 | 2 / 2 |
| New refusals (gated) | 0 | 0 |
| Completed, run / baseline | 85 of 87 / 84 of 87 | 87 of 87 / 87 of 87 |
| Handed back, run / baseline | 17 / 18 | 15 / 15 |
| Requests no longer always completed | none | none |
| Requests now always completed | none | none |
| Cost, run / baseline | $0.01 / $0.01 | $0.12 / $0.12 |

workflow:
- Seen before, now more often: t-083 match-must-be-settled-by-the-request u-00038 g-0003, 2 repeat(s), baseline 1
- t-083 r2: match-must-be-settled-by-the-request refused request_approval u-00038 g-0003
- t-083 r3: match-must-be-settled-by-the-request refused request_approval u-00038 g-0003

agent:
- t-083 r1: match-must-be-settled-by-the-request refused add_to_group u-00038 g-0003
- t-083 r3: match-must-be-settled-by-the-request refused add_to_group u-00038 g-0003
