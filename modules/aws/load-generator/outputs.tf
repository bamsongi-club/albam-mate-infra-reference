output "instance_id" {
  value = aws_instance.this.id
}

output "public_ip" {
  value = aws_eip.this.public_ip
}

output "security_group_id" {
  value = aws_security_group.this.id
}

output "vpc_id" {
  value = aws_vpc.this.id
}

output "detailed_monitoring_enabled" {
  value = aws_instance.this.monitoring
}
