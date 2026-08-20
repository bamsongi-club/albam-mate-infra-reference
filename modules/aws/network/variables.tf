variable "name_prefix" {
  description = "Prefix used for network resource names."
  type        = string
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
}

variable "availability_zones" {
  description = "Two availability zones used by the P1 stack."
  type        = list(string)

  validation {
    condition     = length(var.availability_zones) == 2
    error_message = "Exactly two availability zones are required."
  }
}

variable "app_subnet_cidrs" {
  description = "CIDR blocks for the two public application subnets."
  type        = list(string)

  validation {
    condition     = length(var.app_subnet_cidrs) == 2
    error_message = "Exactly two application subnet CIDRs are required."
  }
}

variable "data_subnet_cidrs" {
  description = "CIDR blocks for the two public data subnets."
  type        = list(string)

  validation {
    condition     = length(var.data_subnet_cidrs) == 2
    error_message = "Exactly two data subnet CIDRs are required."
  }
}

variable "tags" {
  description = "Additional resource tags."
  type        = map(string)
  default     = {}
}
