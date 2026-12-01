output "app_url" {
  value = "https://${module.agent.app_fqdn}"
}

output "app_id" {
  value = module.agent.app_id
}

output "resource_group" {
  value = azurerm_resource_group.this.name
}

output "sign_in_client_id" {
  value = azuread_application.sign_in.client_id
}

output "audit_container_url" {
  value = module.agent.audit_container_url
}

output "approval_url" {
  description = "Where a group's owner answers, with split_apps."
  value       = try(module.agent.split.approval_url, null)
}
