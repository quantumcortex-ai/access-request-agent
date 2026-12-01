variable "subscription_id" {
  description = "The Azure subscription to deploy into."
  type        = string
}

variable "location" {
  description = "Azure region. It must have your Claude deployments on Foundry, or reach them."
  type        = string
  default     = "eastus2"
}

variable "name" {
  description = "Short name for this deployment, used in every resource name. Lowercase letters, digits and hyphens."
  type        = string
  default     = "agent-lab"

  validation {
    condition     = can(regex("^[a-z0-9-]{3,20}$", var.name))
    error_message = "name is 3-20 lowercase letters, digits or hyphens."
  }
}

variable "foundry_resource_id" {
  description = "Resource ID of your Microsoft Foundry account with the Claude deployments, for example /subscriptions/<id>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<name>."
  type        = string
}

variable "model" {
  description = "Model deployment name on your Foundry account."
  type        = string
  default     = "claude-haiku-5-5"
}

variable "image" {
  description = "Container image. Leave the placeholder until you've built the agent's image."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "port" {
  description = "Port the image listens on. The placeholder listens on 80, the agent's image on 8000."
  type        = number
  default     = 80
}

variable "private_network" {
  description = "Put the environment in its own virtual network with internal-only ingress, so you reach the app from inside that network. The storage accounts keep their public endpoints for now; their private endpoints are the next step of this option. Estimated $80-110 a month more when complete (ADR 0008)."
  type        = bool
  default     = false
}

variable "use_postgres" {
  description = "Keep paused-request state in managed PostgreSQL instead of SQLite files. For real users. Estimated $16 a month more (ADR 0008)."
  type        = bool
  default     = false
}

variable "split_apps" {
  description = "Run the tool server and the approval app as their own apps beside the agent (ADR 0013): the tool server on internal ingress, the only process that opens the directory and the audit log. It needs SQLite state, so use_postgres turns it off. Creates one more app registration, for the tool server's API, with two application roles."
  type        = bool
  default     = true
}

variable "tags" {
  type    = map(string)
  default = {}
}
