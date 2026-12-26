# The measuring job on Google Cloud Run, for compare/. It touches nothing of the pipeline on AWS.
#
#   tofu init -backend-config=path=$HOME/.feedlag-google/terraform.tfstate
#   tofu apply -var project=... -var image=...
#
# A worker pool, because our workers fetch their work themselves. A service would have to listen on a
# port, and a job is stopped after a while. It is built switched off. compare/measure.py turns it on
# for each run, because Google charges for a machine that is on, also when it does nothing.

terraform {
  required_version = ">= 1.11"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }

  backend "local" {}
}

variable "project" {
  description = "The id of the Google Cloud project to build in."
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
  description = "Northern Virginia, like the pipeline on AWS and the job on Azure."
  type        = string
  default     = "us-east4"
}

provider "google" {
  project = var.project
  region  = var.region
}

resource "google_project_service" "needed" {
  for_each           = toset(["run.googleapis.com", "logging.googleapis.com"])
  service            = each.key
  disable_on_destroy = false # something else in the project may need them too
}

# The job talks to nobody. Without this it would get an account that can edit the whole project.
resource "google_service_account" "nobody" {
  account_id   = "feedlag-compare"
  display_name = "Has no rights at all"
}

resource "google_cloud_run_v2_worker_pool" "job" {
  name                = "feedlag-compare"
  location            = var.region
  deletion_protection = false
  depends_on          = [google_project_service.needed]

  scaling {
    manual_instance_count = 0
  }

  template {
    service_account = google_service_account.nobody.email

    containers {
      image   = var.image
      command = ["python"]
      args    = ["-m", "compare.job", "--stay"]

      resources {
        limits = {
          cpu    = "1"
          memory = "2Gi"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [scaling] # compare/measure.py switches it on and off
  }
}

output "name" {
  value = google_cloud_run_v2_worker_pool.job.name
}

output "project" {
  value = var.project
}

output "region" {
  value = var.region
}
