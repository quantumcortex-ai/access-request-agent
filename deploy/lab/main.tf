# deploy/lab: the agent in your own subscription, as we run it (ADR 0008). Everything is named <type>-<name>; the two
# storage accounts add a short hash of the subscription and name, since their names are global.

data "azurerm_client_config" "current" {}

locals {
  suffix  = substr(sha1("${var.subscription_id}/${var.name}"), 0, 6)
  compact = replace(var.name, "-", "")
  tags    = merge({ workload = "access-request-agent", deployment = var.name }, var.tags)
  foundry = provider::azurerm::parse_resource_id(var.foundry_resource_id)
}

resource "azurerm_resource_group" "this" {
  name     = "rg-${var.name}"
  location = var.location
  tags     = local.tags
}

# Sign-in: a single-tenant registration that issues ID tokens, with no secret. Everyone in your tenant can sign in;
# set app_role_assignment_required on its service principal to limit it to assigned users.
resource "azuread_application" "sign_in" {
  display_name     = "app-${var.name}-approval"
  sign_in_audience = "AzureADMyOrg"
  owners           = []

  web {
    implicit_grant {
      id_token_issuance_enabled = true
    }
  }

  # azuread_application_redirect_uris owns the redirect URI, which needs the app's address.
  lifecycle {
    ignore_changes = [web[0].redirect_uris]
  }
}

resource "azuread_service_principal" "sign_in" {
  client_id = azuread_application.sign_in.client_id
  owners    = []
}

resource "azuread_application_redirect_uris" "sign_in" {
  application_id = azuread_application.sign_in.id
  type           = "Web"
  redirect_uris  = ["https://${module.agent.app_fqdn}/.auth/login/aad/callback"]
}

# Optional private network: the environment needs a /23 or larger subnet delegated to Container Apps.
resource "azurerm_virtual_network" "this" {
  count = var.private_network ? 1 : 0

  name                = "vnet-${var.name}"
  resource_group_name = azurerm_resource_group.this.name
  location            = var.location
  address_space       = ["10.40.0.0/22"]
  tags                = local.tags
}

resource "azurerm_subnet" "environment" {
  count = var.private_network ? 1 : 0

  name                 = "snet-${var.name}-cae"
  resource_group_name  = azurerm_resource_group.this.name
  virtual_network_name = azurerm_virtual_network.this[0].name
  address_prefixes     = ["10.40.0.0/23"]

  delegation {
    name = "containerapps"
    service_delegation {
      name    = "Microsoft.App/environments"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

# Optional PostgreSQL for paused-request state: the smallest burstable server, Entra sign-in only, with the agent's
# identity as its administrator.
resource "azurerm_postgresql_flexible_server" "state" {
  count = var.use_postgres ? 1 : 0

  name                          = "psql-${var.name}-${local.suffix}"
  resource_group_name           = azurerm_resource_group.this.name
  location                      = var.location
  version                       = "16"
  sku_name                      = "B_Standard_B1ms"
  storage_mb                    = 32768
  public_network_access_enabled = true
  zone                          = "1"
  tags                          = local.tags

  authentication {
    active_directory_auth_enabled = true
    password_auth_enabled         = false
    tenant_id                     = data.azurerm_client_config.current.tenant_id
  }
}

resource "azurerm_postgresql_flexible_server_firewall_rule" "azure" {
  count = var.use_postgres ? 1 : 0

  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.state[0].id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_postgresql_flexible_server_database" "state" {
  count = var.use_postgres ? 1 : 0

  name      = "agent_state"
  server_id = azurerm_postgresql_flexible_server.state[0].id
}

resource "azurerm_postgresql_flexible_server_active_directory_administrator" "agent" {
  count = var.use_postgres ? 1 : 0

  server_name         = azurerm_postgresql_flexible_server.state[0].name
  resource_group_name = azurerm_resource_group.this.name
  tenant_id           = data.azurerm_client_config.current.tenant_id
  object_id           = module.agent.identity.principal_id
  principal_name      = "id-${var.name}"
  principal_type      = "ServicePrincipal"
}

module "agent" {
  source = "../../modules/agent-core"

  resource_group_name = azurerm_resource_group.this.name
  location            = var.location
  tags                = local.tags
  image               = var.image
  port                = var.port
  model               = var.model

  names = {
    identity      = "id-${var.name}"
    environment   = "cae-${var.name}"
    app           = "ca-${var.name}"
    audit_storage = substr("staudit${local.compact}${local.suffix}", 0, 24)
    state_storage = substr("ststate${local.compact}${local.suffix}", 0, 24)
    workspace     = "log-${var.name}"
    app_insights  = "appi-${var.name}"
  }

  foundry = {
    resource_id   = var.foundry_resource_id
    resource_name = local.foundry["resource_name"]
  }

  sign_in = {
    client_id = azuread_application.sign_in.client_id
    tenant_id = data.azurerm_client_config.current.tenant_id
  }

  state = var.use_postgres ? {
    kind              = "postgres"
    postgres_host     = azurerm_postgresql_flexible_server.state[0].fqdn
    postgres_database = azurerm_postgresql_flexible_server_database.state[0].name
  } : { kind = "files" }

  network = var.private_network ? {
    infrastructure_subnet_id = azurerm_subnet.environment[0].id
    internal_only            = true
  } : null
}
