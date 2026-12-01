variable "resource_group_name" {
  description = "An existing resource group. The caller creates it, so it can follow its own naming and tags."
  type        = string
}

variable "location" {
  description = "Azure region, for example eastus2."
  type        = string
}

variable "names" {
  description = "Resource names. The caller sets them, so each deployment follows its own naming rules. Storage account names are 3-24 lowercase letters and digits and must be unique across Azure."
  type = object({
    identity      = string
    environment   = string
    app           = string
    audit_storage = string
    state_storage = string
    workspace     = optional(string)
    app_insights  = optional(string)
    # With var.split (ADR 0013): the tool server, the approval app and their identities.
    tool_server_app      = optional(string)
    tool_server_identity = optional(string)
    approval_app         = optional(string)
    approval_identity    = optional(string)
  })
}

variable "tags" {
  description = "Tags for every resource the module creates."
  type        = map(string)
  default     = {}
}

variable "foundry" {
  description = "The Microsoft Foundry account that serves the Claude models. The identity gets Foundry User on it."
  type = object({
    resource_id   = string
    resource_name = string
  })
}

variable "model" {
  description = "Model deployment name on the Foundry account."
  type        = string
  default     = "claude-haiku-5-5"
}

variable "image" {
  description = "Container image. Until the first release, a placeholder that answers HTTP; the deploy workflow replaces it with each new revision."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "port" {
  description = "Port the container listens on. The agent's image listens on 8000; the placeholder image answers on 80, so it shows as unhealthy until the first deploy."
  type        = number
  default     = 8000
}

variable "sign_in" {
  description = "Entra ID app registration that guards every path but /healthz. The caller creates it, because creating apps needs directory rights a subscription owner may not have. Give it the redirect URIs in the sign_in_redirect_uris output (the app's address and its two slots, ADR 0009), and let it issue ID tokens."
  type = object({
    client_id = string
    tenant_id = string
  })
}

variable "monitoring" {
  description = "An existing Log Analytics workspace and Application Insights to use. Leave null to create both, with names.workspace and names.app_insights."
  type = object({
    workspace_id    = string
    app_insights_id = string
  })
  default = null
}

variable "state" {
  description = "Where a paused request's state lives (ADR 0008). \"files\": SQLite on an Azure Files share, one set of files per revision. \"postgres\": a managed PostgreSQL server the caller creates; give its host and database, and make the module's identity its Entra administrator."
  type = object({
    kind              = string
    postgres_host     = optional(string)
    postgres_database = optional(string)
  })
  default = { kind = "files" }

  validation {
    condition     = contains(["files", "postgres"], var.state.kind)
    error_message = "state.kind is \"files\" or \"postgres\"."
  }
  validation {
    condition     = var.state.kind != "postgres" || (var.state.postgres_host != null && var.state.postgres_database != null)
    error_message = "state.kind \"postgres\" needs postgres_host and postgres_database."
  }
}

variable "network" {
  description = "Private network option: a subnet for the Container Apps environment (/23 or larger, delegated to Microsoft.App/environments), and whether ingress is internal only. Leave null for a public endpoint."
  type = object({
    infrastructure_subnet_id = string
    internal_only            = bool
  })
  default = null
}

variable "audit_retention_days" {
  description = "Days each audit record can't be changed or deleted. The policy stays unlocked so a test can shorten it; lock it in the portal or CLI only when you're sure, because a locked policy can't be shortened or removed."
  type        = number
  default     = 1
}

variable "max_replicas" {
  description = "Replicas per revision. Keep 1 with state.kind \"files\": SQLite isn't safe with several writers on a network share."
  type        = number
  default     = 1
}

variable "deploy" {
  description = "A GitHub Actions environment that deploys new revisions (ADR 0009). The module makes an identity that trusts that environment's OIDC token and holds Container Apps Contributor on this app only. Leave null to deploy some other way. Give owner_id and repository_id when the repository sends immutable subjects (`gh api repos/OWNER/REPO/actions/oidc/customization/sub` shows use_immutable_subject); the subject then names the IDs too, so a repository recreated under the same name can't sign in."
  type = object({
    identity_name = string
    repository    = string # owner/name
    environment   = string
    owner_id      = optional(number)
    repository_id = optional(number)
  })
  default = null

  validation {
    condition     = var.deploy == null || ((var.deploy.owner_id == null) == (var.deploy.repository_id == null))
    error_message = "deploy.owner_id and deploy.repository_id go together."
  }
}

variable "split" {
  description = <<-EOT
    Run the tool server and the approval app as their own apps beside the agent (ADR 0013). The tool server is the only
    process that opens the directory, the approvals and the audit log, on internal ingress; the approval app is where a
    group's owner answers, behind the same sign-in as the agent. Leave null for the single app.

    The caller creates the tool server's API registration, because that needs directory rights: version 2 access
    tokens, the application roles Tools.Call and Approvals.Record, assignment required, and each role assigned to one
    identity from the identities output (Tools.Call to the agent, Approvals.Record to the approval app). Its client ID
    is api_client_id.

    agent_keeps_audit_role keeps the agent's audit role while a running deployment moves over: its serving revision
    still writes the audit log until the deploy replaces it. Set it back to false after the first split deploy.
  EOT
  type = object({
    api_client_id          = string
    agent_keeps_audit_role = optional(bool, false)
  })
  default = null

  validation {
    condition     = var.split == null || var.state.kind == "files"
    error_message = "The tool server keeps its state in SQLite files: split needs state.kind \"files\"."
  }
  validation {
    condition = var.split == null || alltrue([
      for n in ["tool_server_app", "tool_server_identity", "approval_app", "approval_identity"] : var.names[n] != null
    ])
    error_message = "split needs names.tool_server_app, tool_server_identity, approval_app and approval_identity."
  }
}
