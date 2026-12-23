# Keep public collection and health information current even when delivery is paused.
resource "aws_scheduler_schedule" "coverage" {
  name                         = "${var.project_name}-coverage"
  group_name                   = aws_scheduler_schedule_group.this.name
  schedule_expression          = "rate(1 hour)"
  schedule_expression_timezone = local.scheduler_zone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.ingest.arn
    role_arn = aws_iam_role.scheduler_invoke.arn
    input    = jsonencode({ task = "coverage" })

    retry_policy {
      maximum_event_age_in_seconds = 1800
      maximum_retry_attempts       = 2
    }
  }

  depends_on = [aws_iam_role_policy.scheduler_invoke_policy, aws_iam_role_policy.ingest_policy, aws_iam_role_policy.coverage]
}

resource "aws_iam_role_policy" "coverage" {
  name = "${var.project_name}-coverage"
  role = aws_iam_role.ingest_lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "s3:PutObject"
      Resource = "${aws_s3_bucket.web.arn}/coverage.json"
    }]
  })
}

# Emit a numeric count on each successful snapshot, including zero. A missing
# snapshot can mean the schedule, Lambda or website write failed entirely.
resource "aws_cloudwatch_log_metric_filter" "coverage" {
  name           = "${var.project_name}-coverage"
  log_group_name = aws_cloudwatch_log_group.ingest.name
  pattern        = "{ $.event = \"coverage_snapshot\" && $.unhealthy = * }"

  metric_transformation {
    name      = "UnhealthySources"
    namespace = "${var.project_name}/Coverage"
    value     = "$.unhealthy"
  }
}

resource "aws_cloudwatch_metric_alarm" "coverage" {
  alarm_name          = "${var.project_name}-coverage"
  alarm_description   = "Coverage has unhealthy sources or is missing for two consecutive hourly periods."
  namespace           = aws_cloudwatch_log_metric_filter.coverage.metric_transformation[0].namespace
  metric_name         = aws_cloudwatch_log_metric_filter.coverage.metric_transformation[0].name
  statistic           = "Maximum"
  period              = 3600
  evaluation_periods  = 2
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.security_alerts.arn]
  tags                = local.tags
}

# Preserve the former conditional instances when upgrading an existing stack.
moved {
  from = aws_scheduler_schedule.coverage[0]
  to   = aws_scheduler_schedule.coverage
}

moved {
  from = aws_iam_role_policy.coverage[0]
  to   = aws_iam_role_policy.coverage
}

moved {
  from = aws_cloudwatch_log_metric_filter.coverage[0]
  to   = aws_cloudwatch_log_metric_filter.coverage
}

moved {
  from = aws_cloudwatch_metric_alarm.coverage[0]
  to   = aws_cloudwatch_metric_alarm.coverage
}
