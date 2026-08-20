locals {
  target_instances = merge(
    { for name, id in module.app.instance_ids : name => id },
    {
      postgres = module.postgres.instance_id
      redis    = module.redis.instance_id
    },
  )
  all_instances = merge(local.target_instances, {
    for id in local.load_generator_instance_ids : "load-generator" => id
  })
}

resource "aws_cloudwatch_metric_alarm" "status_check" {
  for_each = local.all_instances

  alarm_name          = "${local.name_prefix}-${each.key}-status"
  alarm_description   = "EC2 status check failed on ${var.stack_id}."
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]

  dimensions = {
    InstanceId = each.value
  }

  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "cpu_credit" {
  for_each = local.target_instances

  alarm_name          = "${local.name_prefix}-${each.key}-cpu-credit"
  alarm_description   = "Burstable target CPU credits are close to depletion."
  namespace           = "AWS/EC2"
  metric_name         = "CPUCreditBalance"
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 20
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]

  dimensions = {
    InstanceId = each.value
  }

  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "memory" {
  for_each = local.all_instances

  alarm_name          = "${local.name_prefix}-${each.key}-memory"
  alarm_description   = "Host memory use exceeded 85 percent."
  namespace           = "CWAgent"
  metric_name         = "mem_used_percent"
  statistic           = "Maximum"
  period              = 10
  evaluation_periods  = 6
  threshold           = 85
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]

  dimensions = {
    InstanceId = each.value
    StackId    = var.stack_id
    Role       = each.key
  }

  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "root_disk" {
  for_each = local.all_instances

  alarm_name          = "${local.name_prefix}-${each.key}-root-disk"
  alarm_description   = "Root filesystem use exceeded 85 percent."
  namespace           = "CWAgent"
  metric_name         = "disk_used_percent"
  statistic           = "Maximum"
  period              = 10
  evaluation_periods  = 6
  threshold           = 85
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]

  dimensions = {
    InstanceId = each.value
    fstype     = "xfs"
    path       = "/"
  }

  tags = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "load_generator_cpu" {
  count = var.load_generator_enabled ? 1 : 0

  alarm_name          = "${local.name_prefix}-load-generator-cpu"
  alarm_description   = "The load generator may be the bottleneck."
  namespace           = "AWS/EC2"
  metric_name         = "CPUUtilization"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]

  dimensions = {
    InstanceId = module.load_generator[0].instance_id
  }

  tags = local.common_tags
}

resource "aws_cloudwatch_dashboard" "performance_run" {
  dashboard_name = local.name_prefix

  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "metric"
        x      = 0
        y      = 0
        width  = 24
        height = 6
        properties = {
          title  = "EC2 CPU utilization"
          region = var.aws_region
          period = 60
          stat   = "Average"
          metrics = [
            for role, instance_id in local.all_instances :
            ["AWS/EC2", "CPUUtilization", "InstanceId", instance_id, { label = role }]
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 6
        width  = 12
        height = 6
        properties = {
          title  = "Target CPU credit balance"
          region = var.aws_region
          period = 300
          stat   = "Minimum"
          metrics = [
            for role, instance_id in local.target_instances :
            ["AWS/EC2", "CPUCreditBalance", "InstanceId", instance_id, { label = role }]
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 6
        width  = 12
        height = 6
        properties = {
          title  = "Host memory"
          region = var.aws_region
          period = 10
          stat   = "Average"
          metrics = [
            for role, instance_id in local.all_instances :
            ["CWAgent", "mem_used_percent", "InstanceId", instance_id, "StackId", var.stack_id, "Role", role, { label = role }]
          ]
        }
      },
      {
        type   = "alarm"
        x      = 0
        y      = 12
        width  = 24
        height = 6
        properties = {
          title = "Run alarms"
          alarms = concat(
            [for alarm in aws_cloudwatch_metric_alarm.status_check : alarm.arn],
            [for alarm in aws_cloudwatch_metric_alarm.cpu_credit : alarm.arn],
            [for alarm in aws_cloudwatch_metric_alarm.memory : alarm.arn],
            [for alarm in aws_cloudwatch_metric_alarm.root_disk : alarm.arn],
            aws_cloudwatch_metric_alarm.load_generator_cpu[*].arn,
          )
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 18
        width  = 24
        height = 6
        properties = {
          title  = "EC2 network throughput"
          region = var.aws_region
          period = 60
          stat   = "Sum"
          # flatten() 은 재귀적으로 펼쳐 안쪽 metric 배열까지 없애 버린다.
          # CloudWatch 는 "배열의 배열" 을 요구하므로 concat 으로 이어 붙인다.
          metrics = concat(
            [for role, instance_id in local.all_instances :
            ["AWS/EC2", "NetworkIn", "InstanceId", instance_id, { label = "${role} in" }]],
            [for role, instance_id in local.all_instances :
            ["AWS/EC2", "NetworkOut", "InstanceId", instance_id, { label = "${role} out" }]],
          )
        }
      },
    ]
  })
}

locals {
  ops02_promql = {
    http_p50       = "histogram_quantile(0.50, {\"http.server.requests\", \"stackId\"=\"${var.stack_id}\"})"
    http_p95       = "histogram_quantile(0.95, {\"http.server.requests\", \"stackId\"=\"${var.stack_id}\"})"
    http_p99       = "histogram_quantile(0.99, {\"http.server.requests\", \"stackId\"=\"${var.stack_id}\"})"
    tomcat_busy    = "{\"tomcat.threads.busy\", \"stackId\"=\"${var.stack_id}\"}"
    tomcat_max     = "{\"tomcat.threads.config.max\", \"stackId\"=\"${var.stack_id}\"}"
    hikari_pending = "{\"hikaricp.connections.pending\", \"stackId\"=\"${var.stack_id}\"}"
    hikari_max     = "{\"hikaricp.connections.max\", \"stackId\"=\"${var.stack_id}\"}"
    jvm_used       = "{\"jvm.memory.used\", \"stackId\"=\"${var.stack_id}\"}"
    jvm_max        = "{\"jvm.memory.max\", \"stackId\"=\"${var.stack_id}\"}"
  }

  ops02_metric_sql = {
    host_used       = "SELECT MAX(\"albam_host_memory_used_bytes\") FROM CWAgent WHERE \"stackId\" = '${var.stack_id}' GROUP BY \"role\", \"release\""
    host_total      = "SELECT MAX(\"albam_host_memory_total_bytes\") FROM CWAgent WHERE \"stackId\" = '${var.stack_id}' GROUP BY \"role\", \"release\""
    container_used  = "SELECT MAX(\"albam_container_memory_used_bytes\") FROM CWAgent WHERE \"stackId\" = '${var.stack_id}' GROUP BY \"role\", \"release\", \"service\""
    container_limit = "SELECT MAX(\"albam_container_memory_limit_bytes\") FROM CWAgent WHERE \"stackId\" = '${var.stack_id}' GROUP BY \"role\", \"release\", \"service\""
    postgres_wait   = "SELECT MAX(\"albam_postgresql_waiting_locks\") FROM CWAgent WHERE \"stackId\" = '${var.stack_id}' GROUP BY \"role\", \"release\""
    redis_latency   = "SELECT MAX(\"albam_redis_ping_latency_milliseconds\") FROM CWAgent WHERE \"stackId\" = '${var.stack_id}' GROUP BY \"role\", \"release\""
  }

  ops02_nginx_logs_query = join("\n| ", [
    "SOURCE '${aws_cloudwatch_log_group.ops02_nginx_timing.name}'",
    "filter event = 'nginx_request_timing' and stackId = '${var.stack_id}'",
    "stats pct(requestTimeSeconds, 50) as requestP50, pct(requestTimeSeconds, 95) as requestP95, pct(requestTimeSeconds, 99) as requestP99, pct(upstreamResponseTimeSeconds, 95) as upstreamP95, count(*) as requests by bin(1m), routeGroup, upstreamRole, release",
    "sort bin(1m) asc",
  ])
}

resource "aws_cloudwatch_dashboard" "ops02_latency_saturation" {
  dashboard_name = "${local.name_prefix}-ops02"

  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "text"
        x      = 0
        y      = 0
        width  = 24
        height = 3
        properties = {
          markdown = "# OPS-02 latency and saturation\nUse one UTC window and compare only series with the same `release`. Values are measurement candidates, not an SLA, SLO, or final capacity."
        }
      },
      {
        type   = "log"
        x      = 0
        y      = 3
        width  = 24
        height = 8
        properties = {
          title  = "Nginx request and upstream percentiles by bounded role"
          region = var.aws_region
          view   = "timeSeries"
          query  = local.ops02_nginx_logs_query
        }
      },
      {
        type   = "chart"
        x      = 0
        y      = 11
        width  = 24
        height = 8
        properties = {
          title  = "HTTP server request percentiles by normalized uri, role, and release"
          region = var.aws_region
          view   = "line"
          data = { queries = [
            { id = "http_p50", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.http_p50, label = "__verbose__", step = 60 },
            { id = "http_p95", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.http_p95, label = "__verbose__", step = 60 },
            { id = "http_p99", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.http_p99, label = "__verbose__", step = 60 },
          ] }
        }
      },
      {
        type   = "chart"
        x      = 0
        y      = 19
        width  = 12
        height = 7
        properties = {
          title  = "Tomcat busy and configured max"
          region = var.aws_region
          view   = "line"
          data = { queries = [
            { id = "tomcat_busy", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.tomcat_busy, label = "__verbose__", step = 60 },
            { id = "tomcat_max", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.tomcat_max, label = "__verbose__", step = 60 },
          ] }
        }
      },
      {
        type   = "chart"
        x      = 12
        y      = 19
        width  = 12
        height = 7
        properties = {
          title  = "Hikari pending and max"
          region = var.aws_region
          view   = "line"
          data = { queries = [
            { id = "hikari_pending", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.hikari_pending, label = "__verbose__", step = 60 },
            { id = "hikari_max", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.hikari_max, label = "__verbose__", step = 60 },
          ] }
        }
      },
      {
        type   = "chart"
        x      = 0
        y      = 26
        width  = 12
        height = 7
        properties = {
          title  = "JVM memory used and max"
          region = var.aws_region
          view   = "line"
          data = { queries = [
            { id = "jvm_used", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.jvm_used, label = "__verbose__", step = 60 },
            { id = "jvm_max", type = "cloudwatch-metrics", language = "PromQL", query = local.ops02_promql.jvm_max, label = "__verbose__", step = 60 },
          ] }
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 26
        width  = 12
        height = 7
        properties = {
          title  = "Host memory used"
          region = var.aws_region
          view   = "timeSeries"
          period = 60
          metrics = [
            [{ id = "host_used", expression = local.ops02_metric_sql.host_used, period = 60 }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 33
        width  = 12
        height = 7
        properties = {
          title  = "Container memory used"
          region = var.aws_region
          view   = "timeSeries"
          period = 60
          metrics = [
            [{ id = "container_used", expression = local.ops02_metric_sql.container_used, period = 60 }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 33
        width  = 12
        height = 7
        properties = {
          title  = "Host memory total"
          region = var.aws_region
          view   = "timeSeries"
          period = 60
          metrics = [
            [{ id = "host_total", expression = local.ops02_metric_sql.host_total, period = 60 }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 40
        width  = 12
        height = 7
        properties = {
          title  = "Container memory limit"
          region = var.aws_region
          view   = "timeSeries"
          period = 60
          metrics = [
            [{ id = "container_limit", expression = local.ops02_metric_sql.container_limit, period = 60 }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 40
        width  = 12
        height = 7
        properties = {
          title  = "PostgreSQL waiting locks"
          region = var.aws_region
          view   = "timeSeries"
          period = 60
          metrics = [
            [{ id = "postgres_wait", expression = local.ops02_metric_sql.postgres_wait, period = 60 }],
          ]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 47
        width  = 12
        height = 7
        properties = {
          title  = "Redis local PING latency"
          region = var.aws_region
          view   = "timeSeries"
          period = 60
          metrics = [
            [{ id = "redis_latency", expression = local.ops02_metric_sql.redis_latency, period = 60 }],
          ]
        }
      },
    ]
  })
}
