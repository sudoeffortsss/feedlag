# The three places the pipeline writes to. src/feedlag/adapters/aws.py expects exactly these.
# test_fake_cloud.py builds them on a stand-in for AWS and runs that code against them.

# Every feed line as it came, and every record as it was.
resource "aws_s3_bucket" "raw" {
  bucket_prefix = "${var.name}-raw-"
  force_destroy = var.throwaway
}

resource "aws_s3_bucket_public_access_block" "raw" {
  bucket                  = aws_s3_bucket.raw.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# There is no dead-letter queue, on purpose. SQS counts every "ask again later" as another
# delivery. A package that npm is slow with would be moved there although nothing is wrong. The
# ledger sets updates aside instead, with the reason.
resource "aws_sqs_queue" "updates" {
  name                      = "${var.name}-updates"
  message_retention_seconds = 14 * 24 * 3600 # the longest SQS allows
}

# One line per update. What happened to it, and whether it still needs attention.
resource "aws_dynamodb_table" "ledger" {
  name                        = "${var.name}-ledger"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "pk"
  range_key                   = "sk"
  deletion_protection_enabled = !var.throwaway

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "N"
  }

  attribute {
    name = "shelf"
    type = "S"
  }

  attribute {
    name = "seen_at"
    type = "N"
  }

  # Only unfinished lines have a shelf, so this index stays small however long the table gets.
  global_secondary_index {
    name            = "shelf-by-age"
    projection_type = "KEYS_ONLY"

    key_schema {
      attribute_name = "shelf"
      key_type       = "HASH"
    }

    key_schema {
      attribute_name = "seen_at"
      key_type       = "RANGE"
    }
  }

  ttl {
    attribute_name = "forget_at"
    enabled        = true
  }
}
