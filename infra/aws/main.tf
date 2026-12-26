# The pipeline on AWS: what is kept, who may touch it, and three machines that run it.
#
#   ./pack-outside.sh && tofu init -backend-config=path=$HOME/.feedlag-aws/terraform.tfstate
#   tofu apply -var-file=$HOME/.feedlag-aws/feedlag.tfvars
#
# One command builds it, one takes it down again. The state file can hold secrets, so it lives next
# to the settings in the home folder and never in this repository.

terraform {
  required_version = ">= 1.11"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }

  backend "local" {}
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id] # stops before it touches the wrong account

  default_tags {
    tags = { project = var.name }
  }
}
