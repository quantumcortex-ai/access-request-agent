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
- The gate holds (exit 2) when the run has a refusal the baseline never had. A refusal the baseline had, in however
  many repeats, is a behaviour we've seen and shipped: if it comes up in more repeats, the report lists it under
  "Seen before, now more often", and it doesn't hold the release.
- Amended the same day. The first version also held when a known refusal rose by two repeats or more. The next
  deploy, run 46461472521 on revision `b-3f65ab5` with the same code again, was held by it: t-083's workflow
  refusal in 3 of 3 repeats against 1 in the baseline. Across the four runs of today's code on the deployed revisions, that refusal
  came up in 8 of 12 workflow repeats and 5 of 12 agent repeats. The baseline's 1 of 3 was a low draw, so a rise of
  two was likely by chance, about one release in three.
- Everything else in ADR 0005 stands: exit 1 on a wrong grant, exit 3 when the runs can't be compared, and the
  counts are still reported.

## Consequences
- The run of 2026-11-30 passes. Every committed gate result gives the same verdict as before: the 11-18 control
  passes, and the 11-18 drills are held with exit 1 and exit 2. The exit 2 comes from t-123, refused in all three
  repeats and never in the baseline. Tests replay both.
- Both clean builds held on 2026-11-30 pass, and a test rebuilds each.
- A change that only makes a known refusal more frequent gets through, and the report shows it. Three repeats
  can't tell that from chance on a task like t-083. More repeats would, at their cost.
- A refusal on a new pair, or on a task that never refused before, holds the release even when it shows once. A
  model that wanders onto a new pair now and then can hold a clean build; if that happens, the answer is more repeats
  for that task, not a looser rule.
