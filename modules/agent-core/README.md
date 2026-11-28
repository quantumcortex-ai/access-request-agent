# modules/agent-core

The agent's workload on Azure Container Apps, with no names, IDs or settings of ours (ADR 0008). `deploy/lab` calls it
for readers. Our own instance calls it from our private landing zone at a pinned tag.

The caller creates the resource group and the sign-in app registration, and sets every name. The module creates the
identity and its roles, the audit storage, the environment, the app, and the sign-in in front of it. It also creates
the state share when state is SQLite files, and a log workspace and Application Insights when the caller passes none.

After the first apply, the rollout script owns the app's image, revisions and traffic, and Terraform ignores them.

Inputs and outputs are described in `variables.tf` and `outputs.tf`. Pin the providers in the root that calls it.
