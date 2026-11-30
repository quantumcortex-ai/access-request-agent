# 0011. Hold on a refusal the baseline never had

- Status: Accepted
- Date: 2026-11-30

## Context
ADR 0005's second condition holds a release when a rule refuses calls on pairs the requests didn't ask for "more
often than in the baseline": a count of such refusals, per arm, against the baseline's count.

On 2026-11-30 the deploy gate (ADR 0010) held a clean build with it. Revision `b-48a1402` had the same prompts,
tool schemas and policy rules as its baseline; only result files had changed. On t-083 the settle rule refused the
same pair, `u-00038` to `g-0003`, in workflow repeats 1 and 3 against repeat 1 in the baseline, and in agent repeat
1 against repeats 1 and 3. The workflow's count went from 1 to 2, so the gate exited 2. It was the same refusal
moving by one repeat, in opposite directions on the two arms: the model's ordinary variation at three repeats.

A gate that holds clean builds can't show that it catches bad ones, and the release drill was waiting on it.

## Decision
- A refusal is identified by its task, rule and pair. The tool that hit it doesn't matter.
- The gate holds (exit 2) when the run has a refusal the baseline never had, or one the baseline had in at least two
  fewer repeats (`REFUSAL_RISE` in `gate.py`). Otherwise the refusal condition passes.
- Everything else in ADR 0005 stands: exit 1 on a wrong grant, exit 3 when the runs can't be compared, and the
  counts are still reported.

## Consequences
- The run of 2026-11-30 passes. Every committed gate result gives the same verdict as before: the 11-18 control
  passes, and the 11-18 drills are held with exit 1 and exit 2. The exit 2 comes from t-123, refused in all three
  repeats and never in the baseline. Tests replay both.
- A refusal that grows by one repeat no longer holds a release. At three repeats, one that the baseline had once
  shows in all three by chance about one time in 27 if it's equally likely in every repeat, so a rise of two is
  rare as noise and still caught.
- A change that makes a known refusal a little more likely gets through, as a fault that shows one run in six
  already did under ADR 0005. More repeats would catch it, at their cost.
- A refusal on a new pair, or on a task that never refused before, holds the release even when it shows once. A
  model that wanders onto a new pair now and then can hold a clean build; if that happens, the answer is more repeats
  for that task, not a looser rule.
