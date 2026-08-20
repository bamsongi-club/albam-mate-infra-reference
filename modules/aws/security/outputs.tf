output "nginx_security_group_id" {
  value = aws_security_group.nginx.id
}

output "app_security_group_id" {
  value = aws_security_group.app.id
}

output "postgres_security_group_id" {
  value = aws_security_group.postgres.id
}

output "redis_security_group_id" {
  value = aws_security_group.redis.id
}
