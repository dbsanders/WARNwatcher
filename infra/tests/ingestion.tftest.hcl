# Offline plans only. No backend, credentials or real schedule invocations.
mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
}
mock_provider "aws" {
  alias = "us_east_1"
}
mock_provider "random" {}

override_resource {
  target          = random_id.suffix
  override_during = plan
  values          = { hex = "abc123" }
}
override_resource {
  target          = aws_lambda_function.ingest
  override_during = plan
  values          = { arn = "arn:aws:lambda:us-west-2:123456789012:function:mock-ingest" }
}
override_resource {
  target          = aws_s3_bucket.web
  override_during = plan
  values          = { arn = "arn:aws:s3:::mock-web" }
}

variables {
  enable_custom_domains = false
}

run "preserve_california_by_default" {
  command = plan
  plan_options {
    target = [
      aws_scheduler_schedule.ingest, aws_scheduler_schedule.state_ingest, aws_scheduler_schedule.coverage,
      aws_cloudwatch_metric_alarm.coverage, aws_lambda_function.matcher, aws_lambda_function.watchlist_api,
    ]
  }
  assert {
    condition = (
      aws_scheduler_schedule.ingest.schedule_expression == "cron(15 9 ? * TUE,THU *)" &&
      aws_scheduler_schedule.ingest.schedule_expression_timezone == "America/Los_Angeles" &&
      jsondecode(aws_scheduler_schedule.ingest.target[0].input) == { state = "CA", force = false, legacy = true }
    )
    error_message = "Keep California on its original schedule and legacy delivery path."
  }
  assert {
    condition = (
      toset(keys(aws_scheduler_schedule.state_ingest)) == toset(["AL", "IA", "NC", "TX"]) &&
      alltrue([for code, job in aws_scheduler_schedule.state_ingest :
        job.state == "DISABLED" && job.target[0].arn == aws_lambda_function.ingest.arn &&
        jsondecode(job.target[0].input) == { state = code, scheduled_at = "<aws.scheduler.scheduled-time>" } &&
        strcontains(job.target[0].input, "<aws.scheduler.scheduled-time>")
      ])
    )
    error_message = "Each additional schedule must start disabled and target the shared collector with its own state and scheduled time."
  }
  assert {
    condition = (
      aws_lambda_function.ingest.environment[0].variables.COLLECTION_STATES == "" &&
      aws_lambda_function.ingest.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.matcher.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.matcher.environment[0].variables.MONITORING_ENABLED == "1" &&
      aws_lambda_function.watchlist_api.environment[0].variables.MONITORING_ENABLED == "1"
    )
    error_message = "Use California-only alerts throughout the service, with no shadow collection by default."
  }
  assert {
    condition = (
      aws_scheduler_schedule.coverage.schedule_expression == "rate(1 hour)" &&
      aws_scheduler_schedule.coverage.schedule_expression_timezone == "America/Los_Angeles" &&
      aws_scheduler_schedule.coverage.target[0].arn == aws_lambda_function.ingest.arn &&
      jsondecode(aws_scheduler_schedule.coverage.target[0].input) == { task = "coverage" } &&
      aws_lambda_function.ingest.environment[0].variables.COVERAGE_BUCKET == aws_s3_bucket.web.bucket &&
      jsondecode(aws_iam_role_policy.coverage.policy).Statement == [{
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.web.arn}/coverage.json"
      }]
    )
    error_message = "Hourly coverage may write only the public snapshot object."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.coverage.treat_missing_data == "breaching" &&
      aws_cloudwatch_metric_alarm.coverage.evaluation_periods == 2 &&
      aws_cloudwatch_log_metric_filter.coverage.metric_transformation[0].value == "$.unhealthy"
    )
    error_message = "Alert on unhealthy sources and missing coverage snapshots."
  }
}

run "shadow_north_carolina" {
  command = plan
  plan_options {
    target = [
      aws_scheduler_schedule.ingest, aws_scheduler_schedule.state_ingest, aws_scheduler_schedule.coverage,
      aws_cloudwatch_metric_alarm.coverage, aws_lambda_function.matcher, aws_lambda_function.watchlist_api,
    ]
  }
  variables {
    collection_states   = ["NC"]
    schedule_expression = "cron(10 11 ? * MON *)"
  }
  assert {
    condition = (
      aws_scheduler_schedule.ingest.schedule_expression == var.schedule_expression &&
      aws_scheduler_schedule.state_ingest["NC"].schedule_expression == "cron(0 7 ? * * *)" &&
      aws_scheduler_schedule.state_ingest["NC"].schedule_expression_timezone == "America/Los_Angeles" &&
      [for code, job in aws_scheduler_schedule.state_ingest : code if job.state == "ENABLED"] == ["NC"] &&
      aws_lambda_function.ingest.environment[0].variables.COLLECTION_STATES == "NC" &&
      aws_lambda_function.ingest.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.matcher.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_STATES == "CA"
    )
    error_message = "Enable only NC at 10 AM Eastern. Preserve the CA schedule override."
  }
}

run "refresh_collection_when_alerts_paused" {
  command = plan
  plan_options {
    target = [
      aws_scheduler_schedule.coverage, aws_cloudwatch_metric_alarm.coverage, aws_lambda_function.ingest,
      aws_lambda_function.matcher, aws_lambda_function.watchlist_api,
    ]
  }
  variables {
    alert_states = []
  }
  assert {
    condition = (
      aws_scheduler_schedule.coverage.schedule_expression == "rate(1 hour)" &&
      aws_scheduler_schedule.coverage.schedule_expression_timezone == "America/Los_Angeles" &&
      jsondecode(aws_scheduler_schedule.coverage.target[0].input) == { task = "coverage" } &&
      aws_lambda_function.ingest.environment[0].variables.COLLECTION_STATES == "" &&
      aws_lambda_function.ingest.environment[0].variables.ALERT_STATES == "" &&
      aws_lambda_function.matcher.environment[0].variables.ALERT_STATES == "" &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_STATES == "" &&
      aws_lambda_function.ingest.environment[0].variables.COVERAGE_BUCKET == aws_s3_bucket.web.bucket
    )
    error_message = "Pause alerts independently of the California and hourly coverage schedules."
  }
}

run "reject_unapproved_alerts" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    alert_states      = ["CA", "NC"]
    collection_states = ["NC"]
  }
  expect_failures = [var.alert_states]
}

run "reject_fixture" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.state_ingest]
  }
  variables {
    collection_states = ["AL"]
  }
  expect_failures = [var.collection_states]
}

run "reject_unknown_state" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.state_ingest]
  }
  variables {
    collection_states = ["XX"]
  }
  expect_failures = [var.collection_states]
}

run "reject_duplicate_ca" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.state_ingest]
  }
  variables {
    collection_states = ["CA"]
  }
  expect_failures = [var.collection_states]
}

run "private_imports_have_no_schedules" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.state_ingest]
  }
  variables {
    validation_states = ["NC", "GA"]
  }
  assert {
    condition = (
      !contains(keys(aws_scheduler_schedule.state_ingest), "GA") &&
      aws_scheduler_schedule.state_ingest["NC"].state == "DISABLED" &&
      aws_lambda_function.ingest.environment[0].variables.VALIDATION_STATES == "GA,NC" &&
      aws_lambda_function.ingest.environment[0].variables.PUBLISHED_COLLECTION_STATES == "" &&
      !contains(keys(aws_lambda_function.ingest.environment[0].variables), "MONITORED_STATES")
    )
    error_message = "On-demand checks must not activate schedules, public coverage or repair monitoring."
  }
}

run "collection_only_shares_lambda_without_delivery" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.state_ingest, aws_lambda_function.matcher, aws_lambda_function.watchlist_api]
  }
  variables {
    published_collection_states = ["NC", "GA", "UT"]
  }
  assert {
    condition = (
      [for code, job in aws_scheduler_schedule.state_ingest : code if job.state == "ENABLED"] == ["GA", "NC", "UT"] &&
      aws_scheduler_schedule.state_ingest["UT"].schedule_expression == "cron(39 9 ? * * *)" &&
      aws_scheduler_schedule.state_ingest["AL"].schedule_expression == "cron(10 7 ? * * *)" &&
      alltrue([for job in values(aws_scheduler_schedule.state_ingest) : job.schedule_expression_timezone == "America/Los_Angeles"]) &&
      alltrue([for code, job in aws_scheduler_schedule.state_ingest :
        job.target[0].arn == aws_lambda_function.ingest.arn &&
        jsondecode(job.target[0].input) == { state = code, scheduled_at = "<aws.scheduler.scheduled-time>" }
      ]) &&
      aws_lambda_function.ingest.environment[0].variables.PUBLISHED_COLLECTION_STATES == "GA,NC,UT" &&
      aws_lambda_function.ingest.environment[0].variables.VALIDATION_STATES == "" &&
      aws_lambda_function.ingest.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.matcher.environment[0].variables.ALERT_STATES == "CA" &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_STATES == "CA"
    )
    error_message = "Public collection must use the shared Lambda and leave all delivery gates unchanged."
  }
}

run "reject_non_reviewed_collection" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    published_collection_states = ["CA", "IA", "AZ", "XX"]
  }
  expect_failures = [var.published_collection_states]
}

run "reject_ambiguous_modes" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    validation_states           = ["GA"]
    published_collection_states = ["GA"]
  }
  expect_failures = [var.published_collection_states]
}

run "published_new_filings_only" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.state_ingest, aws_lambda_function.matcher, aws_lambda_function.watchlist_api]
  }
  variables {
    published_collection_states = ["DE", "GA", "ID", "IN", "KS", "ME", "NE", "NY", "OR", "SC", "SD", "UT", "VT"]
    alert_states                = ["CA", "DE", "GA", "ID", "IN", "KS", "ME", "NE", "NY", "OR", "SC", "SD", "UT", "VT"]
    new_filings_from            = "2026-12-22"
    validation_states           = ["AL", "CT", "KY", "MT", "NC", "ND", "RI", "VA", "WI"]
  }
  assert {
    condition = (
      length([for code, job in aws_scheduler_schedule.state_ingest : code if job.state == "ENABLED"]) == 13 &&
      aws_scheduler_schedule.state_ingest["AL"].state == "DISABLED" &&
      aws_lambda_function.ingest.environment[0].variables.ALERT_STATES == "CA,DE,GA,ID,IN,KS,ME,NE,NY,OR,SC,SD,UT,VT" &&
      aws_lambda_function.matcher.environment[0].variables.ALERT_STATES == aws_lambda_function.ingest.environment[0].variables.ALERT_STATES &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_STATES == aws_lambda_function.ingest.environment[0].variables.ALERT_STATES &&
      aws_lambda_function.ingest.environment[0].variables.NEW_FILINGS_FROM == "2026-12-22" &&
      aws_lambda_function.matcher.environment[0].variables.NEW_FILINGS_FROM == "2026-12-22"
    )
    error_message = "Require consistent eligibility and protect private imports."
  }
}

run "no_alerts_on_unpublished_feed" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    validation_states = ["NY"]
    alert_states      = ["NY"]
    new_filings_from  = "2026-12-22"
  }
  expect_failures = [var.alert_states]
}

run "no_alerts_without_cutoff" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    published_collection_states = ["NY"]
    alert_states                = ["NY"]
  }
  expect_failures = [var.alert_states]
}

run "no_unreviewed_delivery" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    published_collection_states = ["CT"]
    alert_states                = ["CT"]
    new_filings_from            = "2026-12-22"
  }
  expect_failures = [var.alert_states]
}
