# Run only against the isolated copy in scripts/validate_local.sh.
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
  target          = aws_dynamodb_table.source_state
  override_during = plan
  values          = { arn = "arn:aws:dynamodb:us-west-2:123456789012:table/mock-state" }
}
override_resource {
  target          = aws_apigatewayv2_integration.watchlist_lambda
  override_during = plan
  values          = { id = "mockintegration" }
}
override_resource {
  target          = aws_lambda_function.collector_control["monitor"]
  override_during = plan
  values          = { arn = "arn:aws:lambda:us-west-2:123456789012:function:mock-monitor" }
}
override_resource {
  target          = aws_lambda_function.collector_control["admin"]
  override_during = plan
  values          = { arn = "arn:aws:lambda:us-west-2:123456789012:function:mock-admin" }
}
override_resource {
  target          = aws_lambda_function.collector_control["bridge"]
  override_during = plan
  values          = { arn = "arn:aws:lambda:us-west-2:123456789012:function:mock-bridge" }
}
override_resource {
  target          = aws_cloudwatch_log_group.collector_control
  override_during = plan
  values          = { arn = "arn:aws:logs:us-west-2:123456789012:log-group:mock-control" }
}
override_resource {
  target          = aws_sns_topic.collector_incidents
  override_during = plan
  values          = { arn = "arn:aws:sns:us-west-2:123456789012:mock-incidents" }
}

variables {
  enable_custom_domains = false
  expected_account_id   = "123456789012"
}

run "all_incident_integrations_off_by_default" {
  command = plan
  plan_options {
    target = [
      aws_scheduler_schedule.ingest, aws_scheduler_schedule.collector_monitor,
      aws_iam_role.collector_repair, aws_s3_bucket_lifecycle_configuration.collector_diagnostics,
      aws_apigatewayv2_route.collector_admin, aws_cloudwatch_metric_alarm.collector_monitor,
      aws_sns_topic_subscription.collector_incidents, aws_lambda_function.watchlist_api
    ]
  }
  assert {
    condition = (
      length(aws_lambda_function.collector_control) == 0 &&
      length(aws_iam_role.collector_repair) == 0 &&
      length(aws_scheduler_schedule.collector_monitor) == 0 &&
      length(aws_cloudwatch_metric_alarm.collector_monitor) == 0 &&
      length(aws_sns_topic.collector_incidents) == 0 &&
      length(aws_sns_topic_subscription.collector_incidents) == 0 &&
      length(aws_s3_bucket_lifecycle_configuration.collector_diagnostics) == 0 &&
      length(aws_apigatewayv2_route.collector_admin) == 0 &&
      !contains(keys(aws_lambda_function.ingest.environment[0].variables), "MONITORED_STATES") &&
      !contains(keys(aws_lambda_function.watchlist_api.environment[0].variables), "COLLECTOR_CONTROL_FUNCTION") &&
      jsondecode(aws_scheduler_schedule.ingest.target[0].input) == { state = "CA", force = false, legacy = true }
    )
    error_message = "Default settings must preserve both legacy environments and the original California event."
  }
}

run "monitor_only_preserves_california_and_private_staging" {
  command = plan
  plan_options {
    target = [
      aws_scheduler_schedule.ingest, aws_scheduler_schedule.state_ingest, aws_scheduler_schedule.collector_monitor,
      aws_iam_role.collector_repair, aws_s3_bucket_lifecycle_configuration.collector_diagnostics,
      aws_apigatewayv2_route.collector_admin, aws_cloudwatch_metric_alarm.collector_monitor
    ]
  }
  variables {
    enable_collector_incidents = true
    collection_states          = ["NC"]
    alert_states               = []
    collector_incident_thresholds = {
      default = { failures = 4, drop_percent = 25 }
      CA      = { structural = 2, grace_minutes = 90 }
      NC      = { required_fields = ["source_notice_number"], rolling_days = 90 }
    }
  }
  assert {
    condition = (
      aws_lambda_function.ingest.environment[0].variables.MONITORED_STATES == "CA,NC" &&
      aws_lambda_function.ingest.environment[0].variables.ALERT_STATES == "" &&
      jsondecode(aws_lambda_function.ingest.environment[0].variables.COLLECTOR_POLICY).thresholds == var.collector_incident_thresholds &&
      aws_scheduler_schedule.ingest.schedule_expression == "cron(15 9 ? * TUE,THU *)" &&
      aws_scheduler_schedule.state_ingest["NC"].state == "ENABLED" &&
      jsondecode(aws_scheduler_schedule.ingest.target[0].input) == { state = "CA", force = false, legacy = true, scheduled_at = "<aws.scheduler.scheduled-time>" } &&
      strcontains(aws_scheduler_schedule.ingest.target[0].input, "<aws.scheduler.scheduled-time>")
    )
    error_message = "Monitor every enabled collector independently of delivery, using the actual scheduled slot."
  }
  assert {
    condition = (
      toset(keys(aws_lambda_function.collector_control)) == toset(["monitor", "admin"]) &&
      alltrue([for role, worker in aws_lambda_function.collector_control :
        worker.handler == "app.${role}_handler" && endswith(worker.filename, "/dist/collector_control.zip") &&
        worker.environment[0].variables.MONITORED_STATES == "CA,NC" &&
        worker.environment[0].variables.COLLECTOR_POLICY == aws_lambda_function.ingest.environment[0].variables.COLLECTOR_POLICY &&
        worker.environment[0].variables.SOURCE_STATE_TABLE == aws_dynamodb_table.source_state.name &&
        length(worker.environment[0].variables) == 3
      ]) &&
      length(aws_sns_topic.collector_incidents) == 0 && length(aws_iam_role.collector_repair) == 0 &&
      aws_scheduler_schedule.collector_monitor[0].schedule_expression == "rate(5 minutes)" &&
      jsondecode(aws_scheduler_schedule.collector_monitor[0].target[0].input) == { task = "monitor" } &&
      aws_scheduler_schedule.collector_monitor[0].target[0].arn == aws_lambda_function.collector_control["monitor"].arn &&
      jsondecode(aws_iam_role_policy.collector_scheduler[0].policy).Statement == [{
        Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.collector_control["monitor"].arn
      }] &&
      aws_cloudwatch_metric_alarm.collector_monitor[0].treat_missing_data == "breaching" &&
      aws_cloudwatch_metric_alarm.collector_monitor[0].period == 300 &&
      aws_cloudwatch_log_metric_filter.collector_monitor[0].metric_transformation[0].value == "$.errors" &&
      length(aws_cloudwatch_metric_alarm.collector_monitor[0].alarm_actions) == 0
    )
    error_message = "A standalone watchdog needs a missing-run alarm and no external notification or repair access."
  }
  assert {
    condition = (
      one(aws_s3_bucket_lifecycle_configuration.collector_diagnostics[0].rule).filter[0].prefix == "diagnostics/v1/" &&
      one(aws_s3_bucket_lifecycle_configuration.collector_diagnostics[0].rule).expiration[0].days == 30 &&
      one(aws_s3_bucket_lifecycle_configuration.collector_diagnostics[0].rule).noncurrent_version_expiration[0].noncurrent_days == 1 &&
      aws_s3_bucket_public_access_block.raw.block_public_policy &&
      aws_s3_bucket_versioning.raw.versioning_configuration[0].status == "Enabled" &&
      one(aws_s3_bucket_server_side_encryption_configuration.raw.rule).apply_server_side_encryption_by_default[0].sse_algorithm == "AES256"
    )
    error_message = "Expire only the private diagnostic prefix on the encrypted and versioned source bucket."
  }
  assert {
    condition = (
      aws_lambda_function.watchlist_api.environment[0].variables.COLLECTOR_CONTROL_FUNCTION == aws_lambda_function.collector_control["admin"].function_name &&
      jsondecode(aws_iam_role_policy.collector_admin_invoke[0].policy).Statement == [{
        Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.collector_control["admin"].arn
      }] &&
      toset(keys(aws_apigatewayv2_route.collector_admin)) == toset(["/admin/collectors", "/admin/collectors/detail", "/admin/collectors/retry"]) &&
      alltrue([for path, route in aws_apigatewayv2_route.collector_admin :
        route.route_key == "POST ${path}" && route.target == "integrations/mockintegration"
      ]) &&
      !strcontains(aws_iam_role_policy.collector_control["admin"].policy, "COLLECTOR#v1#budget")
    )
    error_message = "Only the authorized API path may invoke the administration function. Keep the global budget separate."
  }
}

run "notifications_and_simulated_repair" {
  command = plan
  plan_options {
    target = [
      aws_scheduler_schedule.collector_monitor, aws_iam_role.collector_repair,
      aws_cloudwatch_metric_alarm.collector_monitor, aws_sns_topic_subscription.collector_incidents
    ]
  }
  variables {
    enable_collector_incidents     = true
    enable_collector_notifications = true
    collector_notification_emails  = ["operator@example.invalid", "chat@example.invalid"]
    enable_automated_repair        = true
    automated_repair_states        = ["CA"]
  }
  assert {
    condition = (
      length(aws_iam_role.collector_repair) == 0 &&
      !contains(keys(aws_lambda_function.collector_control), "bridge") &&
      !contains(keys(aws_lambda_function.collector_control["monitor"].environment[0].variables), "DISPATCH_SECRET_ARN") &&
      !strcontains(aws_iam_role_policy.collector_control["monitor"].policy, "secretsmanager") &&
      jsondecode(aws_lambda_function.collector_control["monitor"].environment[0].variables.COLLECTOR_POLICY) == {
        notifications = true, repair = true, repair_states = ["CA"], dry_run = true, max_daily = 5
        max_attempts  = 2, concurrent = 2, minutes = 20, cooldown_hours = 6, max_bytes = 4096, thresholds = {}
      }
    )
    error_message = "Dry runs must use conservative limits without live identities or secrets."
  }
  assert {
    condition = (
      length(aws_sns_topic_subscription.collector_incidents) == 2 &&
      alltrue([for id, sub in aws_sns_topic_subscription.collector_incidents :
        !strcontains(id, "@") && sub.protocol == "email" && sub.topic_arn == aws_sns_topic.collector_incidents[0].arn
      ]) &&
      one(aws_cloudwatch_metric_alarm.collector_monitor[0].alarm_actions) == aws_sns_topic.collector_incidents[0].arn &&
      jsondecode(aws_sns_topic_policy.collector_incidents[0].policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == "arn:aws:cloudwatch:us-west-2:123456789012:alarm:WARNwatcher-collector-monitor" &&
      aws_lambda_function.collector_control["monitor"].environment[0].variables.COLLECTOR_TOPIC_ARN == aws_sns_topic.collector_incidents[0].arn &&
      jsondecode(aws_iam_role_policy.collector_control["monitor"].policy).Statement[3].Resource == aws_sns_topic.collector_incidents[0].arn &&
      !strcontains(aws_iam_role_policy.collector_control["admin"].policy, "sns:Publish")
    )
    error_message = "Use one dedicated topic and restrict its operational publishers."
  }
}

run "live_repair_for_selected_nc_only" {
  command = plan
  plan_options {
    target = [aws_iam_role_policy.collector_repair, aws_lambda_function.ingest]
  }
  variables {
    enable_collector_incidents         = true
    collection_states                  = ["NC"]
    enable_automated_repair            = true
    automated_repair_states            = ["NC"]
    automated_repair_dry_run           = false
    automated_repair_max_daily         = 3
    automated_repair_limits            = { max_attempts = 1, concurrent = 1, minutes = 10 }
    collector_github_repository_id     = "123456789"
    collector_github_oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    collector_dispatch_secret_arn      = "arn:aws:secretsmanager:us-west-2:123456789012:secret:collector-app-aBc123"
  }
  assert {
    condition = (
      jsondecode(aws_iam_role.collector_repair[0].assume_role_policy).Statement == [{
        Effect    = "Allow", Action = "sts:AssumeRoleWithWebIdentity"
        Principal = { Federated = var.collector_github_oidc_provider_arn }
        Condition = {
          StringEquals = {
            "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
            "token.actions.githubusercontent.com:sub" = "repository_id:123456789:ref:refs/heads/main:workflow_ref:dbsanders/WARNwatcher/.github/workflows/repair-collector.yml@refs/heads/main:event_name:workflow_dispatch"
          }
        }
      }] &&
      jsondecode(aws_iam_role_policy.collector_repair[0].policy).Statement == [{
        Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.collector_control["bridge"].arn
      }]
    )
    error_message = "The exact automated workflow identity gets only a bridge invocation grant."
  }
  assert {
    condition = (
      length(aws_lambda_function.collector_control) == 3 &&
      jsondecode(aws_lambda_function.ingest.environment[0].variables.COLLECTOR_POLICY).max_daily == 3 &&
      jsondecode(aws_lambda_function.ingest.environment[0].variables.COLLECTOR_POLICY).minutes == 10 &&
      !contains(keys(aws_lambda_function.ingest.environment[0].variables), "DISPATCH_SECRET_ARN") &&
      !strcontains(aws_lambda_function.ingest.environment[0].variables.COLLECTOR_POLICY, "secretsmanager") &&
      aws_lambda_function.collector_control["monitor"].environment[0].variables.DISPATCH_SECRET_ARN == var.collector_dispatch_secret_arn &&
      jsondecode(aws_iam_role_policy.collector_control["monitor"].policy).Statement[3] == {
        Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = var.collector_dispatch_secret_arn
      } &&
      alltrue([for role in ["bridge", "admin"] :
        length(aws_lambda_function.collector_control[role].environment[0].variables) == 3 &&
        length(jsondecode(aws_iam_role_policy.collector_control[role].policy).Statement) == 3
      ])
    )
    error_message = "Only the monitor may read the one preexisting secret. No notification permission exists by default."
  }
  assert {
    condition = (
      alltrue([for worker in aws_iam_role_policy.collector_control :
        !strcontains(worker.policy, "s3:") &&
        jsondecode(worker.policy).Statement[0].Action == "dynamodb:GetItem" &&
        jsondecode(worker.policy).Statement[1].Action == "dynamodb:PutItem" &&
        jsondecode(worker.policy).Statement[1].Condition.StringEquals["dynamodb:EnclosingOperation"] == "TransactWriteItems" &&
        alltrue([for rule in slice(jsondecode(worker.policy).Statement, 0, 2) :
          rule.Resource == aws_dynamodb_table.source_state.arn &&
          rule.Condition.Null["dynamodb:LeadingKeys"] == "false" &&
          alltrue([for key in rule.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] : startswith(key, "COLLECTOR#v1#")])
        ])
      ]) &&
      jsondecode(aws_iam_role_policy.collector_control["bridge"].policy).Statement[0].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == [
        "COLLECTOR#v1#budget", "COLLECTOR#v1#health#NC", "COLLECTOR#v1#incident#WW-NC-*"
      ]
    )
    error_message = "Keep access to the collector journal transactional and state-scoped. Never grant raw S3 or subscriber access."
  }
}

run "master_disable_stops_live_integrations" {
  command = plan
  plan_options {
    target = [
      aws_iam_role_policy.collector_repair, aws_scheduler_schedule.collector_monitor,
      aws_sns_topic_subscription.collector_incidents, aws_lambda_function.ingest
    ]
  }
  variables {
    enable_collector_notifications = true
    enable_automated_repair        = true
    automated_repair_states        = ["CA"]
    automated_repair_dry_run       = false
  }
  assert {
    condition = (
      length(aws_iam_role_policy.collector_repair) == 0 && length(aws_scheduler_schedule.collector_monitor) == 0 &&
      length(aws_sns_topic_subscription.collector_incidents) == 0 && length(aws_lambda_function.collector_control) == 0
    )
    error_message = "Turning off the parent switch must remove every live path, even with subordinate settings left on."
  }
}

run "reject_untracked_clock" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.ingest]
  }
  variables {
    enable_collector_incidents = true
    schedule_expression        = "cron(0 10 ? * MON *)"
  }
  expect_failures = [aws_scheduler_schedule.ingest]
}

run "reject_unmonitored_repair_state" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    enable_collector_incidents = true
    enable_automated_repair    = true
    automated_repair_states    = ["NC"]
  }
  expect_failures = [var.automated_repair_states]
}

run "reject_missing_recipients" {
  command = plan
  plan_options {
    target = [aws_sns_topic_subscription.collector_incidents]
  }
  variables {
    enable_collector_incidents     = true
    enable_collector_notifications = true
  }
  expect_failures = [var.collector_notification_emails]
}

run "reject_live_without_credentials" {
  command = plan
  plan_options {
    target = [aws_iam_role_policy.collector_repair]
  }
  variables {
    enable_collector_incidents = true
    enable_automated_repair    = true
    automated_repair_states    = ["CA"]
    automated_repair_dry_run   = false
  }
  expect_failures = [var.collector_github_repository_id, var.collector_github_oidc_provider_arn, var.collector_dispatch_secret_arn]
}

run "reject_wildcard_grants_or_wrong_account" {
  command = plan
  plan_options {
    target = [aws_iam_role_policy.collector_repair]
  }
  variables {
    enable_collector_incidents         = true
    enable_automated_repair            = true
    automated_repair_states            = ["CA"]
    automated_repair_dry_run           = false
    collector_github_repository_id     = "*"
    collector_github_oidc_provider_arn = "arn:aws:iam::111111111111:oidc-provider/token.actions.githubusercontent.com"
    collector_dispatch_secret_arn      = "arn:aws:secretsmanager:us-west-2:123456789012:secret:*"
  }
  expect_failures = [var.collector_github_repository_id, var.collector_github_oidc_provider_arn, var.collector_dispatch_secret_arn]
}

run "reject_unbounded_attempts" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    enable_collector_incidents = true
    automated_repair_limits    = { minutes = 21 }
    automated_repair_max_daily = 0
  }
  expect_failures = [var.automated_repair_limits, var.automated_repair_max_daily]
}

run "reject_invalid_threshold" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    enable_collector_incidents    = true
    collector_incident_thresholds = { CA = { failures = 0 } }
  }
  expect_failures = [var.collector_incident_thresholds]
}

run "reject_too_short_repair_window" {
  command = plan
  plan_options {
    target = [aws_lambda_function.ingest]
  }
  variables {
    enable_collector_incidents = true
    automated_repair_limits    = { minutes = 9 }
  }
  expect_failures = [var.automated_repair_limits]
}
