# One-command rollback, timed on Azure

Plan task 7. `rollback_timing.py` ran `rollout.rollback` five times on the deployed app, the way an operator would
after a bad promotion, then promoted the release again each time. The clock runs from the command to the first of
five answers in a row from the app's own address that name the restored revision.

- **Release:** `cap-agent-eus2--b-9b1c5ad` at 100%. **Rolled back to:** `cap-agent-eus2--a-ad09630`, the other slot,
  left active at 0% by the promotion (ADR 0009).
- **Code:** `rollout.py` with the two fixes below, run from the branch before it landed.

| Try | Command | Serving the old revision | Promote back |
|---|---|---|---|
| 1 | 3.1 s | 9.5 s | 14.2 s |
| 2 | 2.7 s | 9.1 s | 9.2 s |
| 3 | 3.4 s | 9.8 s | 13.4 s |
| 4 | 3.0 s | 8.8 s | 14.3 s |
| 5 | 3.1 s | 8.9 s | 13.5 s |

**Median 9.1 s, worst 9.8 s** from the command to the old revision answering every request. The command itself is
one read and one traffic write, about 3 s.

## What the first attempts found

- **The rollback failed after a promotion.** With no other revision taking traffic, it turned the other slot's
  revision on before moving traffic to it. Since ADR 0009 the promotion leaves that revision on, and Azure refuses to
  turn on a revision that's already on (`RevisionAlreadyInRequestedState`), so the command stopped before changing
  anything. The drill's rollback on 2026-11-30 happened during the canary, which only moves weights, so it never
  reached this path. A rerun of a deploy for the same commit had the same call. Both now turn a revision on only
  when it's off, and the test fake refuses the way Azure does.
- **A traffic write can come too early.** On the first measured try the app answered from the old revision after
  40.4 s, but promoting back was refused: Azure was still provisioning the rollback (`ContainerAppOperationInProgress`)
  although the address had already switched. The main address stayed on `a-ad09630` for a few minutes until it was
  promoted by hand. Traffic writes now wait 5 s and try again on that refusal, for up to two minutes, and the timing
  script puts the release back before it reports any failure.
- **A cold target is slower.** That 40.4 s was most likely a cold start: `a-ad09630` had taken no traffic for two
  hours and its minimum is zero replicas. In the five tries above it had a replica running. One cold observation isn't a measurement, but expect a rollback to a
  revision that has scaled to zero to take tens of seconds, not ten.
