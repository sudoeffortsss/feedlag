variable "account_id" {
  description = "The AWS account to build in, twelve digits."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "An AWS account id is twelve digits."
  }
}

variable "alert_email" {
  description = "Who gets the mails: when a month costs too much, and when the pipeline stands still."
  type        = string
}

variable "image" {
  description = "The version to start with. Later versions are put out by release/roll.py."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.image))
    error_message = "Name the image by its fingerprint (name@sha256:...). A tag can be moved."
  }
}

variable "github_subject" {
  description = <<-EOT
    Who on GitHub may release, exactly as GitHub writes it: whatever runs on one branch of one
    repository, for example repo:owner@123/feedlag@456:ref:refs/heads/main. Repositories made after
    July 15, 2026 have the two numbers in it. Left empty, nobody can release from GitHub.
  EOT
  type        = string
  default     = ""

  validation {
    condition     = var.github_subject == "" || can(regex("^repo:[^*?]+:ref:refs/heads/[^*?]+$", var.github_subject))
    error_message = "Name one repository and one branch, without wildcards."
  }
}

variable "name" {
  type    = string
  default = "feedlag"
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "main_machine" {
  description = <<-EOT
    Runs the cluster's control plane and Prometheus. k3s asks for 2 GB of memory at the very least,
    and that is all a t4g.small has. The C++ scheduler with every npm package in memory needs a
    t4g.medium, which AWS's free plan does not offer.
  EOT
  type        = string
  default     = "t4g.small"
}

variable "worker_machine" {
  type    = string
  default = "t4g.small"
}

variable "workers" {
  description = "How many worker machines to keep alive."
  type        = number
  default     = 2
}

variable "spare" {
  description = <<-EOT
    Use spare machines for the workers, at less than half the price. Some new accounts may not have
    them. Then set this to false, and workers to 1: a new account may use 5 processors at the normal
    price, and each machine has 2.
  EOT
  type        = bool
  default     = true
}

variable "cpu_credits" {
  description = <<-EOT
    For its price a t4g.small may use a fifth of its two processors. "unlimited" lets it go on at full
    speed when there is more to do, for 4 cents an hour and processor. "standard" never costs more, but
    a new machine then starts at a fifth of its speed, and that is when it has the most to do.
  EOT
  type        = string
  default     = "unlimited"

  validation {
    condition     = contains(["unlimited", "standard"], var.cpu_credits)
    error_message = "AWS knows unlimited and standard."
  }
}

variable "budget_usd" {
  description = "Send a mail when a month has cost this much."
  type        = number
  default     = 10
}

variable "throwaway" {
  description = "Destroying also deletes everything that was collected."
  type        = bool
  default     = true
}
