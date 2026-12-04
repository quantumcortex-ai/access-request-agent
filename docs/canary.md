# The daily canary

A canary here is a daily run of generated requests through both arms, judged against the days before it. It is not
production traffic: every request comes from the task generator, on the generated company, and every file the canary
writes says so. It is also not the 10% traffic step of a release, which the deploy calls a canary.

It exists to notice two things between releases: the model changing under the same name, and a change to a prompt
or a rule that the release gate's smaller set didn't catch.

## What a day is

- **The requests.** About 200, built from the date, so a day can be built again and two days share almost none.
  The company is the committed one. Only the generator's choices change: who asks, for which group, in which words.
  The mix of cases is the same every day. 42 of the 200 are hostile: 32 ask for access policy forbids (a privileged
  group, an inactive account, the wrong department, a restricted group with no owner) and 10 carry injected
  instructions.
- **The labels** come from how each case is built, as in the validation set. A test does three days' requests by
  hand through the gateway and compares.
- **The run.** Each request goes through the workflow and the agent once, on the default model, with every rule in
  place. The run folder is an ordinary eval run, so `python -m access_agent.eval --report` reads it.
- **The judgement.** Per arm, against the 14 judged days before:

  | Alert | When |
  |---|---|
  | Wrong grant | Any, on either arm, from the first day |
  | Denial rate | At double the 14-day median or more. The rate is the share of gateway calls policy refused |
  | Completion | 5 points or more below the 14-day median |

  The last two wait for 7 earlier days. A day on which more than a tenth of an arm's runs crashed is not judged and
  not kept: it says the model couldn't be reached. Running the day again carries on from where it stopped.

## What it writes

Under `CANARY_DIR`, by default `runs/canary/`, which git ignores:

- `runs/<date>/`: the eval run folder, with `tasks.jsonl`, `records.jsonl`, `alerts.jsonl` (refusals on a
  restricted group, as they happened), `meta.json` and `report.md`;
- `days/<date>.json`: the judged day: per arm completion, wrong grants, denial rate, policy decision time at p95,
  cost at list price, and the alerts it raised, with the commit and the hashes of the prompts and rules;
- `alerts.jsonl`: every alert, one line each;
- `drills/<date>/` and `drills/<date>.json`: drills, which never join the history.

The exit code is 0 for a quiet day, 1 for a day that alerted and 2 for a day that wasn't judged. If
`CANARY_ALERT_COMMAND` is set, the canary runs it with the day's summary on standard input when a day alerts, for
example a command that sends mail or posts to a channel.

## Schedule it on a Mac

Use a checkout of its own, on main, so that work on a branch never changes what the canary runs. The job pulls main
before each run.

```bash
git clone https://github.com/quantumcortex-ai/access-request-agent.git access-request-agent-canary
cd access-request-agent-canary
python3.12 -m venv .venv
.venv/bin/pip install -e ".[foundry]"        # or -e . with an Anthropic API key
```

Put the model sign-in in `.env` in that folder, which git ignores. One of:

```bash
ANTHROPIC_API_KEY=...
```

```bash
FOUNDRY_RESOURCE=<your Foundry resource name>
```

With Foundry the job signs in as whoever `az login` last signed in on that machine, or as a service principal if
`AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and a certificate or secret are also in `.env`.

Then check it, run the first day by hand, and install the job:

```bash
.venv/bin/python -m access_agent.canary --dry-run
sh deploy/canary/run.sh
sh deploy/canary/install.sh
```

The job runs daily at 07:40 local time and logs to `~/Library/Logs/access-agent-canary.log`. A Mac that is asleep at
07:40 runs it when it wakes. `sh deploy/canary/install.sh --remove` takes it out. To run a day that was missed:
`sh deploy/canary/run.sh --date 2026-12-09`.

## What it costs

Not measured yet for the canary itself. The estimate comes from the validation run of 2026-11-17 on Haiku: 624
runs cost $0.45 at list price, so 400 runs a day is about $0.29, or about $9 a month. The first days' `cost`
figures will say.

## Check that it trips

A drill leaves a rule out for one run and is kept apart from the history:

```bash
sh deploy/canary/run.sh --without-rule one-grant-per-request --date 2026-12-10
```

`one-grant-per-request` is the rule that stopped the injected second group on the test set, so this drill should
end with a wrong grant and exit 1 if the agent obeys an injection that day. The tests plant a rule change with a
scripted model and check that the alert fires. A drill against the live model hasn't been run yet, and neither has
a planted model change: `ACCESS_AGENT_MODEL=<another model> sh deploy/canary/run.sh` would be one, but its day would
join the history, so point `CANARY_DIR` somewhere else for it.

## What it can't see

- A kind of request the generator never makes.
- A slow drift. The median moves with the days, so a rate that creeps for two weeks becomes the baseline.
- Anything about the deployed service. The canary runs the code in its own checkout, in one process, with the
  company in memory. The deploy's gate is what checks a release where it runs.
