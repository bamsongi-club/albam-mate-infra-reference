mock_provider "aws" {}

variables {
  aws_account_id                 = "123456789012"
  state_bucket_name              = "albam-mate-test-terraform-state"
  operations_receipt_bucket_name = "albam-mate-test-operations-receipts"
  operations_lock_table_name     = "albam-mate-test-operations-lock"
}

run "operations_receipts_are_append_only" {
  command = plan

  assert {
    condition     = aws_s3_bucket.operations_receipts.object_lock_enabled
    error_message = "The operations receipt bucket must enable Object Lock at creation."
  }

  assert {
    condition     = aws_s3_bucket_versioning.operations_receipts.versioning_configuration[0].status == "Enabled"
    error_message = "The operations receipt bucket must have versioning enabled."
  }

  assert {
    condition = (
      aws_s3_bucket_object_lock_configuration.operations_receipts.rule[0].default_retention[0].mode == "COMPLIANCE" &&
      aws_s3_bucket_object_lock_configuration.operations_receipts.rule[0].default_retention[0].days == 90
    )
    error_message = "Operations receipts must use 90-day COMPLIANCE retention."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.operations_receipts.block_public_acls &&
      aws_s3_bucket_public_access_block.operations_receipts.block_public_policy &&
      aws_s3_bucket_public_access_block.operations_receipts.ignore_public_acls &&
      aws_s3_bucket_public_access_block.operations_receipts.restrict_public_buckets
    )
    error_message = "The operations receipt bucket must block every form of public access."
  }

  assert {
    condition = (
      aws_dynamodb_table.operations_lock.name == "albam-mate-test-operations-lock" &&
      aws_dynamodb_table.operations_lock.hash_key == "LockName" &&
      aws_dynamodb_table.operations_lock.billing_mode == "PAY_PER_REQUEST" &&
      aws_dynamodb_table.operations_lock.ttl[0].enabled
    )
    error_message = "Operations transitions must use one durable on-demand DynamoDB lock table with TTL."
  }
}
