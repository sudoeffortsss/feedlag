# Somebody outside. The alarms in monitor/ run on the main machine and die with it. This function is
# on none of our machines: AWS wakes it, it looks (src/feedlag/outside.py) and prints three numbers,
# and CloudWatch compares them with the limits here. An alarm mails when it starts to ring, and then
# not again before it has stopped. So a whole night of trouble is one mail.

locals {
  outside = "${var.name}-outside"
  every   = 10 # minutes

  alarms = {
    MinutesFeedNotRead = {
      above = 10
      mail  = "Nobody has read npm's feed for this many minutes. Look first whether the main machine answers. If it does, the log of the poller says whether npm is down or the poller stopped on purpose."
    }
    MinutesOverdue = {
      above = 10
      mail  = "An update was due this many minutes ago and no worker took it. Look first whether the workers are alive. If they are, there may be more to do than we may ask npm for."
    }
    LinesWithoutEntry = {
      above = 0
      mail  = "This many lines from npm's feed were kept, and the ledger does not know them. Look first whether the poller is down: it puts them in when it is back. If it is not, feedlag check prints which ones."
    }
  }
}

resource "aws_iam_role" "outside" {
  for_each = { outside = "lambda", clock = "scheduler" }
  name     = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "${each.value}.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "outside" {
  for_each = {
    clock = { "lambda:InvokeFunction" = aws_lambda_function.outside.arn }
    outside = {
      "dynamodb:BatchGetItem" = aws_dynamodb_table.ledger.arn
      "dynamodb:GetItem"      = aws_dynamodb_table.ledger.arn
      "dynamodb:Query"        = [aws_dynamodb_table.ledger.arn, "${aws_dynamodb_table.ledger.arn}/index/*"]
      "s3:ListBucket"         = aws_s3_bucket.raw.arn
      "s3:GetObject"          = "${aws_s3_bucket.raw.arn}/pages/*"
      "logs:CreateLogStream"  = "${aws_cloudwatch_log_group.outside.arn}:*"
      "logs:PutLogEvents"     = "${aws_cloudwatch_log_group.outside.arn}:*"
    }
  }
  name = "this-and-nothing-else"
  role = aws_iam_role.outside[each.key].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [for may, on in each.value : { Effect = "Allow", Action = may, Resource = on }]
  })
}

# If we did not make it, AWS would. That one keeps every line for ever and stays after a destroy.
resource "aws_cloudwatch_log_group" "outside" {
  name              = "/aws/lambda/${local.outside}"
  retention_in_days = 14
}

resource "aws_lambda_function" "outside" {
  function_name    = local.outside
  role             = aws_iam_role.outside["outside"].arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "feedlag.outside.handler"
  filename         = "${path.module}/build/outside.zip" # from pack-outside.sh
  source_code_hash = filebase64sha256("${path.module}/build/outside.zip")
  memory_size      = 256
  timeout          = 300
  environment { variables = { FEEDLAG_TABLE = aws_dynamodb_table.ledger.name, FEEDLAG_BUCKET = aws_s3_bucket.raw.bucket } }
}

resource "aws_scheduler_schedule" "outside" {
  name                = local.outside
  schedule_expression = "rate(${local.every} minutes)"
  depends_on          = [aws_iam_role_policy.outside]
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_lambda_function.outside.arn
    role_arn = aws_iam_role.outside["clock"].arn
  }
}

resource "aws_sns_topic" "trouble" { name = "${var.name}-trouble" }

# AWS first asks this address whether it wants the mails. Until somebody says yes, none arrive.
resource "aws_sns_topic_subscription" "trouble" {
  topic_arn = aws_sns_topic.trouble.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "outside" {
  for_each            = local.alarms
  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = each.value.mail
  namespace           = local.outside
  metric_name         = each.key
  statistic           = "Maximum"
  period              = local.every * 60
  evaluation_periods  = 2 # the first look comes before any machine is up, so one bad one is normal
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.above
  treat_missing_data  = "ignore" # when nobody looks, only the next alarm rings
  alarm_actions       = [aws_sns_topic.trouble.arn]
}

resource "aws_cloudwatch_metric_alarm" "nobody_looked" {
  alarm_name          = "${var.name}-NobodyLooked"
  alarm_description   = "The function that looks from outside is silent, so its other alarms cannot ring. Look first at its log: /aws/lambda/${local.outside}"
  namespace           = local.outside
  metric_name         = "MinutesFeedNotRead"
  statistic           = "SampleCount"
  period              = local.every * 60
  evaluation_periods  = 3
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.trouble.arn]
}
