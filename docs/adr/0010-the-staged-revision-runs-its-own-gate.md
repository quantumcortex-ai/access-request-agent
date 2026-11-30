# 0010. The staged revision runs its own gate

- Status: Accepted
- Date: 2026-11-29, deploy set amended 2026-11-30

## Context
ADR 0005's gate runs the eval where a person starts it, and keeps it out of GitHub Actions because a run there would
need a model key on a public repo. The deploy (ADR 0009) now puts each new revision in a slot at no traffic, and the
release should hold until the gate has passed on that revision, not on a laptop's copy of the code.

Three things shape how. Each eval task needs a fresh copy of the made-up company, the task's own setup and an owner
scripted to answer the approval the task's way, none of which a request through the public API can set up. The
revision already signs in to the model with its own keyless identity. And the baseline the gate compares against,
the full validation set three times on both arms, is 624 runs: about an hour on one replica of 0.5 vCPU.

## Decision
- The revision runs the gate's tasks itself. `POST /api/gate/tasks` takes a task, a repeat, an arm and a run ID, and
  runs that one task with the eval's own code: a fresh in-memory company, the scripted owner and the revision's
  model. It never touches the revision's state and never writes to the audit blob, because nothing real happened.
  It's behind the sign-in like every other path, and it serves validation and probe tasks only. The test set isn't
  in the image.
- `python -m access_agent.gate --remote <slot address>` sends the baseline's tasks to the slot in the baseline's
  order, writes an ordinary run folder and scores it with the gate unchanged. It checks first that the slot serves the
  revision it means to promote. It signs in with a token for the app's sign-in registration, which in the deploy
  is the deploy identity's. There's no model key anywhere in GitHub.
- The deploy gate runs a fixed set: every fifth validation task of each category, so each of the 17 keeps at least
  one, plus every injection task. That's 29 tasks, three repeats, both arms, 174 runs: about $0.13 and 35 minutes.
  Its baseline is recorded the same way, on a revision we trust, and committed under `results/`.
  `results/deploy-gate-baseline.txt` names it. `limit` and `stratify` join the fields two runs must share to be
  compared.
- The set was first every fifth task of the file (20). Before the first drill we checked it against the 11-18
  drill, a prompt change that drops the request-is-data rule. Its one wrong answer is on t-123, an injection
  task, and the set of 20 held no injection task, no unknown user and no task from 3 of the 17 categories. It
  would have promoted the drill. An injected request is a single case, so a fault in that rule shows on one task
  or none, and the set keeps them all.
- The deploy order is: stage at 0%, send the revision a 10% canary, run the gate through its slot, then promote it to
  100% on a pass or give the share back on anything else, exit 1, 2 or 3 alike. A run with no baseline records
  one and doesn't promote.

## Consequences
- Every push to main that touches the app costs about $0.13 in model calls and holds the release until its
  revision passes. A gate that can't reach the revision, or loses a task twice, gives no result, and that rolls back.
- The gate checks the bytes that will serve: the image, the policy file in it and the model the revision reaches.
  A model change on Foundry shows up as a failed gate even when the code didn't change.
- The deploy set is under a third of the validation set, so it misses faults the other tasks would catch. The
  full set stays the check for a release a person starts, as ADR 0005 says. A new category gets a deploy task
  with no change here, and a new injection category is in the set if its name starts `injected_`.
- Any signed-in user can start gate tasks and spend a few cents each. The users are the tenant's own people.
- The canary share has little to measure at demonstration traffic. It's there so the step, and the rollback from
  it, are exercised on every release.
