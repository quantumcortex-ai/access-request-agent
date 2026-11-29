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
  value = "${azurerm_storage_account.audit.primary_blob_endpoint}${azurerm_storage_container.audit.name}"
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
  description = "Every redirect URI the sign-in registration lists: the app's address and its two slots."
  value = [
    for host in concat([azurerm_container_app.this.ingress[0].fqdn], [
      for slot in ["a", "b"] : "${var.names.app}---${slot}.${azurerm_container_app_environment.this.default_domain}"
    ]) : "https://${host}/.auth/login/aad/callback"
  ]
}

output "deploy_identity" {
  description = "The deploy identity's client ID, for azure/login in the deploy workflow. Null when var.deploy is null."
  value       = var.deploy == null ? null : azurerm_user_assigned_identity.deploy[0].client_id
}
