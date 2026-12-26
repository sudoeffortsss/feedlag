# Checks that need no cloud at all. The provider is a stand-in that makes up ids.

mock_provider "aws" {
  mock_data "aws_subnets" {
    defaults = { ids = ["subnet-b", "subnet-a"] }
  }
  mock_data "aws_ec2_instance_type_offerings" {
    defaults = { locations = ["us-east-1a", "us-east-1b"] }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/made-up" } }
  mock_resource "aws_lambda_function" { defaults = { arn = "arn:aws:lambda:us-east-1:123456789012:function:made-up" } }
  mock_resource "aws_sns_topic" { defaults = { arn = "arn:aws:sns:us-east-1:123456789012:made-up" } }
}

variables {
  account_id  = "123456789012"
  alert_email = "someone@example.com"
  image       = "ghcr.io/someone/feedlag@sha256:0123456789012345678901234567890123456789012345678901234567890123"
}

run "nobody_outside_can_knock" {
  command = plan

  assert {
    condition     = aws_vpc_security_group_ingress_rule.each_other.cidr_ipv4 == null
    error_message = "The only way in must be from another machine of the cluster."
  }
  assert {
    condition     = aws_instance.main.metadata_options[0].http_tokens == "required"
    error_message = "A machine's role must not be readable with a plain request."
  }
}

run "destroy_leaves_nothing_unless_told_otherwise" {
  command = plan

  assert {
    condition     = aws_s3_bucket.raw.force_destroy && !aws_dynamodb_table.ledger.deletion_protection_enabled
    error_message = "With throwaway on, destroy must be able to remove everything."
  }
}

run "what_was_collected_can_be_protected" {
  command = plan
  variables {
    throwaway = false
  }

  assert {
    condition     = !aws_s3_bucket.raw.force_destroy && aws_dynamodb_table.ledger.deletion_protection_enabled
    error_message = "With throwaway off, a destroy must not take the data with it."
  }
}

run "workers_are_spare_machines_unless_the_account_has_none" {
  command = plan

  assert {
    condition     = aws_autoscaling_group.workers.mixed_instances_policy[0].instances_distribution[0].on_demand_percentage_above_base_capacity == 0
    error_message = "The normal price is more than twice as high."
  }
}

run "a_new_machine_starts_at_full_speed" {
  command = plan
  assert {
    condition = (
      aws_instance.main.credit_specification[0].cpu_credits == "unlimited"
      && aws_launch_template.worker.credit_specification[0].cpu_credits == "unlimited"
    )
    error_message = "With standard a new t4g has a fifth of its speed to unpack everything with."
  }
}

run "free_credits_do_not_keep_the_budget_silent" {
  command = plan

  assert {
    condition     = aws_budgets_budget.month.cost_types[0].include_credit == false
    error_message = "Credits would be subtracted first, and the mail would come only after they ran out."
  }
}

run "nobody_releases_from_github_until_somebody_is_named" {
  command = plan

  assert {
    condition     = length(aws_iam_role.release) == 0
    error_message = "With nobody named there must be no role to borrow."
  }
}

run "a_wildcard_is_not_a_name" {
  command = plan
  variables {
    github_subject = "repo:someone@1/*:ref:refs/heads/main"
  }
  expect_failures = [var.github_subject]
}

run "a_tag_is_not_a_version" {
  command = plan
  variables {
    image = "ghcr.io/someone/feedlag:latest"
  }
  expect_failures = [var.image]
}
