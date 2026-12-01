# The access-request agent on Azure Container Apps (ADR 0008). Everything here is the workload itself; naming, tags,
# alerts, budgets and policy belong to the layer that calls it.

locals {
  create_monitoring = var.monitoring == null
  workspace_id      = local.create_monitoring ? azurerm_log_analytics_workspace.this[0].id : var.monitoring.workspace_id
  app_insights_id   = local.create_monitoring ? azurerm_application_insights.this[0].id : var.monitoring.app_insights_id
  connection_string = local.create_monitoring ? azurerm_application_insights.this[0].connection_string : data.azurerm_application_insights.given[0].connection_string
  use_files         = var.state.kind == "files"
  split             = var.split != null
}

# ---------------------------------------------------------------------------------------------------------------------
# Identity: one user-assigned identity, no keys. It calls the models and, without the split, appends to the audit log.

resource "azurerm_user_assigned_identity" "agent" {
  name                = var.names.identity
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_role_assignment" "foundry_user" {
  scope                = var.foundry.resource_id
  role_definition_name = "Foundry User"
  principal_id         = azurerm_user_assigned_identity.agent.principal_id
  principal_type       = "ServicePrincipal"
}

# ---------------------------------------------------------------------------------------------------------------------
# Audit log: append blobs in a container under a time-based immutability policy that allows appends. Entra only, no
# shared key. The identity's role can read and add, never overwrite or delete: the policy is the second guard.

# Public endpoint, Entra only: without a private network the app reaches storage over its public endpoint. Network
# rules can't help: the Consumption plan has no fixed outbound address to allow. The private tier adds private endpoints.
#trivy:ignore:AZU-0012
resource "azurerm_storage_account" "audit" {
  name                              = var.names.audit_storage
  resource_group_name               = var.resource_group_name
  location                          = var.location
  account_tier                      = "Standard"
  account_replication_type          = "LRS"
  min_tls_version                   = "TLS1_2"
  shared_access_key_enabled         = false
  default_to_oauth_authentication   = true
  allow_nested_items_to_be_public   = false
  infrastructure_encryption_enabled = true
  public_network_access             = "Enabled" # private endpoints arrive with the private tier's storage step
  tags                              = var.tags
}

locals {
  audit_container_url = "${azurerm_storage_account.audit.primary_blob_endpoint}${azurerm_storage_container.audit.name}"
}

resource "azurerm_storage_container" "audit" {
  name                  = "audit"
  storage_account_id    = azurerm_storage_account.audit.id
  container_access_type = "private"
}

resource "azurerm_storage_container_immutability_policy" "audit" {
  storage_container_resource_manager_id = azurerm_storage_container.audit.id
  immutability_period_in_days           = var.audit_retention_days
  protected_append_writes_enabled       = true
  locked                                = false
}

resource "azurerm_role_definition" "audit_appender" {
  name        = "Audit log appender (${var.names.app})"
  scope       = azurerm_storage_account.audit.id
  description = "Read the audit container and add blobs and appends. No overwrite, no delete."

  permissions {
    actions = ["Microsoft.Storage/storageAccounts/blobServices/containers/read"]
    data_actions = [
      "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read",
      "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/add/action",
    ]
  }

  assignable_scopes = [azurerm_storage_account.audit.id]
}

# With the split (ADR 0013) the tool server appends and the agent's role goes, unless split.agent_keeps_audit_role keeps
# it while a running deployment moves over.
moved {
  from = azurerm_role_assignment.audit_appender
  to   = azurerm_role_assignment.audit_appender[0]
}

resource "azurerm_role_assignment" "audit_appender" {
  count = local.split && !try(var.split.agent_keeps_audit_role, false) ? 0 : 1

  scope              = azurerm_storage_container.audit.id
  role_definition_id = azurerm_role_definition.audit_appender.role_definition_resource_id
  principal_id       = azurerm_user_assigned_identity.agent.principal_id
  principal_type     = "ServicePrincipal"
}

# ---------------------------------------------------------------------------------------------------------------------
# State across a wait (state.kind "files"): an Azure Files share mounted at /state. The app writes its SQLite files
# under /state/<revision name>, so two revisions in a canary never share a file. An SMB mount needs the account key,
# which Container Apps keeps in the environment's storage definition, not in the app.

# Public endpoint, for the same reason as the audit account. The share holds only paused-request state for a made-up
# company.
#trivy:ignore:AZU-0012
resource "azurerm_storage_account" "state" {
  count = local.use_files ? 1 : 0

  name                              = var.names.state_storage
  resource_group_name               = var.resource_group_name
  location                          = var.location
  account_tier                      = "Standard"
  account_replication_type          = "LRS"
  min_tls_version                   = "TLS1_2"
  allow_nested_items_to_be_public   = false
  infrastructure_encryption_enabled = true
  public_network_access             = "Enabled" # private endpoints arrive with the private tier's storage step
  tags                              = var.tags
}

resource "azurerm_storage_share" "state" {
  count = local.use_files ? 1 : 0

  name               = "state"
  storage_account_id = azurerm_storage_account.state[0].id
  quota              = 1
}

# ---------------------------------------------------------------------------------------------------------------------
# Logs and traces, unless the caller passes its own.

resource "azurerm_log_analytics_workspace" "this" {
  count = local.create_monitoring ? 1 : 0

  name                = var.names.workspace
  resource_group_name = var.resource_group_name
  location            = var.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
  daily_quota_gb      = 0.1 # caps the cost if something loops
  tags                = var.tags
}

resource "azurerm_application_insights" "this" {
  count = local.create_monitoring ? 1 : 0

  name                         = var.names.app_insights
  resource_group_name          = var.resource_group_name
  location                     = var.location
  workspace_id                 = azurerm_log_analytics_workspace.this[0].id
  application_type             = "other"
  retention_in_days            = 30
  local_authentication_enabled = false # Entra ID only
  tags                         = var.tags
}

data "azurerm_application_insights" "given" {
  count = local.create_monitoring ? 0 : 1

  name                = provider::azurerm::parse_resource_id(var.monitoring.app_insights_id)["resource_name"]
  resource_group_name = provider::azurerm::parse_resource_id(var.monitoring.app_insights_id)["resource_group_name"]
}

resource "azurerm_role_assignment" "traces_publisher" {
  scope                = local.app_insights_id
  role_definition_name = "Monitoring Metrics Publisher"
  principal_id         = azurerm_user_assigned_identity.agent.principal_id
  principal_type       = "ServicePrincipal"
}

# ---------------------------------------------------------------------------------------------------------------------
# The environment and the app.

resource "azurerm_container_app_environment" "this" {
  name                           = var.names.environment
  resource_group_name            = var.resource_group_name
  location                       = var.location
  logs_destination               = "log-analytics"
  log_analytics_workspace_id     = local.workspace_id
  infrastructure_subnet_id       = try(var.network.infrastructure_subnet_id, null)
  internal_load_balancer_enabled = try(var.network.internal_only, null)
  tags                           = var.tags

  # Azure creates every new environment with workload profiles and a built-in Consumption profile. Declared here so
  # Terraform doesn't try to remove it; Consumption pricing is unchanged.
  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

resource "azurerm_container_app_environment_storage" "state" {
  count = local.use_files ? 1 : 0

  name                         = "state"
  container_app_environment_id = azurerm_container_app_environment.this.id
  account_name                 = azurerm_storage_account.state[0].name
  share_name                   = azurerm_storage_share.state[0].name
  access_key                   = azurerm_storage_account.state[0].primary_access_key
  access_mode                  = "ReadWrite"
}

resource "azurerm_container_app" "this" {
  name                         = var.names.app
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.this.id
  revision_mode                = "Multiple" # two revisions share traffic during a canary
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.agent.id]
  }

  ingress {
    external_enabled = true
    target_port      = var.port
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = 0
    max_replicas = var.max_replicas

    container {
      name   = "agent"
      image  = var.image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.agent.client_id
      }
      env {
        name  = "FOUNDRY_RESOURCE"
        value = var.foundry.resource_name
      }
      env {
        name  = "ACCESS_AGENT_MODEL"
        value = var.model
      }
      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = local.connection_string
      }
      # Without the split the agent writes the audit log; with it, the paired tool server does (split.tf).
      dynamic "env" {
        for_each = local.split ? {
          TOOL_SERVER_APP_NAME = var.names.tool_server_app
          TOOL_SERVER_AUDIENCE = var.split.api_client_id
          } : {
          AUDIT_CONTAINER_URL = local.audit_container_url
        }
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name  = "STATE_BACKEND"
        value = var.state.kind
      }
      dynamic "env" {
        for_each = local.use_files ? { STATE_DIR = "/state" } : {
          POSTGRES_HOST     = var.state.postgres_host
          POSTGRES_DATABASE = var.state.postgres_database
        }
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "volume_mounts" {
        for_each = local.use_files ? [1] : []
        content {
          name = "state"
          path = "/state"
        }
      }
    }

    dynamic "volume" {
      for_each = local.use_files ? [1] : []
      content {
        name         = "state"
        storage_type = "AzureFile"
        storage_name = azurerm_container_app_environment_storage.state[0].name
      }
    }
  }

  # The rollout script owns revisions and traffic after the first apply: it deploys each image at 0%, runs the gate
  # against the new revision, then promotes or rolls back. Terraform doesn't fight it.
  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      template[0].revision_suffix,
      ingress[0].traffic_weight,
    ]
  }

  depends_on = [azurerm_role_assignment.foundry_user]
}

# Sign-in in front of every path but /healthz. ID tokens only, so there's no client secret anywhere. The approval app
# (split.tf) uses the same registration.
locals {
  sign_in_body = {
    properties = {
      platform = { enabled = true }
      globalValidation = {
        unauthenticatedClientAction = "RedirectToLoginPage"
        redirectToProvider          = "azureactivedirectory"
        excludedPaths               = ["/healthz"]
      }
      identityProviders = {
        azureActiveDirectory = {
          enabled = true
          registration = {
            clientId     = var.sign_in.client_id
            openIdIssuer = "https://login.microsoftonline.com/${var.sign_in.tenant_id}/v2.0"
          }
          validation = {
            allowedAudiences = [var.sign_in.client_id, "api://${var.sign_in.client_id}"]
          }
        }
      }
    }
  }
}

resource "azapi_resource" "sign_in" {
  type      = "Microsoft.App/containerApps/authConfigs@2024-03-01"
  name      = "current"
  parent_id = azurerm_container_app.this.id
  body      = local.sign_in_body
}

# The deploy identity (ADR 0009). GitHub's OIDC token for one environment of one repository is its only credential,
# so there's no secret to store or rotate. Its role covers the apps alone (with the split, all three, in split.tf): it
# creates revisions, moves labels and traffic, and can't touch the environment, storage or anything else in the group.
locals {
  # GitHub's subject names the repository as owner/name, or with immutable subjects as owner@<id>/name@<id>.
  deploy_subject_repo = var.deploy == null ? null : (
    var.deploy.owner_id == null
    ? "repo:${var.deploy.repository}"
    : format("repo:%s@%d/%s@%d", split("/", var.deploy.repository)[0], var.deploy.owner_id,
    split("/", var.deploy.repository)[1], var.deploy.repository_id)
  )
}

resource "azurerm_user_assigned_identity" "deploy" {
  count = var.deploy == null ? 0 : 1

  name                = var.deploy.identity_name
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_federated_identity_credential" "deploy" {
  count = var.deploy == null ? 0 : 1

  name                      = "github-${replace(var.deploy.repository, "/", "-")}-${var.deploy.environment}"
  user_assigned_identity_id = azurerm_user_assigned_identity.deploy[0].id
  issuer                    = "https://token.actions.githubusercontent.com"
  subject                   = "${local.deploy_subject_repo}:environment:${var.deploy.environment}"
  audience                  = ["api://AzureADTokenExchange"]
}

resource "azurerm_role_assignment" "deploy" {
  count = var.deploy == null ? 0 : 1

  scope                = azurerm_container_app.this.id
  role_definition_name = "Container Apps Contributor"
  principal_id         = azurerm_user_assigned_identity.deploy[0].principal_id
  principal_type       = "ServicePrincipal"
}
