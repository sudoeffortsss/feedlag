# Checks that need no cloud at all. The provider is a stand-in that makes up ids.

mock_provider "azurerm" {
  mock_resource "azurerm_log_analytics_workspace" {
    defaults = {
      id = "/subscriptions/0/resourceGroups/x/providers/Microsoft.OperationalInsights/workspaces/x"
    }
  }
  mock_resource "azurerm_container_app_environment" {
    defaults = {
      id = "/subscriptions/0/resourceGroups/x/providers/Microsoft.App/managedEnvironments/x"
    }
  }
}

variables {
  subscription = "00000000-0000-0000-0000-000000000000"
  image        = "ghcr.io/someone/feedlag-compare@sha256:0123456789012345678901234567890123456789012345678901234567890123"
}

run "nobody_can_call_it" {
  command = plan

  assert {
    condition     = length(azurerm_container_app.job.ingress) == 0
    error_message = "The job fetches its own work, so it needs no address."
  }
}

run "it_never_runs_twice" {
  command = plan

  assert {
    condition     = azurerm_container_app.job.template[0].max_replicas == 1
    error_message = "Two of them would share one log and cost twice as much."
  }
}

run "it_is_the_size_the_prices_are_worked_out_for" {
  command = plan

  assert {
    condition = (
      azurerm_container_app.job.template[0].container[0].cpu == 1
      && azurerm_container_app.job.template[0].container[0].memory == "2Gi"
    )
    error_message = "compare/measure.py works out the price of one processor and 2 GiB."
  }
}

run "a_tag_is_not_a_version" {
  command = plan
  variables {
    image = "ghcr.io/someone/feedlag-compare:latest"
  }
  expect_failures = [var.image]
}
