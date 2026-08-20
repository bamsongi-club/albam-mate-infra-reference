variable "name_prefix" {
  type = string
}

variable "ami_id" {
  type = string
}

variable "instance_type" {
  type    = string
  default = "c7g.large"
}

variable "availability_zone" {
  type = string
}

variable "vpc_cidr" {
  type = string
}

variable "subnet_cidr" {
  type = string
}



variable "user_data_template_path" {
  type = string
}

variable "tags" {
  type    = map(string)
  default = {}
}
