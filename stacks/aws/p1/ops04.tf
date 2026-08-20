locals {
  ops04_cost_snapshot            = jsondecode(file("${path.module}/../../../scripts/ops04-cost-assumptions.json"))
  ops04_openai_price_snapshot_id = "openai-gpt-5.6-luna-standard-2026-07-30-v1"
  ops04_metric_inventory         = local.ops04_cost_snapshot.p2NewObservability.metricInventory
  ops04_known_metric_series = sum([
    for metric in local.ops04_metric_inventory : metric.seriesPerRelease == null ? 0 : metric.seriesPerRelease
  ])
  ops04_weighted_metric_series = sum([
    for metric in local.ops04_metric_inventory : metric.seriesPerRelease == null ? 0 : metric.seriesPerRelease * metric.dataPointsPerSeriesPerExport
  ])
  ops04_unbounded_metric_names = [
    for metric in local.ops04_metric_inventory : metric.meter if metric.seriesPerRelease == null
  ]
  ops04_unmeasured_log_groups = [
    for log_group in local.ops04_cost_snapshot.p2NewObservability.centralLogInventory : log_group.name
    if log_group.ingestionGbPerGroupMonth == null
  ]
  ops04_observed_log_ingestion_gb = sum([
    for log_group in local.ops04_cost_snapshot.p2NewObservability.centralLogInventory :
    log_group.ingestionGbPerGroupMonth == null ? 0 : log_group.groupCount * tonumber(log_group.ingestionGbPerGroupMonth)
  ])
  ops04_paid_dashboard_count = max(
    local.ops04_cost_snapshot.p2NewObservability.totalDashboardCount - local.ops04_cost_snapshot.p2NewObservability.freeDashboardCount,
    0,
  )
  ops04_metric_ingestion_cost_lower_bound = (
    local.ops04_cost_snapshot.p2NewObservability.daysPerMonth * 86400 /
    local.ops04_cost_snapshot.p2NewObservability.exportIntervalSeconds *
    local.ops04_weighted_metric_series *
    local.ops04_cost_snapshot.p2NewObservability.bytesPerDataPoint /
    local.ops04_cost_snapshot.pricing.decimalBytesPerGb *
    tonumber(local.ops04_cost_snapshot.pricing.otelIngestionUsdPerGb)
  )
  ops04_known_monthly_cost_lower_bound = (
    local.ops04_metric_ingestion_cost_lower_bound +
    local.ops04_observed_log_ingestion_gb * tonumber(local.ops04_cost_snapshot.pricing.logIngestionUsdPerGb) +
    local.ops04_paid_dashboard_count * tonumber(local.ops04_cost_snapshot.pricing.dashboardUsdPerMonth) +
    local.ops04_cost_snapshot.p2NewObservability.standardAlarmMetricCount * tonumber(local.ops04_cost_snapshot.pricing.standardAlarmUsdPerMetricMonth) +
    (local.ops04_cost_snapshot.p2NewObservability.metricApiSamples == null ? 0 : local.ops04_cost_snapshot.p2NewObservability.metricApiSamples / 1000000 * tonumber(local.ops04_cost_snapshot.pricing.metricApiUsdPerMillionSamples))
  )
  ops04_maximum_metric_series = local.ops04_cost_snapshot.deploymentGate.maximumP2ApplicationMetricSeries
  ops04_monthly_budget_usd    = tonumber(local.ops04_cost_snapshot.p2NewObservability.monthlyBudgetUsd)
  ops04_deployment_gate_ready = (
    local.ops04_cost_snapshot.deploymentGate.priceEligibilitySignal == "AVAILABLE" &&
    length(local.ops04_unbounded_metric_names) == 0 &&
    local.ops04_known_metric_series <= local.ops04_maximum_metric_series &&
    length(local.ops04_unmeasured_log_groups) == 0 &&
    local.ops04_cost_snapshot.p2NewObservability.metricApiSamples != null &&
    local.ops04_known_monthly_cost_lower_bound <= local.ops04_monthly_budget_usd
  )

  ops04_promql = {
    requests      = "sum by (provider, model, feature, status) ({\"assistant.usage.events\", \"stackId\"=\"${var.stack_id}\", \"release\"=\"${var.release_sha}\"})"
    input_tokens  = "sum by (provider, model, feature, status) (histogram_sum({\"assistant.usage.tokens\", \"stackId\"=\"${var.stack_id}\", \"release\"=\"${var.release_sha}\", \"token_type\"=\"input\"}))"
    output_tokens = "sum by (provider, model, feature, status) (histogram_sum({\"assistant.usage.tokens\", \"stackId\"=\"${var.stack_id}\", \"release\"=\"${var.release_sha}\", \"token_type\"=\"output\"}))"
    total_tokens  = "sum by (provider, model, feature, status) (histogram_sum({\"assistant.usage.tokens\", \"stackId\"=\"${var.stack_id}\", \"release\"=\"${var.release_sha}\", \"token_type\"=\"total\"}))"
    cost_warning  = "sum by (quota_month, warning_threshold_usd) ({\"assistant.cost.warning.events\", \"stackId\"=\"${var.stack_id}\", \"release\"=\"${var.release_sha}\"})"
  }

  ops04_cost_warning_alarm_promql = "sum by (quota_month, warning_threshold_usd) (increase({\"assistant.cost.warning.events\", \"stackId\"=\"${var.stack_id}\", \"release\"=\"${var.release_sha}\"}[5m])) > 0"
  ops04_cost_warning_alarm_name   = try(aws_cloudwatch_metric_alarm.ops04_cost_warning[0].alarm_name, null)
  ops04_dashboard_markdown        = "# OPS-04 AI usage and cost\nRelease `${var.release_sha}` only. Estimated AI cost is `NO_OBSERVATION`: cached-input and long-context price eligibility is not emitted by the application contract. The dashboard and alarm remain disabled until the bounded price signal, complete P2 metric series inventory, central-log ingestion, and alarm query samples satisfy the deployment gate."
}

resource "terraform_data" "ops04_deployment_gate" {
  count = var.ops04_enabled ? 1 : 0

  lifecycle {
    precondition {
      condition     = local.ops04_deployment_gate_ready
      error_message = "OPS-04 deployment blocked: known P2 application metric series ${local.ops04_known_metric_series}/${local.ops04_maximum_metric_series}; known monthly cost lower bound USD ${local.ops04_known_monthly_cost_lower_bound}/${local.ops04_monthly_budget_usd}; unbounded metrics=${join(",", local.ops04_unbounded_metric_names)}; unmeasured logs=${join(",", local.ops04_unmeasured_log_groups)}; price eligibility=${local.ops04_cost_snapshot.deploymentGate.priceEligibilitySignal}. Recalculate and reapprove before enabling."
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "ops04_cost_warning" {
  count = var.ops04_enabled ? 1 : 0

  alarm_name          = "${local.name_prefix}-ops04-cost-warning"
  alarm_description   = "warning: the bounded monthly AI cost warning fired; this is an estimated-cost policy signal, not an invoice."
  evaluation_interval = 60
  alarm_actions       = [aws_sns_topic.operations_alerts.arn]
  ok_actions          = [aws_sns_topic.operations_alerts.arn]

  evaluation_criteria {
    promql_criteria {
      query           = local.ops04_cost_warning_alarm_promql
      pending_period  = 0
      recovery_period = 60
    }
  }

  tags = local.common_tags

  depends_on = [terraform_data.ops04_deployment_gate]
}

resource "aws_cloudwatch_dashboard" "ops04_ai_usage_cost" {
  count = var.ops04_enabled ? 1 : 0

  dashboard_name = "${local.name_prefix}-ops04"

  dashboard_body = jsonencode({
    widgets = [
      {
        type = "text", x = 0, y = 0, width = 24, height = 4,
        properties = {
          markdown = local.ops04_dashboard_markdown
        }
      },
      {
        type = "chart", x = 0, y = 4, width = 12, height = 7,
        properties = {
          title = "Requests by provider, model, feature and status", region = var.aws_region, view = "line",
          data = { queries = [
            { id = "requests", type = "cloudwatch-metrics", language = "PromQL", query = local.ops04_promql.requests, label = "__verbose__", step = 60 }
          ] }
        }
      },
      {
        type = "chart", x = 12, y = 4, width = 12, height = 7,
        properties = {
          title = "Input, output and total tokens", region = var.aws_region, view = "line",
          data = { queries = [
            { id = "input_tokens", type = "cloudwatch-metrics", language = "PromQL", query = local.ops04_promql.input_tokens, label = "input __verbose__", step = 60 },
            { id = "output_tokens", type = "cloudwatch-metrics", language = "PromQL", query = local.ops04_promql.output_tokens, label = "output __verbose__", step = 60 },
            { id = "total_tokens", type = "cloudwatch-metrics", language = "PromQL", query = local.ops04_promql.total_tokens, label = "total __verbose__", step = 60 },
          ] }
        }
      },
      {
        type = "text", x = 0, y = 11, width = 12, height = 7,
        properties = {
          markdown = "## Estimated AI cost\n`NO_OBSERVATION`\n\nNumeric cost is intentionally unavailable until each request carries bounded cached-input and long-context price eligibility."
        }
      },
      {
        type = "chart", x = 12, y = 11, width = 12, height = 7,
        properties = {
          title = "Monthly cost warning signal", region = var.aws_region, view = "line",
          data = { queries = [
            { id = "cost_warning", type = "cloudwatch-metrics", language = "PromQL", query = local.ops04_promql.cost_warning, label = "__verbose__", step = 60 }
          ] }
        }
      },
      {
        type       = "alarm", x = 0, y = 18, width = 24, height = 6,
        properties = { title = "OPS-04 warning and recovery", alarms = [aws_cloudwatch_metric_alarm.ops04_cost_warning[0].arn] }
      },
    ]
  })

  depends_on = [terraform_data.ops04_deployment_gate]
}
