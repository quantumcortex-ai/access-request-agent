# Exact versions, so a reader gets what we measured. State is local by default; add a backend block for anything
# you'll keep.
terraform {
  required_version = ">= 1.9"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "= 5.10.0"
    }
    azapi = {
      source  = "Azure/azapi"
      version = "= 2.13.0"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "= 3.9.0"
    }
  }
}

provider "azurerm" {
  features {}
  subscription_id     = var.subscription_id
  storage_use_azuread = true # the audit account has no shared key
}

provider "azapi" {
  subscription_id = var.subscription_id
}

provider "azuread" {}
