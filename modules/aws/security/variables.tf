variable "name_prefix" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "app_port" {
  type = number
}



variable "https_ingress_cidrs" {
  description = "Known CIDRs allowed to reach App1 Nginx on TCP 443. Values must be resolvable at plan time."
  type        = list(string)
  default     = []
}

# 부하 발생기 EIP 는 plan 시점에 값을 알 수 없어 for_each 키로 쓸 수 없다.
# 규칙 개수만 미리 정해지도록 별도 입력으로 받는다.
variable "load_generator_cidr" {
  description = "Load-generator EIP /32, or null when the test window is closed."
  type        = string
  default     = null
  nullable    = true
}

variable "tags" {
  type    = map(string)
  default = {}
}
