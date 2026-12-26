# Who may do what. Nobody has a password or a long-lived key: machines have roles.

data "aws_iam_policy_document" "machines" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

# What the poller, the workers and the checks need, and nothing else. In particular, nobody here can
# delete the table or the bucket, or empty the queue.
data "aws_iam_policy_document" "pipeline" {
  # A shell on a machine, and the one command a release sends, both go through AWS's own service. So
  # no machine needs an open port. There is a ready-made policy for this, but that one can also read
  # every parameter in the account.
  statement {
    actions = [
      "ssm:UpdateInstanceInformation",
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]
    resources = ["*"]
  }

  statement {
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.raw.arn}/*"]
  }

  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.raw.arn]
  }

  statement {
    actions = [
      "sqs:SendMessage",
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.updates.arn]
  }

  statement {
    actions = [
      "dynamodb:BatchGetItem",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
      "dynamodb:Scan",
      "dynamodb:UpdateItem",
    ]
    resources = [aws_dynamodb_table.ledger.arn, "${aws_dynamodb_table.ledger.arn}/index/*"]
  }
}

locals {
  parameters = "arn:aws:ssm:${var.region}:${var.account_id}:parameter/${var.name}"
}

data "aws_iam_policy_document" "main" {
  source_policy_documents = [data.aws_iam_policy_document.pipeline.json]

  # It makes up the word that lets a machine join the cluster. So this never passes through here or
  # through the state file. The other three are put there by hand, once. See README.md.
  statement {
    actions   = ["ssm:PutParameter"]
    resources = ["${local.parameters}/join-word"]
  }

  statement {
    actions   = ["ssm:GetParameter"]
    resources = [
      for name in ["join-word", "image-token", "mongo-uri", "people-key"] : "${local.parameters}/${name}"
    ]
  }
}

data "aws_iam_policy_document" "worker" {
  source_policy_documents = [data.aws_iam_policy_document.pipeline.json]

  statement {
    actions   = ["ssm:GetParameter"]
    resources = [for name in ["join-word", "image-token"] : "${local.parameters}/${name}"]
  }
}

locals {
  roles = {
    main   = data.aws_iam_policy_document.main.json
    worker = data.aws_iam_policy_document.worker.json
  }
}

resource "aws_iam_role" "machine" {
  for_each           = local.roles
  name               = "${var.name}-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.machines.json
}

resource "aws_iam_role_policy" "machine" {
  for_each = local.roles
  name     = "pipeline"
  role     = aws_iam_role.machine[each.key].id
  policy   = each.value
}

resource "aws_iam_instance_profile" "machine" {
  for_each = local.roles
  name     = "${var.name}-${each.key}"
  role     = aws_iam_role.machine[each.key].name
}
