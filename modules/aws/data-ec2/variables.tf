variable "name_prefix" {
  type = string
}

variable "role" {
  type = string

  validation {
    condition     = contains(["postgres", "redis"], var.role)
    error_message = "role must be postgres or redis."
  }
}

variable "ami_id" {
  type = string
}

variable "instance_type" {
  type    = string
  default = "t4g.micro"
}

variable "subnet_id" {
  type = string
}

variable "security_group_id" {
  type = string
}

variable "instance_profile_name" {
  type = string
}

variable "root_volume_size" {
  type    = number
  default = 8
}

variable "data_volume_size" {
  type = number
}

variable "mount_path" {
  type = string
}

variable "user_data_template_path" {
  type = string
}

variable "tags" {
  type    = map(string)
  default = {}
}
