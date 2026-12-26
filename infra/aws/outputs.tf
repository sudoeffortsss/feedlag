output "settings" {
  description = "What the programs need to find these things."
  value = {
    FEEDLAG_QUEUE_URL = aws_sqs_queue.updates.url
    FEEDLAG_TABLE     = aws_dynamodb_table.ledger.name
    FEEDLAG_BUCKET    = aws_s3_bucket.raw.bucket
  }
}

output "main_machine" {
  description = "For a shell: aws ssm start-session --target <this>"
  value       = aws_instance.main.id
}

output "release_role" {
  description = "Goes into the GitHub repository as the variable RELEASE_ROLE."
  value       = one(aws_iam_role.release[*].arn)
}
