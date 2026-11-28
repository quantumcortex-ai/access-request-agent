output "app_id" {
  description = "Resource ID of the Container App. The deploy identity needs a role on it to create revisions."
  value       = azurerm_container_app.this.id
}

output "app_fqdn" {
  description = "The app's address. The sign-in registration's redirect URI is https://<this>/.auth/login/aad/callback."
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
