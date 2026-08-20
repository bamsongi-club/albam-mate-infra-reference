variable "name_prefix" {
  type = string
}

variable "tags" {
  type    = map(string)
  default = {}
}

variable "ssm_parameter_prefix" {
  description = "SecureString path readable by application and data nodes."
  type        = string
}
