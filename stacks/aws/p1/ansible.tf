resource "aws_s3_bucket" "ansible_transfer" {
  bucket_prefix = "${substr(local.name_prefix, 0, 25)}-ansible-"
  force_destroy = true

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-ansible-transfer"
    Purpose = "AnsibleSSMTransfer"
  })
}

resource "aws_s3_bucket_public_access_block" "ansible_transfer" {
  bucket = aws_s3_bucket.ansible_transfer.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "ansible_transfer" {
  bucket = aws_s3_bucket.ansible_transfer.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "ansible_transfer" {
  bucket = aws_s3_bucket.ansible_transfer.id

  rule {
    id     = "expire-temporary-ansible-objects"
    status = "Enabled"

    filter {}

    expiration {
      days = 1
    }
  }
}

locals {
  ansible_inventory = {
    all = {
      vars = {
        ansible_connection                  = "amazon.aws.aws_ssm"
        ansible_aws_ssm_region              = var.aws_region
        ansible_aws_ssm_bucket_name         = aws_s3_bucket.ansible_transfer.id
        ansible_aws_ssm_s3_addressing_style = "virtual"
        ansible_become                      = true
        albam_mate_environment              = var.environment

        # docker compose up --wait 뿐 아니라 최대 3600초 k6 Run도 같은 SSM
        # 연결에서 기다린다. Run보다 짧은 timeout은 명령 재시도로 중복 부하를 만든다.
        ansible_aws_ssm_timeout = 4500
      }
      children = {
        app_nodes = {
          hosts = {
            for name, instance_id in module.app.instance_ids : instance_id => {
              albam_mate_node = name
              deployment_role = name == "app-a" ? "app1" : "app2"
            }
          }
        }
        nginx_nodes = {
          hosts = {
            (module.app.instance_ids["app-a"]) = {
              albam_mate_node = "app-a"
              deployment_role = "app1"
            }
          }
        }
        postgres_nodes = {
          hosts = {
            (module.postgres.instance_id) = {
              albam_mate_node = "postgres"
              deployment_role = "postgres"
              data_mount_path = "/srv/postgresql"
            }
          }
        }
        redis_nodes = {
          hosts = {
            (module.redis.instance_id) = {
              albam_mate_node = "redis"
              deployment_role = "redis"
              data_mount_path = "/srv/redis"
            }
          }
        }
        load_generators = {
          hosts = {
            for instance_id in local.load_generator_instance_ids : instance_id => {
              albam_mate_node = "load-generator"
            }
          }
        }
      }
    }
  }
}
