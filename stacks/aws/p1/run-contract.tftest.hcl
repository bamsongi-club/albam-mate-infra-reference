mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }

  mock_data "aws_region" {
    defaults = {
      region = "ap-northeast-2"
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
    }
  }
}

variables {
  aws_account_id                 = "123456789012"
  availability_zones             = ["ap-northeast-2a", "ap-northeast-2c"]
  ami_id                         = "ami-0123456789abcdef0"
  stack_id                       = "reference-notification"
  owner                          = "reference-demo"
  domain                         = "notification"
  expires_at                     = "2026-08-08T20:00:00Z"
  internal_zone_name             = "reference-notification.albam.internal"
  ssm_parameter_prefix           = "/albam-mate/perf/reference-notification"
  operations_receipt_bucket_name = "albam-mate-test-operations-receipts"
  operations_lock_table_name     = "albam-mate-test-operations-lock"
  release_sha                    = "d317b5e60956e2f9a5fdc3e996bdcae9c551f32f"
}

run "test_window_closed" {
  command = plan

  variables {
    load_generator_enabled   = true
    load_test_access_enabled = false
    public_access_cidrs      = []
  }

  assert {
    condition     = length(local.https_ingress_cidrs) == 0 && local.load_test_rule_count == 0
    error_message = "App1 must have no public HTTPS ingress while the test window is closed."
  }

  assert {
    condition     = length(module.app.instance_ids) == 2 && length(local.all_instances) == 5
    error_message = "The performance run must contain four target instances and one load generator."
  }

  assert {
    condition = alltrue([
      for key in ["Owner", "Domain", "StackId", "ExpiresAt", "ManagedBy"] :
      contains(keys(local.common_tags), key)
    ])
    error_message = "Required lifecycle and ownership tags must be present."
  }

  assert {
    condition = (
      module.app.detailed_monitoring_enabled &&
      module.postgres.detailed_monitoring_enabled &&
      module.redis.detailed_monitoring_enabled &&
      alltrue(module.load_generator[*].detailed_monitoring_enabled)
    )
    error_message = "Detailed monitoring must be enabled on all five instances."
  }

  assert {
    condition = (
      local.operations_state_parameter_name == "/albam-mate/ops/reference-notification/state" &&
      length(local.planned_stop_suppressed_alarm_names) == 26 &&
      length(local.alert_cycle_alarm_names) == 26
    )
    error_message = "The operations contract must use the separate state path and include baseline plus bounded OPS-03 alarms."
  }

  assert {
    condition = alltrue(concat(
      [for role in keys(local.target_instances) : length(aws_cloudwatch_metric_alarm.status_check[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.status_check[role].ok_actions) == 1],
      [for role in keys(local.target_instances) : length(aws_cloudwatch_metric_alarm.cpu_credit[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.cpu_credit[role].ok_actions) == 1],
      [for role in keys(local.target_instances) : length(aws_cloudwatch_metric_alarm.memory[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.memory[role].ok_actions) == 1],
      [for role in keys(local.target_instances) : length(aws_cloudwatch_metric_alarm.root_disk[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.root_disk[role].ok_actions) == 1],
    ))
    error_message = "Every PLANNED_STOP alarm must publish alarm and recovery actions through the operations topic."
  }

  assert {
    condition = alltrue([
      for role in keys(local.all_instances) : (
        toset(keys(aws_cloudwatch_metric_alarm.root_disk[role].dimensions)) == toset(["InstanceId", "fstype", "path"]) &&
        aws_cloudwatch_metric_alarm.root_disk[role].dimensions.fstype == "xfs" &&
        aws_cloudwatch_metric_alarm.root_disk[role].dimensions.path == "/"
      )
    ])
    error_message = "Root disk alarms must match the three dimensions emitted by the live CWAgent disk series."
  }

  assert {
    condition = (
      output.operations_contract.schemaVersion == 1 &&
      output.operations_contract.stackId == "reference-notification" &&
      output.operations_contract.lockTableName == var.operations_lock_table_name &&
      length(output.operations_contract.instances) == 4
    )
    error_message = "The CLI operations contract must identify one versioned four-node stack."
  }


  assert {
    condition = (
      output.operations_contract.lockTableName == "albam-mate-test-operations-lock"
    )
    error_message = "The P1 operations contract must consume the durable bootstrap lock table."
  }

  assert {
    condition = (
      local.operations_contract_parameter_name == "/albam-mate/ops/reference-notification/contract" &&
      output.operations_contract_parameter_name == local.operations_contract_parameter_name &&
      aws_ssm_parameter.operations_contract.name == local.operations_contract_parameter_name &&
      aws_ssm_parameter.operations_contract.tier == "Advanced"
    )
    error_message = "The least-privilege CLI must read the current operations contract from its dedicated Advanced SSM parameter."
  }

  assert {
    condition = (
      aws_cloudwatch_log_group.ops02_nginx_timing.name == "/albam-mate/perf/reference-notification/ops02/nginx-timing" &&
      output.operations_contract.ops02NginxLogGroup == aws_cloudwatch_log_group.ops02_nginx_timing.name &&
      output.ops02_nginx_timing_log_group == aws_cloudwatch_log_group.ops02_nginx_timing.name
    )
    error_message = "OPS-02 must provision and expose one deterministic sanitized Nginx timing log group."
  }

  assert {
    condition = (
      aws_cloudwatch_log_group.ops03_events.name == "/albam-mate/perf/reference-notification/ops03/events" &&
      aws_cloudwatch_log_group.ops03_events.retention_in_days == 14 &&
      output.operations_contract.ops03EventsLogGroup == aws_cloudwatch_log_group.ops03_events.name &&
      output.ops03_events_log_group == aws_cloudwatch_log_group.ops03_events.name &&
      length(output.operations_contract.ops03AlarmNames) == 10
    )
    error_message = "OPS-03 must expose one 14-day sanitized event group and ten bounded role alarms."
  }

  assert {
    condition = alltrue(concat(
      [for role in keys(local.ops03_roles) : length(aws_cloudwatch_metric_alarm.ops03_http_failure[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.ops03_http_failure[role].ok_actions) == 1],
      [for role in keys(local.ops03_roles) : length(aws_cloudwatch_metric_alarm.ops03_redis_down[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.ops03_redis_down[role].ok_actions) == 1],
      [for role in keys(local.ops03_roles) : length(aws_cloudwatch_metric_alarm.ops03_scheduler_failure[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.ops03_scheduler_failure[role].ok_actions) == 1],
      [for role in keys(local.ops03_roles) : length(aws_cloudwatch_metric_alarm.ops03_timeout[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.ops03_timeout[role].ok_actions) == 1],
      [for role in keys(local.ops03_roles) : length(aws_cloudwatch_metric_alarm.ops03_log_rejection[role].alarm_actions) == 1 && length(aws_cloudwatch_metric_alarm.ops03_log_rejection[role].ok_actions) == 1],
    ))
    error_message = "Every OPS-03 alarm must publish warning and recovery through the operations SNS topic."
  }

  assert {
    condition = (
      output.ops04_dashboard_name == null &&
      output.ops04_cost_warning_alarm_name == null &&
      output.ops04_openai_price_snapshot_id == "openai-gpt-5.6-luna-standard-2026-07-30-v1" &&
      output.operations_contract.ops04CostWarningAlarmName == null
    )
    error_message = "OPS-04 resources must stay disabled while the cost deployment gate is closed."
  }

  assert {
    condition = (
      !contains(output.operations_contract.alertCycleAlarmNames, "albam-mate-reference-notification-ops04-cost-warning") &&
      !contains(output.operations_contract.suppressedAlarmNames, "albam-mate-reference-notification-ops04-cost-warning") &&
      strcontains(local.ops04_cost_warning_alarm_promql, "increase") &&
      strcontains(local.ops04_cost_warning_alarm_promql, "> 0")
    )
    error_message = "The disabled OPS-04 alarm must not leak into either operations alarm cycle."
  }

  assert {
    condition = (
      !local.ops04_deployment_gate_ready &&
      local.ops04_known_metric_series > local.ops04_maximum_metric_series &&
      local.ops04_known_monthly_cost_lower_bound > local.ops04_monthly_budget_usd &&
      length(local.ops04_unbounded_metric_names) > 0 &&
      length(local.ops04_unmeasured_log_groups) > 0 &&
      strcontains(local.ops04_promql.requests, "assistant.usage.events") &&
      strcontains(local.ops04_promql.input_tokens, "assistant.usage.tokens") &&
      strcontains(local.ops04_promql.input_tokens, "histogram_sum") &&
      strcontains(local.ops04_promql.output_tokens, "assistant.usage.tokens") &&
      strcontains(local.ops04_promql.cost_warning, "assistant.cost.warning.events") &&
      strcontains(local.ops04_dashboard_markdown, "NO_OBSERVATION") &&
      !strcontains(local.ops04_dashboard_markdown, "Estimated OpenAI standard cost")
    )
    error_message = "The OPS-04 gate must reject incomplete cardinality, logs, and price eligibility without publishing a numeric estimate."
  }

  assert {
    condition = alltrue([
      for metric_name in [
        "http.server.requests",
        "tomcat.threads.busy",
        "tomcat.threads.config.max",
        "hikaricp.connections.pending",
        "hikaricp.connections.max",
        "jvm.memory.used",
        "jvm.memory.max",
        "albam_host_memory_used_bytes",
        "albam_container_memory_used_bytes",
        "albam_postgresql_waiting_locks",
        "albam_redis_ping_latency_milliseconds",
      ] : strcontains(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body, metric_name)
    ])
    error_message = "The OPS-02 dashboard must pin the real OTLP and StatsD metric names."
  }

  assert {
    condition = (
      strcontains(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body, "upstreamRole, release") &&
      strcontains(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body, "GROUP BY \\\"role\\\", \\\"release\\\"") &&
      strcontains(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body, "\\\"stackId\\\"") &&
      !strcontains(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body, "@resource.stackId") &&
      !strcontains(lower(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body), "threshold")
    )
    error_message = "OPS-02 queries must compare one release and must not predeclare capacity thresholds."
  }

  assert {
    condition = alltrue([
      for widget_index in [6, 7, 8, 9, 10, 11] : (
        jsondecode(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body).widgets[widget_index].type == "metric" &&
        length(jsondecode(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body).widgets[widget_index].properties.metrics) == 1 &&
        can(jsondecode(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body).widgets[widget_index].properties.metrics[0][0].expression)
      )
    ])
    error_message = "Each Metrics Insights SQL dashboard widget must contain exactly one metric-expression object."
  }

  assert {
    condition = [
      for widget_index in [6, 7, 8, 9, 10, 11] :
      jsondecode(aws_cloudwatch_dashboard.ops02_latency_saturation.dashboard_body).widgets[widget_index].properties.metrics[0][0].id
      ] == [
      "host_used",
      "container_used",
      "host_total",
      "container_limit",
      "postgres_wait",
      "redis_latency",
    ]
    error_message = "The OPS-02 dashboard must preserve all six bounded Metrics Insights SQL queries."
  }
}

run "test_window_open" {
  command = plan

  variables {
    load_generator_enabled   = true
    load_test_access_enabled = true
    public_access_cidrs      = []
  }

  assert {
    condition     = local.load_test_rule_count == 1 && length(local.https_ingress_cidrs) == 0
    error_message = "Opening the test window must create exactly one load-generator rule and no public ingress."
  }

  assert {
    condition     = local.external_access_enabled
    error_message = "An open test window must make App1 Nginx bind externally."
  }
}

run "ops04_enable_is_blocked_until_cost_gate_is_ready" {
  command = plan

  variables {
    ops04_enabled = true
  }

  expect_failures = [terraform_data.ops04_deployment_gate[0]]
}

run "demo_without_load_generator" {
  command = plan

  variables {
    load_generator_enabled   = false
    load_test_access_enabled = false
    public_access_cidrs      = ["203.0.113.4/32"]
  }

  assert {
    condition = (
      length(local.https_ingress_cidrs) == 1 &&
      contains(local.https_ingress_cidrs, "203.0.113.4/32") &&
      local.load_test_rule_count == 0
    )
    error_message = "Demo mode must open App1 to exactly the requested public CIDRs."
  }

  assert {
    condition     = local.external_access_enabled
    error_message = "Demo mode must make App1 Nginx bind externally."
  }

  assert {
    condition     = length(local.load_generator_instance_ids) == 0 && length(local.all_instances) == 4
    error_message = "Demo mode must not create the load generator."
  }
}

run "demo_closed_by_default" {
  command = plan

  variables {
    load_generator_enabled   = false
    load_test_access_enabled = false
    public_access_cidrs      = []
  }

  assert {
    condition     = length(local.https_ingress_cidrs) == 0 && !local.external_access_enabled
    error_message = "With no load test and no public CIDRs, App1 must stay closed and bind to loopback."
  }
}
