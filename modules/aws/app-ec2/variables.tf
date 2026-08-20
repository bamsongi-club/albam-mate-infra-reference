variable "name_prefix" {
  type = string
}

variable "ami_id" {
  type = string
}

variable "instance_type" {
  type    = string
  default = "t4g.micro"
}

variable "subnet_ids" {
  type = list(string)

  validation {
    condition     = length(var.subnet_ids) == 2
    error_message = "Two application subnet IDs are required."
  }
}

variable "security_group_id" {
  type = string
}

variable "nginx_security_group_id" {
  description = "Public Nginx security group attached only to app-a."
  type        = string
}

variable "instance_profile_name" {
  type = string
}

variable "root_volume_size" {
  type    = number
  default = 8
}

variable "app_port" {
  type = number
}

variable "jvm_max_heap" {
  type    = string
  default = "256m"
}

variable "user_data_template_path" {
  type = string
}

variable "tags" {
  type    = map(string)
  default = {}
}
