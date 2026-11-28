# 0008. Run on Azure Container Apps, from one core module and two layers

- Status: Accepted
- Date: 2026-11-28

## Context
The agent runs on one machine today. The Operations layer of the series asks for what a laptop can't show: its own
identity, a canary that runs the release gate (ADR 0005) against a new version before anyone uses it, a rollback in
one step, traces (ADR 0006 and 0007) and an audit log the agent can't change. The Operations piece reports only what
that build measures, so the build comes first.

Two people need to run it. We run our own instance and measure it. A reader of the series should be able to deploy
the same thing in their own Azure subscription and get comparable numbers. If the two ran different code, our
numbers would describe something the reader doesn't have.

## Decision
- **Hosting.** Azure Container Apps on the Consumption plan, scaled to zero, 0.5 vCPU and 1 GiB a replica, in
  multiple-revision mode so two versions can share traffic. The image is a public package on GitHub's container
  registry.
- **Terraform, one core and two layers.**
  - `modules/agent-core` holds the workload: the app and its revisions, the identity, the audit storage, the
    traces and the approval endpoint. It carries no names, IDs or settings of ours. It's released by tag, states
    provider ranges, and is written with the providers' own resources rather than Azure Verified Modules, so a
    reader sees every setting. Each root that calls it pins exact provider versions.
  - `deploy/lab` is what a reader runs in their own subscription. It creates what the core needs, takes the reader's
    own Microsoft Foundry endpoint, and has a switch for a private network, off by default.
  - Our own instance has its own layer in our private landing-zone repository. It calls the same core at a pinned tag
    and adds our naming, alerts, budget and policy.
- **Identity.** One user-assigned managed identity and no keys. It may call models on the Foundry account and may
  only append to the audit log.
- **Audit log.** An append blob under a time-based immutability policy. The policy stays unlocked, with a short
  retention, while we test. Locking it is a separate decision, because a locked policy can't be shortened or
  removed. The SQLite triggers stay for local runs, and the writer gains the blob as a second sink.
- **Approval.** The group owner answers at an endpoint behind Container Apps' built-in sign-in with Microsoft Entra
  ID, limited to our tenant's users. The answer resumes the graph from its interrupt (`approval.py`).
- **Traces.** OpenTelemetry to Application Insights. The core creates a workspace and an Application Insights
  resource unless it's given one. Text in traces follows ADR 0007: on for this repo's generated data, behind its
  switch.
- **Release.** A new version deploys as a revision with no traffic. The rollout script sends it a canary share,
  runs the gate on the small model against that revision's own address, then moves all traffic to it or back to the
  previous revision in one command. A weekly gate run on unchanged `main` watches for model drift. The gate never
  uses the test set.
- **State across a wait.** An approval can wait longer than a replica lives, so the graph's checkpoints and the
  directory are kept in SQLite files on an Azure Files share, one set of files per revision, with at most one replica
  per revision. SQLite isn't safe with several writers on a network share, and during a canary two revisions run at
  once, so they never share a file. A paused request belongs to the revision that started it: the approval link uses
  that revision's own address, and a revision that loses its traffic stays up, serving nothing new, until its pending
  approvals finish or expire. A rollback works the same way.
  - `deploy/lab` has a switch for managed PostgreSQL instead, with LangGraph's Postgres checkpointer, for anyone
    running it with real users. The pinning stays, because a checkpoint written by one version shouldn't be resumed
    by another.
- **Data.** The generated directory of the made-up company, as everywhere else in this repo. A deployed request
  makes a real identity, trace and audit record, and changes no real directory.
- **Network.** No private endpoint, NAT gateway, dedicated workload profile or always-on replica on our instance.
  Each one alone would cost more than everything else here.

## Consequences
- A reader can deploy what we measured, at the same tag, and check our figures against their own.
- A fix to the agent's controls lands once, in the core, and both layers pick it up when they move to the new tag.
- Cost is an estimate until it's measured: about $1–5 a month at demonstration use, mostly model calls, from Azure's
  retail prices for East US 2 read on 2026-11-28. The free monthly grant covers the compute at that use. The private
  network switch adds an estimated $80–110 a month. The Operations piece reports measured cost per day, and the
  monthly figure follows after two weeks.
- The per-revision files cost cents on the share. The PostgreSQL switch adds an estimated $16 a month: about $12.40
  for the smallest burstable server and $3.70 for its 32 GiB minimum storage, from the same retail prices.
- The rollout script now tracks pending approvals: it takes a revision down only once none are left or they expire.
- Before release, two tests for state. Start a request that needs approval, let the app scale to zero, approve, and
  check that the run resumes and leaves one audit record per call. Then pause a request on one revision, shift the
  traffic to a new one, approve, and check that the old revision finishes it.
- The approval endpoint and the audit storage add two things to test before release: an approval from a user outside
  the tenant is refused, and the identity is refused an overwrite or a delete of the log.
