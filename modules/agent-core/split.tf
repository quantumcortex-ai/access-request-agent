# The split (ADR 0013): the tool server and the approval app, each its own app in the environment with its own
# identity. All three share one image; ACCESS_AGENT_APP picks what a container serves (src/access_agent/serve.py). Each
# app pairs with the others in its own slot (ADR 0009): a revision in slot a calls <app>---a.

locals {
  peers = local.split ? {
    tool_server = { app = var.names.tool_server_app, identity = var.names.tool_server_identity }
    approval    = { app = var.names.approval_app, identity = var.names.approval_identity }
  } : {}
}

resource "azurerm_user_assigned_identity" "peer" {
  for_each = local.peers

  name                = each.value.identity
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

# The tool server appends to the audit log; the approval app holds no Azure role at all. Its one permission is
# Approvals.Record on the tool server's API registration, which the caller assigns.
resource "azurerm_role_assignment" "tool_server_audit" {
  count = local.split ? 1 : 0

  scope              = azurerm_storage_container.audit.id
  role_definition_id = azurerm_role_definition.audit_appender.role_definition_resource_id
  principal_id       = azurerm_user_assigned_identity.peer["tool_server"].principal_id
  principal_type     = "ServicePrincipal"
}

# The tool server: internal ingress, so only apps in this environment reach it, and every call carries an Entra token
# it checks itself (Container Apps' sign-in covers external ingress only). One replica, like the agent: SQLite on the
# share. It writes under /state/<its revision>, so it never opens the agent's files.
resource "azurerm_container_app" "tool_server" {
  count = local.split ? 1 : 0

  name                         = var.names.tool_server_app
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.this.id
  revision_mode                = "Multiple"
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.peer["tool_server"].id]
  }

  ingress {
    external_enabled = false
    target_port      = var.port
    transport        = "auto"

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = 0
    max_replicas = 1

    container {
      name   = "tool-server"
      image  = var.image
      cpu    = 0.25
      memory = "0.5Gi"

      dynamic "env" {
        for_each = {
          ACCESS_AGENT_APP      = "tool-server"
          AZURE_CLIENT_ID       = azurerm_user_assigned_identity.peer["tool_server"].client_id
          AUDIT_CONTAINER_URL   = local.audit_container_url
          STATE_DIR             = "/state"
          APPROVAL_APP_NAME     = var.names.approval_app
          TOOL_SERVER_TENANT_ID = var.sign_in.tenant_id
          TOOL_SERVER_AUDIENCE  = var.split.api_client_id
        }
        content {
          name  = env.key
          value = env.value
        }
      }

      volume_mounts {
        name = "state"
        path = "/state"
      }
    }

    volume {
      name         = "state"
      storage_type = "AzureFile"
      storage_name = azurerm_container_app_environment_storage.state[0].name
    }
  }

  # The rollout script owns revisions and traffic after the first apply, as on the agent.
  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      template[0].revision_suffix,
      ingress[0].traffic_weight,
    ]
  }

  depends_on = [azurerm_role_assignment.tool_server_audit]
}

# The approval app: public, behind the same sign-in as the agent. No model, no graph, no directory: it shows the
# waiting question and records the answer through the tool server.
resource "azurerm_container_app" "approval" {
  count = local.split ? 1 : 0

  name                         = var.names.approval_app
  resource_group_name          = var.resource_group_name
  container_app_environment_id = azurerm_container_app_environment.this.id
  revision_mode                = "Multiple"
  workload_profile_name        = "Consumption"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.peer["approval"].id]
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
    max_replicas = 1

    container {
      name   = "approval"
      image  = var.image
      cpu    = 0.25
      memory = "0.5Gi"

      dynamic "env" {
        for_each = {
          ACCESS_AGENT_APP     = "approval"
          AZURE_CLIENT_ID      = azurerm_user_assigned_identity.peer["approval"].client_id
          TOOL_SERVER_APP_NAME = var.names.tool_server_app
          TOOL_SERVER_AUDIENCE = var.split.api_client_id
        }
        content {
          name  = env.key
          value = env.value
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      template[0].revision_suffix,
      ingress[0].traffic_weight,
    ]
  }
}

resource "azapi_resource" "approval_sign_in" {
  count = local.split ? 1 : 0

  type      = "Microsoft.App/containerApps/authConfigs@2024-03-01"
  name      = "current"
  parent_id = azurerm_container_app.approval[0].id
  body      = local.sign_in_body
}

# The deploy identity stages all three apps in a slot together, so it holds the same role on each.
resource "azurerm_role_assignment" "deploy_peer" {
  for_each = var.deploy == null ? {} : local.peers

  scope                = each.key == "tool_server" ? azurerm_container_app.tool_server[0].id : azurerm_container_app.approval[0].id
  role_definition_name = "Container Apps Contributor"
  principal_id         = azurerm_user_assigned_identity.deploy[0].principal_id
  principal_type       = "ServicePrincipal"
}
