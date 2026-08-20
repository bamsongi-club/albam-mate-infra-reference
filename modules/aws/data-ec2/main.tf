data "aws_subnet" "selected" {
  id = var.subnet_id
}

resource "aws_ebs_volume" "data" {
  availability_zone = data.aws_subnet.selected.availability_zone
  encrypted         = true
  size              = var.data_volume_size
  type              = "gp3"

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-${var.role}-data"
    Role = var.role
  })
}

resource "aws_instance" "this" {
  ami                         = var.ami_id
  instance_type               = var.instance_type
  subnet_id                   = var.subnet_id
  vpc_security_group_ids      = [var.security_group_id]
  iam_instance_profile        = var.instance_profile_name
  associate_public_ip_address = true
  monitoring                  = true

  user_data = templatefile(var.user_data_template_path, {
    node_name   = var.role
    role        = var.role
    mount_path  = var.mount_path
    device_path = "/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${replace(aws_ebs_volume.data.id, "-", "")}"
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
    tags = merge(var.tags, {
      Name = "${var.name_prefix}-${var.role}-root"
      Role = var.role
    })
  }

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-${var.role}"
    Role = var.role
  })

  lifecycle {
    ignore_changes = [volume_tags]
  }

}

resource "aws_volume_attachment" "data" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.data.id
  instance_id = aws_instance.this.id
}
