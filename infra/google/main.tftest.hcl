# Checks that need no cloud at all. The provider is a stand-in that makes up ids.

mock_provider "google" {}

variables {
  project = "someone-123"
  image   = "ghcr.io/someone/feedlag-compare@sha256:0123456789012345678901234567890123456789012345678901234567890123"
}

run "it_costs_nothing_until_it_is_measured" {
  command = plan

  assert {
    condition     = google_cloud_run_v2_worker_pool.job.scaling[0].manual_instance_count == 0
    error_message = "Google charges for a worker pool that is on, also when it does nothing."
  }
}

run "destroy_can_remove_it" {
  command = plan

  assert {
    condition     = !google_cloud_run_v2_worker_pool.job.deletion_protection
    error_message = "By default Google's worker pools refuse to be deleted."
  }
}

run "it_is_the_size_the_prices_are_worked_out_for" {
  command = plan

  assert {
    condition     = google_cloud_run_v2_worker_pool.job.template[0].containers[0].resources[0].limits == tomap({ cpu = "1", memory = "2Gi" })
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
