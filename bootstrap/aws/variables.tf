variable "aws_region" {
  description = "AWS region for the bootstrap resources."
  type        = string
  default     = "ap-northeast-2"
}

variable "aws_account_id" {
  description = "AWS account allowed to receive bootstrap resources."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "aws_account_id must be a 12-digit AWS account ID."
  }
}

variable "project_name" {
  description = "Project name used in resource names and tags."
  type        = string
  default     = "albam-mate"
}

variable "state_bucket_name" {
  description = "Globally unique S3 bucket name for Terraform state."
  type        = string

  validation {
    condition     = length(var.state_bucket_name) >= 3 && length(var.state_bucket_name) <= 63
    error_message = "state_bucket_name must be between 3 and 63 characters."
  }
}

variable "operations_receipt_bucket_name" {
  description = "Globally unique append-only bucket for operations state-transition receipts."
  type        = string

  validation {
    condition     = length(var.operations_receipt_bucket_name) >= 3 && length(var.operations_receipt_bucket_name) <= 63
    error_message = "operations_receipt_bucket_name must be between 3 and 63 characters."
  }
}

variable "operations_lock_table_name" {
  description = "Durable DynamoDB table that serializes P1 operations transitions and lifecycle commands."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]{3,255}$", var.operations_lock_table_name))
    error_message = "operations_lock_table_name must be a valid DynamoDB table name between 3 and 255 characters."
  }
}


variable "ecr_repository_names" {
  description = "ECR repositories created for immutable application images."
  type        = set(string)
  default     = ["albam-mate/backend", "albam-mate/web"]
}

variable "tags" {
  description = "Additional tags applied to bootstrap resources."
  type        = map(string)
  default     = {}
}
