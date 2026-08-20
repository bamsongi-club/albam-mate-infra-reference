locals {
  ops05_metric_queries = {
    notification  = "SELECT SUM(\"notification.relay.events\") FROM CWAgent WHERE stackId = '${var.stack_id}' AND \"release\" = '${var.release_sha}' GROUP BY role, outcome"
    chat          = "SELECT SUM(\"chat.message.operations\") FROM CWAgent WHERE stackId = '${var.stack_id}' AND \"release\" = '${var.release_sha}' GROUP BY role, outcome"
    waiting_queue = "SELECT SUM(\"room.waitlist.operations\") FROM CWAgent WHERE stackId = '${var.stack_id}' AND \"release\" = '${var.release_sha}' GROUP BY role, operation, outcome"
    relay_latency = "SELECT AVG(\"notification.relay.delivery.duration\") FROM CWAgent WHERE stackId = '${var.stack_id}' AND \"release\" = '${var.release_sha}' GROUP BY role"
    relay_age     = "SELECT MAX(\"notification.relay.oldest.processable.age\") FROM CWAgent WHERE stackId = '${var.stack_id}' AND \"release\" = '${var.release_sha}' GROUP BY role"
  }
}

resource "aws_cloudwatch_dashboard" "ops05_business_workflows" {
  dashboard_name = "${local.name_prefix}-ops05"

  dashboard_body = jsonencode({
    widgets = [
      {
        type   = "text"
        x      = 0
        y      = 0
        width  = 24
        height = 3
        properties = {
          markdown = "# OPS-05 business workflow verification\nUse one isolated fixture and one fixed `release`. Outcome counters separate business rejection from technical failure; this dashboard is deployment evidence, not an SLO."
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 3
        width  = 12
        height = 7
        properties = {
          title   = "Notification relay outcomes"
          region  = var.aws_region
          view    = "timeSeries"
          stacked = false
          metrics = [[{ expression = local.ops05_metric_queries.notification, id = "notification", label = "__verbose__", period = 60 }]]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 3
        width  = 12
        height = 7
        properties = {
          title   = "Chat operation outcomes"
          region  = var.aws_region
          view    = "timeSeries"
          stacked = false
          metrics = [[{ expression = local.ops05_metric_queries.chat, id = "chat", label = "__verbose__", period = 60 }]]
        }
      },
      {
        type   = "metric"
        x      = 0
        y      = 10
        width  = 12
        height = 7
        properties = {
          title   = "Waiting queue operation outcomes"
          region  = var.aws_region
          view    = "timeSeries"
          stacked = false
          metrics = [[{ expression = local.ops05_metric_queries.waiting_queue, id = "waiting_queue", label = "__verbose__", period = 60 }]]
        }
      },
      {
        type   = "metric"
        x      = 12
        y      = 10
        width  = 12
        height = 7
        properties = {
          title   = "Notification relay delivery latency and oldest processable age"
          region  = var.aws_region
          view    = "timeSeries"
          stacked = false
          metrics = [
            [{ expression = local.ops05_metric_queries.relay_latency, id = "relay_latency", label = "delivery duration __verbose__", period = 60 }],
            [{ expression = local.ops05_metric_queries.relay_age, id = "relay_age", label = "oldest age __verbose__", period = 60 }],
          ]
        }
      },
    ]
  })
}
