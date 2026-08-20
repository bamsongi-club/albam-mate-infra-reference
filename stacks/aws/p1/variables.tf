variable "aws_region" {
  description = "AWS region for the P1 validation environment."
  type        = string
  default     = "ap-northeast-2"
}

variable "aws_account_id" {
  description = "Expected 12-digit AWS account ID. The provider refuses a different account."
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

variable "environment" {
  description = "Environment name used in resource names and tags."
  type        = string
  default     = "perf"
}

variable "ops04_enabled" {
  description = "Enable OPS-04 dashboard and alarm only after the cost deployment gate is complete."
  type        = bool
  default     = false
}

variable "stack_id" {
  description = "Stable identifier used by names, tags, and the remote-state key."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{2,27}$", var.stack_id))
    error_message = "stack_id must be 3-28 lowercase letters, numbers, or hyphens."
  }
}


variable "owner" {
  description = "Human owner responsible for cost and teardown."
  type        = string

  validation {
    condition     = length(trimspace(var.owner)) > 0
    error_message = "owner must not be empty."
  }
}

variable "domain" {
  description = "Performance-test domain, for example notification."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,39}$", var.domain))
    error_message = "domain must be 2-40 lowercase letters, numbers, or hyphens."
  }
}

variable "expires_at" {
  description = "RFC3339 UTC deadline. The runner additionally enforces a maximum 24-hour lifetime."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", var.expires_at))
    error_message = "expires_at must use RFC3339 UTC form YYYY-MM-DDTHH:MM:SSZ."
  }
}

variable "availability_zones" {
  description = "Exactly two pinned AZs used by every recreation of this stack."
  type        = list(string)

  validation {
    condition     = length(var.availability_zones) == 2 && length(distinct(var.availability_zones)) == 2
    error_message = "availability_zones must contain exactly two distinct AZs."
  }
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "app_subnet_cidrs" {
  description = "Two public subnet CIDRs for the fixed Spring nodes."
  type        = list(string)
  default     = ["10.20.10.0/24", "10.20.11.0/24"]
}

variable "data_subnet_cidrs" {
  description = "Two public subnet CIDRs for PostgreSQL and Redis."
  type        = list(string)
  default     = ["10.20.20.0/24", "10.20.21.0/24"]
}

variable "ami_id" {
  description = "Pinned ARM64 Amazon Linux 2023 AMI ID. Prepare resolves it once and records it."
  type        = string

  validation {
    condition     = can(regex("^ami-[0-9a-f]{8,17}$", var.ami_id))
    error_message = "ami_id must be an EC2 AMI ID."
  }
}

variable "app_instance_type" {
  description = "Initial Spring EC2 type. Change manually only after measuring a bottleneck."
  type        = string
  default     = "t4g.micro"
}

variable "postgres_instance_type" {
  description = "Initial PostgreSQL EC2 type. Change manually only after measuring a bottleneck."
  type        = string
  default     = "t4g.micro"
}

variable "redis_instance_type" {
  description = "Initial Redis EC2 type. Change manually only after measuring a bottleneck."
  type        = string
  default     = "t4g.micro"
}

variable "root_volume_size" {
  description = "Encrypted gp3 root volume size in GiB for every node."
  type        = number
  default     = 8

  validation {
    condition     = var.root_volume_size >= 8
    error_message = "root_volume_size must be at least 8 GiB."
  }
}

variable "postgres_data_volume_size" {
  description = "Initial PostgreSQL data volume size in GiB; confirm before apply."
  type        = number
  default     = 20
}

variable "redis_data_volume_size" {
  description = "Initial Redis data volume size in GiB; confirm before apply."
  type        = number
  default     = 10
}

variable "app_port" {
  description = "Spring host port reachable only inside the application security group."
  type        = number
  default     = 8080

  validation {
    condition     = var.app_port >= 1 && var.app_port <= 65535
    error_message = "app_port must be between 1 and 65535."
  }
}

variable "load_test_access_enabled" {
  description = "Whether the managed load-generator EIP may reach App1 TCP 443."
  type        = bool
  default     = false
}

variable "load_generator_enabled" {
  description = "Creates the load generator. Turn it off for a demo that only needs the application running."
  type        = bool
  default     = true
}

variable "public_access_cidrs" {
  description = <<-EOT
    CIDRs allowed to reach App1 on TCP 443 from the internet. Use this for a demo
    or presentation. Empty by default so a plain performance run stays closed.
    Prefer your own address as "<your-ip>/32" over "0.0.0.0/0".
  EOT
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.public_access_cidrs : can(cidrnetmask(c))])
    error_message = "public_access_cidrs must contain valid IPv4 CIDR blocks such as 203.0.113.4/32."
  }
}



variable "internal_zone_name" {
  description = "Private Route 53 zone used by application nodes."
  type        = string
  default     = "albam.internal"
}

variable "ssm_parameter_prefix" {
  description = "Stable SecureString path. Parameter leaf names must equal Compose variable names."
  type        = string

  validation {
    condition     = can(regex("^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$", var.ssm_parameter_prefix))
    error_message = "ssm_parameter_prefix must be an absolute SSM path."
  }
}

variable "operations_receipt_bucket_name" {
  description = "Durable Object Lock bucket created by bootstrap for append-only operations receipts."
  type        = string

  validation {
    condition     = length(var.operations_receipt_bucket_name) >= 3 && length(var.operations_receipt_bucket_name) <= 63
    error_message = "operations_receipt_bucket_name must be between 3 and 63 characters."
  }
}

variable "operations_lock_table_name" {
  description = "Durable DynamoDB transition lock table created by bootstrap."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]{3,255}$", var.operations_lock_table_name))
    error_message = "operations_lock_table_name must be a valid DynamoDB table name between 3 and 255 characters."
  }
}

variable "operations_alert_email" {
  description = "Optional SNS email endpoint. Keep the actual value only in ignored terraform.tfvars."
  type        = string
  default     = null
  nullable    = true

  validation {
    condition     = var.operations_alert_email == null || can(regex("^[^@[:space:]]+@[^@[:space:]]+$", var.operations_alert_email))
    error_message = "operations_alert_email must be null or an email address."
  }
}

variable "operations_log_group_names" {
  description = "CloudWatch application log groups that restart recovery must observe before ACTIVE."
  type        = set(string)
  default     = []
}

variable "release_sha" {
  description = "Pinned application merge SHA used by release-scoped dashboards and alarms. run.sh exports it."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.release_sha))
    error_message = "release_sha must be one full lowercase commit SHA."
  }
}


variable "load_generator_instance_type" {
  description = "Non-burstable Graviton load-generator type."
  type        = string
  default     = "c7g.large"
}

variable "load_generator_vpc_cidr" {
  type    = string
  default = "10.30.0.0/16"
}

variable "load_generator_subnet_cidr" {
  type    = string
  default = "10.30.10.0/24"
}

variable "jvm_max_heap" {
  description = "Initial JVM maximum heap recorded for later bootstrap wiring."
  type        = string
  default     = "256m"
}

variable "tags" {
  description = "Additional tags applied to all resources."
  type        = map(string)
  default     = {}
}
