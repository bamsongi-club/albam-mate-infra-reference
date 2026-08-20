resource "aws_cloudwatch_log_group" "operations_application" {
  for_each = var.operations_log_group_names

  name              = each.value
  retention_in_days = 14

  tags = merge(local.common_tags, {
    Name    = each.value
    Purpose = "OperationsRecoveryEvidence"
  })
}

resource "aws_cloudwatch_log_group" "ops02_nginx_timing" {
  name              = "/albam-mate/${var.environment}/${var.stack_id}/ops02/nginx-timing"
  retention_in_days = 14

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-ops02-nginx-timing"
    Purpose = "Ops02SanitizedNginxTiming"
  })
}

resource "aws_cloudwatch_log_group" "ops03_events" {
  name              = "/albam-mate/${var.environment}/${var.stack_id}/ops03/events"
  retention_in_days = 14

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-ops03-events"
    Purpose = "Ops03SanitizedApplicationEvents"
  })
}

locals {
  operations_observability_log_group_arns = sort(distinct(concat(
    [for group in aws_cloudwatch_log_group.operations_application : group.arn],
    [aws_cloudwatch_log_group.ops02_nginx_timing.arn],
    [aws_cloudwatch_log_group.ops03_events.arn],
  )))
}
