data "aws_partition" "operations" {}
data "aws_region" "operations" {}
data "aws_caller_identity" "operations" {}

locals {
  operations_state_parameter_name    = "/${var.project_name}/ops/${var.stack_id}/state"
  operations_contract_parameter_name = "/${var.project_name}/ops/${var.stack_id}/contract"
  operations_schedule_name           = "${var.project_name}-${var.stack_id}-planned-stop-overdue"
  operations_receipt_prefix          = "receipts/v1/${var.environment}/${var.stack_id}"

  planned_stop_suppressed_alarm_names = distinct(concat(
    [for role in sort(keys(local.target_instances)) : aws_cloudwatch_metric_alarm.status_check[role].alarm_name],
    [for role in sort(keys(local.target_instances)) : aws_cloudwatch_metric_alarm.cpu_credit[role].alarm_name],
    [for role in sort(keys(local.target_instances)) : aws_cloudwatch_metric_alarm.memory[role].alarm_name],
    [for role in sort(keys(local.target_instances)) : aws_cloudwatch_metric_alarm.root_disk[role].alarm_name],
    local.ops03_alarm_names,
  ))

  alert_cycle_alarm_names = distinct(concat(
    local.planned_stop_suppressed_alarm_names,
    local.ops04_cost_warning_alarm_name == null ? [] : [local.ops04_cost_warning_alarm_name],
  ))

  operations_instance_ids = {
    app1     = module.app.instance_ids["app-a"]
    app2     = module.app.instance_ids["app-b"]
    postgres = module.postgres.instance_id
    redis    = module.redis.instance_id
  }

  operations_contract = {
    schemaVersion             = 1
    accountId                 = var.aws_account_id
    region                    = var.aws_region
    environment               = var.environment
    stackId                   = var.stack_id
    stateParameterName        = local.operations_state_parameter_name
    lockTableName             = var.operations_lock_table_name
    receiptBucketName         = var.operations_receipt_bucket_name
    receiptPrefix             = local.operations_receipt_prefix
    alertsTopicArn            = aws_sns_topic.operations_alerts.arn
    overdueScheduleName       = local.operations_schedule_name
    schedulerRoleArn          = aws_iam_role.operations_scheduler.arn
    suppressedAlarmNames      = local.planned_stop_suppressed_alarm_names
    alertCycleAlarmNames      = local.alert_cycle_alarm_names
    instances                 = local.operations_instance_ids
    applicationLogGroups      = sort([for group in aws_cloudwatch_log_group.operations_application : group.name])
    ops02NginxLogGroup        = aws_cloudwatch_log_group.ops02_nginx_timing.name
    ops03EventsLogGroup       = aws_cloudwatch_log_group.ops03_events.name
    ops03AlarmNames           = sort(local.ops03_alarm_names)
    ops04CostWarningAlarmName = local.ops04_cost_warning_alarm_name
    metricChecks = [
      for role, instance_id in local.operations_instance_ids : {
        namespace  = "CWAgent"
        metricName = "mem_used_percent"
        dimensions = {
          InstanceId = instance_id
          StackId    = var.stack_id
          Role       = role == "app1" ? "app-a" : role == "app2" ? "app-b" : role
        }
      }
    ]
  }
}

resource "aws_sns_topic" "operations_alerts" {
  name = "${local.name_prefix}-operations"

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-operations"
    Purpose = "OperationsAlerts"
  })
}

resource "aws_sns_topic_subscription" "operations_email" {
  count = var.operations_alert_email == null ? 0 : 1

  topic_arn = aws_sns_topic.operations_alerts.arn
  protocol  = "email"
  endpoint  = var.operations_alert_email
}

resource "aws_ssm_parameter" "operations_contract" {
  name  = local.operations_contract_parameter_name
  type  = "String"
  tier  = "Advanced"
  value = jsonencode(local.operations_contract)

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-operations-contract"
    Purpose = "OperationsContractReader"
  })
}

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "operations_scheduler" {
  name               = "${local.name_prefix}-operations-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-operations-scheduler"
    Purpose = "PlannedStopOverdueNotification"
  })
}

data "aws_iam_policy_document" "scheduler_publish" {
  statement {
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.operations_alerts.arn]
  }
}

resource "aws_iam_role_policy" "scheduler_publish" {
  name   = "${local.name_prefix}-publish-operations-alert"
  role   = aws_iam_role.operations_scheduler.id
  policy = data.aws_iam_policy_document.scheduler_publish.json
}

data "aws_iam_policy_document" "operations_operator" {
  statement {
    sid    = "ReadAndWriteOperationsState"
    effect = "Allow"
    actions = [
      "ssm:GetParameter",
      "ssm:PutParameter",
      "ssm:DeleteParameter",
    ]
    resources = [
      "arn:${data.aws_partition.operations.partition}:ssm:${data.aws_region.operations.region}:${data.aws_caller_identity.operations.account_id}:parameter${local.operations_state_parameter_name}",
    ]
  }

  statement {
    sid       = "ReadOperationsContract"
    effect    = "Allow"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.operations_contract.arn]
  }

  statement {
    sid    = "ManageOperationsTransitionLock"
    effect = "Allow"
    actions = [
      "dynamodb:DeleteItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
    ]
    resources = [
      "arn:${data.aws_partition.operations.partition}:dynamodb:${data.aws_region.operations.region}:${data.aws_caller_identity.operations.account_id}:table/${var.operations_lock_table_name}",
    ]
  }

  statement {
    sid       = "DescribeCloudWatchAlarms"
    effect    = "Allow"
    actions   = ["cloudwatch:DescribeAlarms", "cloudwatch:DescribeAlarmHistory"]
    resources = ["*"]
  }

  statement {
    sid    = "ControlPlannedStopAlarms"
    effect = "Allow"
    actions = [
      "cloudwatch:DisableAlarmActions",
      "cloudwatch:EnableAlarmActions",
      "cloudwatch:SetAlarmState",
    ]
    resources = [
      "arn:${data.aws_partition.operations.partition}:cloudwatch:${data.aws_region.operations.region}:${data.aws_caller_identity.operations.account_id}:alarm:${local.name_prefix}-*",
    ]
  }

  statement {
    sid    = "ManagePlannedStopSchedule"
    effect = "Allow"
    actions = [
      "scheduler:CreateSchedule",
      "scheduler:DeleteSchedule",
      "scheduler:GetSchedule",
      "scheduler:UpdateSchedule",
    ]
    resources = [
      "arn:${data.aws_partition.operations.partition}:scheduler:${data.aws_region.operations.region}:${data.aws_caller_identity.operations.account_id}:schedule/default/${local.operations_schedule_name}",
    ]
  }

  statement {
    sid       = "PublishOperationsCritical"
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.operations_alerts.arn]
  }

  statement {
    sid       = "ListReceiptPrefix"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = ["arn:${data.aws_partition.operations.partition}:s3:::${var.operations_receipt_bucket_name}"]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["${local.operations_receipt_prefix}/*"]
    }
  }

  statement {
    sid    = "AppendAndVerifyReceipts"
    effect = "Allow"
    actions = [
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = [
      "arn:${data.aws_partition.operations.partition}:s3:::${var.operations_receipt_bucket_name}/${local.operations_receipt_prefix}/*",
    ]
  }

  statement {
    sid    = "ControlStackInstances"
    effect = "Allow"
    actions = [
      "ec2:StartInstances",
      "ec2:StopInstances",
    ]
    resources = [
      for instance_id in values(local.operations_instance_ids) :
      "arn:${data.aws_partition.operations.partition}:ec2:${data.aws_region.operations.region}:${data.aws_caller_identity.operations.account_id}:instance/${instance_id}"
    ]
  }

  statement {
    sid       = "DescribeStackInstances"
    effect    = "Allow"
    actions   = ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"]
    resources = ["*"]
  }

  statement {
    sid    = "RunHealthVerification"
    effect = "Allow"
    actions = [
      "ssm:SendCommand",
    ]
    resources = concat(
      ["arn:${data.aws_partition.operations.partition}:ssm:${data.aws_region.operations.region}::document/AWS-RunShellScript"],
      [
        for instance_id in values(local.operations_instance_ids) :
        "arn:${data.aws_partition.operations.partition}:ec2:${data.aws_region.operations.region}:${data.aws_caller_identity.operations.account_id}:instance/${instance_id}"
      ],
    )
  }

  statement {
    sid       = "ReadHealthVerification"
    effect    = "Allow"
    actions   = ["ssm:GetCommandInvocation"]
    resources = ["*"]
  }

  statement {
    sid    = "ReadObservabilityMetrics"
    effect = "Allow"
    actions = [
      "cloudwatch:GetDashboard",
      "cloudwatch:GetMetricData",
      "cloudwatch:GetMetricStatistics",
      "cloudwatch:ListDashboards",
      "cloudwatch:ListMetrics",
    ]
    resources = ["*"]
  }


  statement {
    sid       = "ReadObservabilityLogs"
    effect    = "Allow"
    actions   = ["logs:FilterLogEvents", "logs:GetQueryResults", "logs:StartQuery", "logs:StopQuery"]
    resources = local.operations_observability_log_group_arns
  }

  statement {
    sid       = "PassSchedulerPublishRole"
    effect    = "Allow"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.operations_scheduler.arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_policy" "operations_operator" {
  name        = "${local.name_prefix}-operations-operator"
  description = "Least-privilege policy for the authenticated local operations state CLI."
  policy      = data.aws_iam_policy_document.operations_operator.json

  tags = merge(local.common_tags, {
    Name    = "${local.name_prefix}-operations-operator"
    Purpose = "OperationsStateWriter"
  })
}
