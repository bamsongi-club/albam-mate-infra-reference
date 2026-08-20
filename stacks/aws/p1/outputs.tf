output "selected_availability_zones" {
  value = local.selected_azs
}

output "nginx_public_ip" {
  description = "Elastic IP attached to App1 Nginx. Point the external DNS record at this address."
  value       = aws_eip.nginx.public_ip
}

output "app_instance_ids" {
  value = module.app.instance_ids
}

output "app_private_ips" {
  value = module.app.private_ips
}

output "app_public_ips" {
  description = "Public IPv4 addresses exist for NAT-free egress; only App1 has public ingress rules."
  value       = merge(module.app.public_ips, { app-a = aws_eip.nginx.public_ip })
}

output "postgres_instance_id" {
  value = module.postgres.instance_id
}

output "postgres_private_dns" {
  value = aws_route53_record.postgres.fqdn
}

output "postgres_data_volume_id" {
  value = module.postgres.data_volume_id
}

output "redis_instance_id" {
  value = module.redis.instance_id
}

output "redis_private_dns" {
  value = aws_route53_record.redis.fqdn
}

output "redis_data_volume_id" {
  value = module.redis.data_volume_id
}

output "stack_id" {
  value = var.stack_id
}

output "internal_zone_name" {
  value = var.internal_zone_name
}

output "ssm_parameter_prefix" {
  value = var.ssm_parameter_prefix
}

output "load_test_access_enabled" {
  description = "Whether the load-generator EIP may currently reach App1 on TCP 443."
  value       = var.load_test_access_enabled
}

output "load_generator_instance_id" {
  value = one(module.load_generator[*].instance_id)
}

output "load_generator_public_ip" {
  value = one(module.load_generator[*].public_ip)
}

output "external_access_enabled" {
  description = "True when App1 Nginx must bind 0.0.0.0 because something outside the VPC may reach it."
  value       = local.external_access_enabled
}

output "public_access_cidrs" {
  description = "Internet CIDRs currently allowed to reach App1 on TCP 443."
  value       = var.public_access_cidrs
}

output "target_https_url" {
  value = "https://${aws_eip.nginx.public_ip}"
}

output "ansible_transfer_bucket_name" {
  description = "Temporary S3 bucket used by the Ansible aws_ssm connection plugin."
  value       = aws_s3_bucket.ansible_transfer.id
}

output "ansible_inventory_yaml" {
  description = "Generated Ansible inventory that connects to the four target nodes and managed load generator through SSM."
  value       = yamlencode(local.ansible_inventory)
}

output "operations_receipt_bucket_name" {
  description = "Durable append-only receipt bucket created by bootstrap."
  value       = var.operations_receipt_bucket_name
}

output "operations_operator_policy_arn" {
  description = "Policy to attach to the authenticated human operator role used by the local operations CLI."
  value       = aws_iam_policy.operations_operator.arn
}

output "operations_contract_parameter_name" {
  description = "SSM parameter read by the least-privilege operations CLI without Terraform state access."
  value       = aws_ssm_parameter.operations_contract.name
}

output "operations_contract" {
  description = "Machine-readable contract consumed by scripts/ops_state.py."
  value       = local.operations_contract
}

output "ops02_nginx_timing_log_group" {
  description = "Sanitized App1 Nginx timing log group used by the OPS-02 evidence collector."
  value       = aws_cloudwatch_log_group.ops02_nginx_timing.name
}

output "ops03_events_log_group" {
  description = "Sanitized application event log group used by OPS-03 filters and evidence collection."
  value       = aws_cloudwatch_log_group.ops03_events.name
}

output "ops03_alarm_names" {
  description = "Bounded OPS-03 alarm names used by the controlled recovery evidence collector."
  value       = sort(local.ops03_alarm_names)
}

output "ops04_dashboard_name" {
  description = "Release-scoped OPS-04 dashboard name, or null while the deployment gate is closed."
  value       = try(aws_cloudwatch_dashboard.ops04_ai_usage_cost[0].dashboard_name, null)
}

output "ops04_cost_warning_alarm_name" {
  description = "OPS-04 warning alarm name, or null while the deployment gate is closed."
  value       = local.ops04_cost_warning_alarm_name
}

output "ops04_openai_price_snapshot_id" {
  description = "Pinned OpenAI price snapshot used by the OPS-04 dashboard estimate."
  value       = local.ops04_openai_price_snapshot_id
}

output "ops05_dashboard_name" {
  description = "Release-scoped OPS-05 business workflow verification dashboard."
  value       = aws_cloudwatch_dashboard.ops05_business_workflows.dashboard_name
}

output "review_notice" {
  value = "Terraform creates ephemeral infrastructure and an SSM inventory. Deploy and teardown are separate ./run.sh stages."
}
