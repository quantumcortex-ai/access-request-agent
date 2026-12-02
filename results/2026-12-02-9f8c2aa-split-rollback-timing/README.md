# One-command rollback after the first three-app release, timed on Azure

ADR 0013 plan item 11. The same drill as `results/2026-11-30-9b1c5ad-rollback-timing/`, run after the first release of
the split (agent, tool server and approval app). `rollback_timing.py` ran `rollout.rollback` five times on the live
agent, now with `--peer` for the tool server and the approval app as the deploy passes them, and promoted the release
again each time. The clock runs from the command to the first of five answers in a row from the agent's own address
that name the restored revision.

- **Release:** `cap-agent-eus2--b-9f8c2aa` at 100%, paired with `cap-agent-tools-eus2--b-9f8c2aa` and
  `cap-agent-approve-eus2--b-9f8c2aa`.
- **Rolled back to:** `cap-agent-eus2--a-c689080`, the single-app release before the split, left active at 0% in slot a
  by the promotion. This is the rollback an operator would run if the first split release went wrong.
- **Both slots were warm:** each answered `/healthz` before the first try, so no try waited on a cold start.
- **Code:** `rollout.py` at `9f8c2aa`, with `rollback_timing.py` taking `--peer`.

| Try | Command | Serving the old revision | Promote back |
|---|---|---|---|
| 1 | 5.0 s | 11.4 s | 14.1 s |
| 2 | 4.6 s | 10.4 s | 14.2 s |
| 3 | 4.9 s | 11.3 s | 14.0 s |
| 4 | 4.6 s | 10.3 s | 13.7 s |
| 5 | 4.4 s | 10.1 s | 13.9 s |

**Median 10.4 s, worst 11.4 s** from the command to the old revision answering every request. On 11-30, with one app,
it was a median of 9.1 s and a worst of 9.8 s.

## What the difference is

The command takes about 1.6 s longer: 4.6 s against 3.0 s. With peers, `rollout.rollback` reads each peer to find the
revision in the restored slot and turns it on if it's off. Here neither peer has a revision in slot a, so nothing was
turned on, but the reads still happen. The time from the command finishing to the old revision answering is about the
same as on 11-30, about 6 s, because that part is the one traffic write on the agent, as before.

## What it doesn't show

- **A rollback between two split releases.** Slot a still holds the single app, so this measures the way back to the
  release before the split. A split-to-split rollback needs a second split release in slot a, which comes with the
  next deploy.
- **That the restored single app works end to end.** The clock stops when it answers `/healthz`. It still runs its
  tools in process and writes the audit log with its own role, which it keeps while
  `split.agent_keeps_audit_role = true`. **Setting that to false removes the audit role this rollback target needs,
  so do it only once slot a holds a split release.**
- **A rollback from a cold target.** On 11-30 one cold try took 40.4 s. A target that has scaled to zero should be
  expected to take tens of seconds.
- **The tool server and the approval app moving back.** They stayed on `b-9f8c2aa` the whole time. The restored agent
  doesn't call them, and nothing reaches them except through the agent's slot.

The agent ended where it started: `b-9f8c2aa` at 100%, `a-c689080` at 0% and active, and both peers on `b-9f8c2aa`.
