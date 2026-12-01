# deploy/lab

Run the agent in your own Azure subscription, the way we run ours (ADR 0008). It calls `modules/agent-core` at the
same commit, so what you deploy is what we measured.

## What you need
- An Azure subscription where you can create resources and role assignments, including a custom role.
- Rights in your Entra ID tenant to create an app registration, for the sign-in in front of the app.
- A Microsoft Foundry account with a Claude deployment, `claude-haiku-5-5` by default.
- Terraform 1.9 or later and `az login`.

## Run it
```bash
cp terraform.tfvars.example terraform.tfvars   # set subscription_id and foundry_resource_id
terraform init
terraform plan -out lab.tfplan
terraform apply lab.tfplan
```

The app starts on a placeholder image that answers HTTP, so you can check the sign-in and the network before the
agent's own image exists. Every path but `/healthz` asks you to sign in with your tenant's account.

## What it creates
- A resource group, a user-assigned identity, and a Container Apps environment and app scaled to zero.
- An audit storage account with no shared key. The identity can read and add to the `audit` container, never
  overwrite or delete, and an unlocked immutability policy guards it too.
- A second storage account with an Azure Files share for paused-request state, one set of SQLite files per revision.
- A Log Analytics workspace capped at 0.1 GB a day, and Application Insights with local auth off.
- An app registration for sign-in that issues ID tokens and has no secret.
- With `split_apps` (the default, ADR 0013), two more apps in the same environment, each with its own identity: the
  tool server on internal ingress, the only process that opens the directory and appends to the audit log, and the
  approval app, where a group's owner answers, behind the same sign-in. The agent keeps the state share for its own
  runs and loses the audit role. A second app registration is the tool server's API: version 2 tokens, the roles
  `Tools.Call` (assigned to the agent) and `Approvals.Record` (the approval app), assignment required, no secret.

## Options
- `split_apps = false`: the single app of ADR 0008, which opens the directory and the audit log itself. `use_postgres`
  turns the split off too, because the tool server keeps SQLite state.
- `use_postgres = true`: managed PostgreSQL for paused-request state, Entra sign-in only, with the agent's identity as
  its administrator. Estimated $16 a month more.
- `private_network = true`: a virtual network for the environment with internal-only ingress. Private endpoints for
  the two storage accounts are the next step of this option.

## Cost
At demonstration use, an estimated $1-5 a month, most of it model calls. Compute stays inside Container Apps' free
monthly grant at that use. These are estimates from Azure's retail prices, not measurements.

## Clean up
`terraform destroy` removes everything. The audit container's immutability policy is unlocked, so it doesn't block
the delete once its retention has passed.
