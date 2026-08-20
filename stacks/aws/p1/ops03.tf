locals {
  ops03_namespace = "AlbamMate/OPS03"
  ops03_roles = {
    app1 = module.app.instance_ids["app-a"]
    app2 = module.app.instance_ids["app-b"]
  }

  ops03_scheduler_failure_pattern = join(" || ", [
    for event in [
      "notification_outbox_relay_scheduler_failed",
      "notification_outbox_operation_failed",
      "notification_cleanup_failed",
      "chat_message_retention_failed",
      "chat_message_retention_lease_guard_aborted",
      "chat_message_retention_backlog_remaining",
      "room_state_reconciliation_failed",
      "room_status_correction_execution_slow",
      "room_status_correction_batch_limit_reached",
      "room_status_correction_skipped",
      "room_state_reconciliation_lock_skipped",
    ] : "($.event = \"${event}\")"
  ])

  ops03_scheduler_recovery_pattern = join(" || ", [
    for event in [
      "notification_outbox_relay_batch_completed",
      "notification_cleanup_completed",
      "chat_message_retention_completed",
      "room_state_reconciliation_completed",
    ] : "($.event = \"${event}\")"
  ])
}

resource "aws_cloudwatch_log_metric_filter" "ops03_http_failure" {
  name           = "${local.name_prefix}-ops03-http-failure"
  pattern        = "{ $.event = \"http_request_failed\" && $.failureCode = \"HTTP_SERVER_ERROR\" }"
  log_group_name = aws_cloudwatch_log_group.ops03_events.name

  metric_transformation {
    name      = "HttpServerFailures"
    namespace = local.ops03_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      StackId = "$.stackId"
      Role    = "$.role"
      Release = "$.release"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "ops03_dependency_down" {
  name           = "${local.name_prefix}-ops03-dependency-down"
  pattern        = "{ $.event = \"dependency_health_changed\" && $.dependency = \"redis\" && $.outcome = \"down\" }"
  log_group_name = aws_cloudwatch_log_group.ops03_events.name

  metric_transformation {
    name      = "RedisUnavailable"
    namespace = local.ops03_namespace
    value     = "1"
    dimensions = {
      StackId = "$.stackId"
      Role    = "$.role"
      Release = "$.release"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "ops03_dependency_recovered" {
  name           = "${local.name_prefix}-ops03-dependency-recovered"
  pattern        = "{ $.event = \"dependency_health_changed\" && $.dependency = \"redis\" && $.outcome = \"recovered\" }"
  log_group_name = aws_cloudwatch_log_group.ops03_events.name

  metric_transformation {
    name      = "RedisUnavailable"
    namespace = local.ops03_namespace
    value     = "0"
    dimensions = {
      StackId = "$.stackId"
      Role    = "$.role"
      Release = "$.release"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "ops03_scheduler_failure" {
  name           = "${local.name_prefix}-ops03-scheduler-failure"
  pattern        = "{ ${local.ops03_scheduler_failure_pattern} }"
  log_group_name = aws_cloudwatch_log_group.ops03_events.name

  metric_transformation {
    name      = "SchedulerFailures"
    namespace = local.ops03_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      StackId = "$.stackId"
      Role    = "$.role"
      Release = "$.release"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "ops03_scheduler_recovery" {
  name           = "${local.name_prefix}-ops03-scheduler-recovery"
  pattern        = "{ ${local.ops03_scheduler_recovery_pattern} }"
  log_group_name = aws_cloudwatch_log_group.ops03_events.name

  metric_transformation {
    name      = "SchedulerCompletions"
    namespace = local.ops03_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      StackId = "$.stackId"
      Role    = "$.role"
      Release = "$.release"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "ops03_log_rejected" {
  name           = "${local.name_prefix}-ops03-log-rejected"
  pattern        = "{ $.event = \"ops03_log_rejected\" }"
  log_group_name = aws_cloudwatch_log_group.ops03_events.name

  metric_transformation {
    name      = "LogRejections"
    namespace = local.ops03_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      StackId = "$.stackId"
      Role    = "$.role"
      Release = "$.release"
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "ops03_nginx_timeout" {
  name           = "${local.name_prefix}-ops03-nginx-timeout"
  pattern        = "{ $.event = \"nginx_request_timing\" && $.statusCode = 504 }"
  log_group_name = aws_cloudwatch_log_group.ops02_nginx_timing.name

  metric_transformation {
    name      = "NginxTimeouts"
    namespace = local.ops03_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      StackId      = "$.stackId"
      UpstreamRole = "$.upstreamRole"
      Release      = "$.release"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "ops03_http_failure" {
  for_each = local.ops03_roles

  alarm_name          = "${local.name_prefix}-ops03-${each.key}-http-5xx"
  alarm_description   = "critical: bounded HTTP server failures for ${each.key}; inspect OPS-03 query and runbook."
  namespace           = local.ops03_namespace
  metric_name         = "HttpServerFailures"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]
  dimensions = {
    StackId = var.stack_id
    Role    = each.key
    Release = var.release_sha
  }
  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "ops03_redis_down" {
  for_each = local.ops03_roles

  alarm_name          = "${local.name_prefix}-ops03-${each.key}-redis-down"
  alarm_description   = "critical: Redis dependency transitioned down for ${each.key}; automatic restart is forbidden."
  namespace           = local.ops03_namespace
  metric_name         = "RedisUnavailable"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0.5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]
  dimensions = {
    StackId = var.stack_id
    Role    = each.key
    Release = var.release_sha
  }
  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "ops03_scheduler_failure" {
  for_each = local.ops03_roles

  alarm_name          = "${local.name_prefix}-ops03-${each.key}-scheduler-failure"
  alarm_description   = "warning: one bounded scheduler failure was recorded for ${each.key}."
  namespace           = local.ops03_namespace
  metric_name         = "SchedulerFailures"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]
  dimensions = {
    StackId = var.stack_id
    Role    = each.key
    Release = var.release_sha
  }
  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "ops03_timeout" {
  for_each = local.ops03_roles

  alarm_name          = "${local.name_prefix}-ops03-${each.key}-timeout"
  alarm_description   = "critical: Nginx confirmed one 504 timeout for ${each.key}."
  namespace           = local.ops03_namespace
  metric_name         = "NginxTimeouts"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]
  dimensions = {
    StackId      = var.stack_id
    UpstreamRole = each.key
    Release      = var.release_sha
  }
  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "ops03_log_rejection" {
  for_each = local.ops03_roles

  alarm_name          = "${local.name_prefix}-ops03-${each.key}-log-rejected"
  alarm_description   = "warning: central OPS-03 log sanitizer rejected an event or field for ${each.key}."
  namespace           = local.ops03_namespace
  metric_name         = "LogRejections"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]
  dimensions = {
    StackId = var.stack_id
    Role    = each.key
    Release = var.release_sha
  }
  tags = local.common_tags
}

locals {
  ops03_alarm_names = concat(
    [for alarm in aws_cloudwatch_metric_alarm.ops03_http_failure : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_redis_down : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_scheduler_failure : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_timeout : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_log_rejection : alarm.alarm_name],
  )
  ops03_alarm_arns = concat(
    [for alarm in aws_cloudwatch_metric_alarm.ops03_http_failure : alarm.arn],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_redis_down : alarm.arn],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_scheduler_failure : alarm.arn],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_timeout : alarm.arn],
    [for alarm in aws_cloudwatch_metric_alarm.ops03_log_rejection : alarm.arn],
  )

  ops03_logs_query = join("\n| ", [
    "SOURCE '${aws_cloudwatch_log_group.ops03_events.name}'",
    "filter stackId = '${var.stack_id}' and release = '${var.release_sha}'",
    "fields @timestamp, level, event, role, instanceId, requestId, failureCode, reasonCode, dependency, outcome, durationMs",
    "sort @timestamp desc",
    "limit 100",
  ])
}

resource "aws_cloudwatch_dashboard" "ops03_failure_anomaly" {
  dashboard_name = "${local.name_prefix}-ops03"

  dashboard_body = jsonencode({
    widgets = [
      {
        type       = "text", x = 0, y = 0, width = 24, height = 3,
        properties = { markdown = "# OPS-03 failure and anomaly\nRelease `${var.release_sha}` only. 4xx and business rejection are excluded; missing collection is not synthesized as zero." }
      },
      {
        type       = "log", x = 0, y = 3, width = 24, height = 8,
        properties = { title = "Bounded failure, dependency and scheduler events", region = var.aws_region, view = "table", query = local.ops03_logs_query }
      },
      {
        type = "metric", x = 0, y = 11, width = 12, height = 7,
        properties = {
          title = "HTTP 5xx and Nginx 504", region = var.aws_region, view = "timeSeries", period = 60, stat = "Sum",
          metrics = concat(
            [for role in keys(local.ops03_roles) : [local.ops03_namespace, "HttpServerFailures", "StackId", var.stack_id, "Role", role, "Release", var.release_sha, { label = "${role} 5xx" }]],
            [for role in keys(local.ops03_roles) : [local.ops03_namespace, "NginxTimeouts", "StackId", var.stack_id, "UpstreamRole", role, "Release", var.release_sha, { label = "${role} 504" }]],
          )
        }
      },
      {
        type = "metric", x = 12, y = 11, width = 12, height = 7,
        properties = {
          title   = "Redis down and recovered transitions", region = var.aws_region, view = "timeSeries", period = 60, stat = "Maximum",
          metrics = [for role in keys(local.ops03_roles) : [local.ops03_namespace, "RedisUnavailable", "StackId", var.stack_id, "Role", role, "Release", var.release_sha, { label = role }]]
        }
      },
      {
        type = "metric", x = 0, y = 18, width = 12, height = 7,
        properties = {
          title = "Scheduler failures and completions", region = var.aws_region, view = "timeSeries", period = 60, stat = "Sum",
          metrics = concat(
            [for role in keys(local.ops03_roles) : [local.ops03_namespace, "SchedulerFailures", "StackId", var.stack_id, "Role", role, "Release", var.release_sha, { label = "${role} failures" }]],
            [for role in keys(local.ops03_roles) : [local.ops03_namespace, "SchedulerCompletions", "StackId", var.stack_id, "Role", role, "Release", var.release_sha, { label = "${role} completions" }]],
          )
        }
      },
      {
        type       = "alarm", x = 12, y = 18, width = 12, height = 7,
        properties = { title = "OPS-03 warning and critical alarms", alarms = local.ops03_alarm_arns }
      },
    ]
  })
}
