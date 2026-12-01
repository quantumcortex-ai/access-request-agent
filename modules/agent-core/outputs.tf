output "app_id" {
  description = "Resource ID of the Container App. The deploy identity needs a role on it to create revisions."
  value       = azurerm_container_app.this.id
}

output "app_fqdn" {
  description = "The app's address."
  value       = azurerm_container_app.this.ingress[0].fqdn
}

output "environment_id" {
  value = azurerm_container_app_environment.this.id
}

output "identity" {
  description = "The agent's identity. Make its principal the Entra administrator of the PostgreSQL server when state.kind is \"postgres\"."
  value = {
    id           = azurerm_user_assigned_identity.agent.id
    client_id    = azurerm_user_assigned_identity.agent.client_id
    principal_id = azurerm_user_assigned_identity.agent.principal_id
  }
}

output "audit_container_url" {
  value = local.audit_container_url
}

output "app_insights_id" {
  value = local.app_insights_id
}

output "slot_fqdns" {
  description = "The two slots' addresses (ADR 0009): a traffic label gives the revision holding it <app>---<label>.<environment domain>."
  value = {
    for slot in ["a", "b"] : slot => "${var.names.app}---${slot}.${azurerm_container_app_environment.this.default_domain}"
  }
}

output "sign_in_redirect_uris" {
  description = "Every redirect URI the sign-in registration lists: each public app's address and its two slots. With the split, that's the agent and the approval app."
  value = [
    for host in flatten([
      for app in concat([azurerm_container_app.this], azurerm_container_app.approval) : concat([app.ingress[0].fqdn], [
        for slot in ["a", "b"] : "${app.name}---${slot}.${azurerm_container_app_environment.this.default_domain}"
      ])
    ]) : "https://${host}/.auth/login/aad/callback"
  ]
}

output "deploy_identity" {
  description = "The deploy identity's client ID, for azure/login in the deploy workflow. Null when var.deploy is null."
  value       = var.deploy == null ? null : azurerm_user_assigned_identity.deploy[0].client_id
}

output "split" {
  description = "With var.split: the tool server's and the approval app's resource IDs, the approval app's address, and the identities the caller assigns the tool server's app roles to (agent: Tools.Call, approval: Approvals.Record). Null without the split."
  value = local.split ? {
    tool_server_app_id            = azurerm_container_app.tool_server[0].id
    approval_app_id               = azurerm_container_app.approval[0].id
    approval_url                  = "https://${azurerm_container_app.approval[0].ingress[0].fqdn}"
    tools_call_principal_id       = azurerm_user_assigned_identity.agent.principal_id
    approvals_record_principal_id = azurerm_user_assigned_identity.peer["approval"].principal_id
  } : null
}
