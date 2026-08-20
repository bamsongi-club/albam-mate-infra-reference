output "state_bucket_name" {
  description = "S3 bucket used by the P1 remote backend."
  value       = aws_s3_bucket.terraform_state.id
}

output "operations_receipt_bucket_name" {
  description = "Append-only S3 bucket for operations state-transition receipts."
  value       = aws_s3_bucket.operations_receipts.id
}

output "operations_lock_table_name" {
  description = "Durable DynamoDB table for P1 operations transition leases."
  value       = aws_dynamodb_table.operations_lock.name
}

output "ecr_repository_urls" {
  description = "ECR repository URLs keyed by repository name."
  value       = { for name, repository in aws_ecr_repository.application : name => repository.repository_url }
}
