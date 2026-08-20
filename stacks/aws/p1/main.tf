locals {
  name_prefix  = "${var.project_name}-${var.stack_id}"
  selected_azs = var.availability_zones
  common_tags = merge(var.tags, {
    Project     = var.project_name
    Environment = var.environment
    ManagedBy   = "Terraform"
    Phase       = "P1"
    StackId     = var.stack_id
    Owner       = var.owner
    Domain      = var.domain
    ExpiresAt   = var.expires_at
  })
  # 부하 발생기 EIP 는 apply 전까지 값을 모른다. 개수만 확정해 두고 값은 나중에 채운다.
  load_generator_cidr  = var.load_generator_enabled && var.load_test_access_enabled ? "${module.load_generator[0].public_ip}/32" : null
  load_test_rule_count = (var.load_generator_enabled && var.load_test_access_enabled) ? 1 : 0

  # 발표·데모용 공개 CIDR 은 tfvars 에서 오므로 plan 시점에 값을 안다.
  https_ingress_cidrs = distinct(var.public_access_cidrs)

  # 앱이 외부에서 닿을 수 있어야 Nginx 가 0.0.0.0 에 bind 한다.
  external_access_enabled = length(local.https_ingress_cidrs) + local.load_test_rule_count > 0

  load_generator_instance_ids = module.load_generator[*].instance_id
}

check "load_test_needs_generator" {
  assert {
    condition     = !var.load_test_access_enabled || var.load_generator_enabled
    error_message = "load_test_access_enabled requires load_generator_enabled."
  }
}

check "ssm_parameter_namespace" {
  assert {
    condition     = var.ssm_parameter_prefix == "/${var.project_name}/perf/${var.stack_id}"
    error_message = "ssm_parameter_prefix must be /<project>/perf/<StackId>."
  }
}

module "network" {
  source = "../../../modules/aws/network"

  name_prefix        = local.name_prefix
  vpc_cidr           = var.vpc_cidr
  availability_zones = local.selected_azs
  app_subnet_cidrs   = var.app_subnet_cidrs
  data_subnet_cidrs  = var.data_subnet_cidrs
  tags               = local.common_tags
}

module "load_generator" {
  source = "../../../modules/aws/load-generator"
  count  = var.load_generator_enabled ? 1 : 0

  name_prefix             = local.name_prefix
  ami_id                  = var.ami_id
  instance_type           = var.load_generator_instance_type
  availability_zone       = local.selected_azs[0]
  vpc_cidr                = var.load_generator_vpc_cidr
  subnet_cidr             = var.load_generator_subnet_cidr
  user_data_template_path = "${path.root}/../../../cloud-init/load-generator.yaml.tftpl"
  tags                    = local.common_tags
}

module "security" {
  source = "../../../modules/aws/security"

  name_prefix         = local.name_prefix
  vpc_id              = module.network.vpc_id
  app_port            = var.app_port
  https_ingress_cidrs = local.https_ingress_cidrs
  load_generator_cidr = local.load_generator_cidr
  tags                = local.common_tags
}

module "identity" {
  source = "../../../modules/aws/identity"

  name_prefix          = local.name_prefix
  ssm_parameter_prefix = var.ssm_parameter_prefix
  tags                 = local.common_tags
}

module "app" {
  source = "../../../modules/aws/app-ec2"

  name_prefix             = local.name_prefix
  ami_id                  = var.ami_id
  instance_type           = var.app_instance_type
  subnet_ids              = module.network.app_subnet_ids
  security_group_id       = module.security.app_security_group_id
  nginx_security_group_id = module.security.nginx_security_group_id
  instance_profile_name   = module.identity.instance_profile_names["app"]
  root_volume_size        = var.root_volume_size
  app_port                = var.app_port
  jvm_max_heap            = var.jvm_max_heap
  user_data_template_path = "${path.root}/../../../cloud-init/app.yaml.tftpl"
  tags                    = local.common_tags
}

resource "aws_eip" "nginx" {
  domain   = "vpc"
  instance = module.app.instance_ids["app-a"]

  tags = merge(local.common_tags, {
    Name = "${local.name_prefix}-nginx"
    Role = "public-entry"
  })
}

module "postgres" {
  source = "../../../modules/aws/data-ec2"

  name_prefix             = local.name_prefix
  role                    = "postgres"
  ami_id                  = var.ami_id
  instance_type           = var.postgres_instance_type
  subnet_id               = module.network.data_subnet_ids[0]
  security_group_id       = module.security.postgres_security_group_id
  instance_profile_name   = module.identity.instance_profile_names["postgres"]
  root_volume_size        = var.root_volume_size
  data_volume_size        = var.postgres_data_volume_size
  mount_path              = "/srv/postgresql"
  user_data_template_path = "${path.root}/../../../cloud-init/data.yaml.tftpl"
  tags                    = local.common_tags
}

module "redis" {
  source = "../../../modules/aws/data-ec2"

  name_prefix             = local.name_prefix
  role                    = "redis"
  ami_id                  = var.ami_id
  instance_type           = var.redis_instance_type
  subnet_id               = module.network.data_subnet_ids[1]
  security_group_id       = module.security.redis_security_group_id
  instance_profile_name   = module.identity.instance_profile_names["redis"]
  root_volume_size        = var.root_volume_size
  data_volume_size        = var.redis_data_volume_size
  mount_path              = "/srv/redis"
  user_data_template_path = "${path.root}/../../../cloud-init/data.yaml.tftpl"
  tags                    = local.common_tags
}

resource "aws_route53_zone" "internal" {
  name = var.internal_zone_name

  vpc {
    vpc_id = module.network.vpc_id
  }

  tags = local.common_tags
}

resource "aws_route53_record" "postgres" {
  zone_id = aws_route53_zone.internal.zone_id
  name    = "postgres.${var.internal_zone_name}"
  type    = "A"
  ttl     = 30
  records = [module.postgres.private_ip]
}

resource "aws_route53_record" "redis" {
  zone_id = aws_route53_zone.internal.zone_id
  name    = "redis.${var.internal_zone_name}"
  type    = "A"
  ttl     = 30
  records = [module.redis.private_ip]
}

resource "aws_route53_record" "app" {
  for_each = module.app.private_ips

  zone_id = aws_route53_zone.internal.zone_id
  name    = "${each.key}.${var.internal_zone_name}"
  type    = "A"
  ttl     = 30
  records = [each.value]
}
