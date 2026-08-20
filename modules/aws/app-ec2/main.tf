locals {
  instances = {
    app-a = var.subnet_ids[0]
    app-b = var.subnet_ids[1]
  }
}

resource "aws_instance" "this" {
  for_each = local.instances

  ami           = var.ami_id
  instance_type = var.instance_type
  subnet_id     = each.value
  vpc_security_group_ids = concat(
    [var.security_group_id],
    each.key == "app-a" ? [var.nginx_security_group_id] : [],
  )
  iam_instance_profile        = var.instance_profile_name
  associate_public_ip_address = true
  monitoring                  = true

  user_data = templatefile(var.user_data_template_path, {
    node_name    = each.key
    node_role    = each.key == "app-a" ? "app-nginx" : "app"
    app_port     = var.app_port
    jvm_max_heap = var.jvm_max_heap
  })

  user_data_replace_on_change = true

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "enabled"
  }

  credit_specification {
    cpu_credits = "standard"
  }

  root_block_device {
    encrypted   = true
    volume_size = var.root_volume_size
    volume_type = "gp3"
  }

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-${each.key}"
    Role = each.key == "app-a" ? "app-nginx" : "app"
    Slot = each.key
  })

  volume_tags = merge(var.tags, {
    Name = "${var.name_prefix}-${each.key}-root"
    Role = each.key == "app-a" ? "app-nginx" : "app"
    Slot = each.key
  })
}
