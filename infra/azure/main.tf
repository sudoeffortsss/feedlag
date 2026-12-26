# The measuring job on Azure Container Apps, for compare/. It touches nothing of the pipeline on AWS.
#
#   tofu init -backend-config=path=$HOME/.feedlag-azure/terraform.tfstate
#   tofu apply -var subscription=... -var image=...
#
# It runs as soon as it is built, because Azure has no size zero for a program that nobody calls.
# compare/measure.py switches it off and on. Azure charges less for a machine that does nothing, but
# it does charge.

terraform {
  required_version = ">= 1.11"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.16"
    }
  }

  backend "local" {}
}

variable "subscription" {
  description = "The id of the Azure subscription to build in."
  type        = string
}

variable "image" {
  description = "The image from `make image TARGET=compare`, by its fingerprint."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.image))
    error_message = "Name the image by its fingerprint (name@sha256:...). A tag can be moved."
  }
}

variable "region" {
  description = "Virginia, like the pipeline on AWS and the job on Google."
  type        = string
  default     = "eastus2"
}

provider "azurerm" {
  features {}
  subscription_id                = var.subscription
  resource_providers_to_register = ["Microsoft.App", "Microsoft.OperationalInsights"]
}

# Everything is in one group, so deleting the group is always a way to stop all costs.
resource "azurerm_resource_group" "all" {
  name     = "feedlag-compare"
  location = var.region
}

resource "azurerm_log_analytics_workspace" "logs" {
  name                = "feedlag-compare"
  resource_group_name = azurerm_resource_group.all.name
  location            = azurerm_resource_group.all.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
}

resource "azurerm_container_app_environment" "here" {
  name                       = "feedlag-compare"
  resource_group_name        = azurerm_resource_group.all.name
  location                   = azurerm_resource_group.all.location
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.logs.id
}

resource "azurerm_container_app" "job" {
  name                         = "feedlag-compare"
  resource_group_name          = azurerm_resource_group.all.name
  container_app_environment_id = azurerm_container_app_environment.here.id
  revision_mode                = "Multiple" # only then can a version be switched off and on again

  # No `ingress`: nobody can call it.
  template {
    min_replicas = 1
    max_replicas = 1

    container {
      name    = "job"
      image   = var.image
      command = ["python"]
      args    = ["-m", "compare.job", "--stay"]
      cpu     = 1.0
      memory  = "2Gi" # with one processor Azure offers this size and no other
    }
  }
}

output "group" {
  value = azurerm_resource_group.all.name
}

output "name" {
  value = azurerm_container_app.job.name
}

output "revision" {
  value = azurerm_container_app.job.latest_revision_name
}
