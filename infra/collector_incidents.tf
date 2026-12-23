# Optional collector monitoring shares the private raw bucket and source-state
# table. Turning it off never removes an agency report, checkpoint or incident.
variable "enable_collector_incidents" {
  type        = bool
  default     = false
  nullable    = false
  description = "Monitor the existing California job and enabled shadow collectors. Master switch for all incident features."
}

variable "enable_collector_notifications" {
  type        = bool
  default     = false
  nullable    = false
  description = "Create the separate incident topic, alarm destination and email subscriptions while monitoring is enabled."
}

variable "collector_notification_emails" {
  type        = set(string)
  default     = []
  nullable    = false
  sensitive   = true
  description = "Incident recipients. SNS confirmation is required. Subscription endpoints are stored in private Terraform state."

  validation {
    condition = !local.collector_notify || (
      length(var.collector_notification_emails) > 0 &&
      alltrue([for address in var.collector_notification_emails : can(regex("^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$", address))]) &&
      length(distinct([for address in var.collector_notification_emails : lower(address)])) == length(var.collector_notification_emails)
    )
    error_message = "Enable notifications only with a nonempty set of distinct recipient email addresses."
  }
}

variable "enable_automated_repair" {
  type        = bool
  default     = false
  nullable    = false
  description = "Allow incident reservations for selected monitored collectors. Disabled globally when monitoring is off."
}

variable "automated_repair_states" {
  type        = set(string)
  default     = []
  nullable    = false
  description = "Monitored states allowed to request a repair. Only the CA and NC header gates are implemented."

  validation {
    condition = !local.collector_repair || (
      length(var.automated_repair_states) > 0 &&
      length(setsubtract(var.automated_repair_states, setintersection(local.collector_states, ["CA", "NC"]))) == 0
    )
    error_message = "Select at least one monitored collector with a reviewed repair gate."
  }
}

variable "automated_repair_dry_run" {
  type        = bool
  default     = true
  nullable    = false
  description = "Exercise reservations and transitions locally in the monitor without dispatch, secret access or a GitHub role."
}

variable "automated_repair_max_daily" {
  type        = number
  default     = 5
  nullable    = false
  description = "Maximum attempts per UTC day across all monitored states, including dry runs."

  validation {
    condition     = floor(var.automated_repair_max_daily) == var.automated_repair_max_daily && var.automated_repair_max_daily >= 1 && var.automated_repair_max_daily <= 100
    error_message = "Use a daily limit from 1 to 100 or turn off automated repair."
  }
}

variable "automated_repair_limits" {
  type = object({
    max_attempts   = optional(number, 2)
    concurrent     = optional(number, 2)
    minutes        = optional(number, 20)
    cooldown_hours = optional(number, 6)
    max_bytes      = optional(number, 4096)
  })
  default     = {}
  nullable    = false
  description = "Per-incident attempt cap, global concurrency, reservation lifetime, failed attempt cooldown and sanitized input size."

  validation {
    condition = alltrue([for key, value in var.automated_repair_limits :
      value == floor(value) && value >= (key == "max_bytes" ? 256 : (key == "minutes" ? 10 : 1)) &&
      value <= { max_attempts = 10, concurrent = 10, minutes = 20, cooldown_hours = 168, max_bytes = 16384 }[key]
    ])
    error_message = "Use integer limits within incidents.policy.Policy bounds. A reservation must last 10 to 20 minutes."
  }
}

variable "collector_incident_thresholds" {
  type        = any
  default     = {}
  nullable    = false
  description = "Sparse overrides by default, CA or NC. Numeric thresholds are integers. required_fields is a list of normalized field names."

  validation {
    condition = try(
      length(setsubtract(keys(var.collector_incident_thresholds), ["default", "CA", "NC"])) == 0 &&
      alltrue([for rules in values(var.collector_incident_thresholds) :
        can(keys(rules)) && alltrue([for name, value in rules :
          name == "required_fields" ? length(setsubtract(toset(value), local.collector_required_fields)) == 0 : (
            value == floor(value) && value >= local.collector_threshold_bounds[name][0] &&
            (local.collector_threshold_bounds[name][1] == null ? true : value <= local.collector_threshold_bounds[name][1])
          )
        ])
      ]),
      false
    )
    error_message = "Use supported collector thresholds, field names and bounds from incidents/policy.py and diagnostics.py."
  }
}

variable "collector_dispatch_secret_arn" {
  type        = string
  default     = ""
  nullable    = false
  description = "Complete ARN of one preexisting Secrets Manager secret holding the GitHub App settings. Supply no secret material."

  validation {
    condition = !local.collector_live || can(regex(
      "^arn:aws:secretsmanager:${var.region}:${var.expected_account_id}:secret:[A-Za-z0-9/_+=.@-]+-[A-Za-z0-9]{6}$",
      var.collector_dispatch_secret_arn
    ))
    error_message = "Live repairs require the full same-account, same-region ARN of the existing GitHub dispatch secret."
  }
}

variable "collector_github_oidc_provider_arn" {
  type        = string
  default     = ""
  nullable    = false
  description = "ARN of the existing token.actions.githubusercontent.com provider in this AWS account."

  validation {
    condition     = !local.collector_live || var.collector_github_oidc_provider_arn == "arn:aws:iam::${var.expected_account_id}:oidc-provider/token.actions.githubusercontent.com"
    error_message = "Live repairs require the account's existing GitHub Actions OIDC provider."
  }
}

variable "collector_github_repository_id" {
  type        = string
  default     = ""
  nullable    = false
  description = "Immutable numeric GitHub repository ID used in the customized OIDC subject for WARNwatcher."

  validation {
    condition     = !local.collector_live || can(regex("^[1-9][0-9]{0,18}$", var.collector_github_repository_id))
    error_message = "Live repairs require the numeric GitHub repository ID."
  }
}

locals {
  collector_states  = setunion(toset(["CA"]), var.collection_states)
  collector_notify  = var.enable_collector_incidents && var.enable_collector_notifications
  collector_repair  = var.enable_collector_incidents && var.enable_automated_repair
  collector_live    = local.collector_repair && !var.automated_repair_dry_run
  collector_workers = var.enable_collector_incidents ? toset(concat(["monitor", "admin"], local.collector_live ? ["bridge"] : [])) : toset([])
  collector_zip     = "${path.module}/../dist/collector_control.zip"

  collector_threshold_bounds = {
    failures         = [1, 30], structural = [1, 30], grace_minutes = [1, 1440]
    min_year         = [1, null], max_employees = [1, null], min_baseline = [1, null]
    rolling_days     = [0, null], filing_future_days = [0, null], effective_future_days = [0, null]
    drop_percent     = [1, 100], missing_percent = [1, 100]
    rejected_percent = [1, 100], duplicate_percent = [1, 100]
  }
  collector_required_fields = [
    "notice_date", "received_date", "processed_date", "posted_date",
    "effective_date", "effective_end_date", "effective_end", "closing_date", "closing_end",
    "source_notice_number", "employees_affected", "notice_type"
  ]
  collector_environment = var.enable_collector_incidents ? {
    MONITORED_STATES = join(",", sort(tolist(local.collector_states)))
    COLLECTOR_POLICY = jsonencode(merge(var.automated_repair_limits, {
      notifications = local.collector_notify
      repair        = local.collector_repair
      repair_states = local.collector_repair ? sort(tolist(var.automated_repair_states)) : []
      dry_run       = var.automated_repair_dry_run
      max_daily     = var.automated_repair_max_daily
      thresholds    = var.collector_incident_thresholds
    }))
  } : {}

  collector_recipients = { for address in var.collector_notification_emails : sha256(address) => address }
  collector_alarm      = "${var.project_name}-collector-monitor"
  collector_subject    = "repository_id:${var.collector_github_repository_id}:ref:refs/heads/main:workflow_ref:dbsanders/WARNwatcher/.github/workflows/repair-collector.yml@refs/heads/main:event_name:workflow_dispatch"

  # The administrator cannot touch the global budget. Only the bridge is
  # callable by GitHub and it is limited to states selected for repair.
  collector_keys = {
    for worker in local.collector_workers : worker => concat(
      worker == "admin" ? [] : ["COLLECTOR#v1#budget"],
      flatten([for code in sort(tolist(worker == "bridge" ? var.automated_repair_states : local.collector_states)) : [
        "COLLECTOR#v1#health#${code}", "COLLECTOR#v1#incident#WW-${code}-*"
      ]])
    )
  }
}

# S3 accepts a single lifecycle configuration per bucket. Confirm no unmanaged
# rules before first activation. This filter excludes both validated archives.
resource "aws_s3_bucket_lifecycle_configuration" "collector_diagnostics" {
  count  = var.enable_collector_incidents ? 1 : 0
  bucket = aws_s3_bucket.raw.id

  rule {
    id     = "expire-collector-diagnostics"
    status = "Enabled"
    filter {
      prefix = "diagnostics/v1/"
    }
    expiration {
      days = 30
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.raw, aws_s3_bucket_server_side_encryption_configuration.raw, aws_s3_bucket_public_access_block.raw]
}

resource "aws_cloudwatch_log_group" "collector_control" {
  for_each          = local.collector_workers
  name              = "/aws/lambda/${var.project_name}-collector-${each.key}"
  retention_in_days = 14
  tags              = local.tags
}

resource "aws_iam_role" "collector_control" {
  for_each           = local.collector_workers
  name               = "${var.project_name}-collector-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "collector_control" {
  for_each = local.collector_workers
  name     = "${var.project_name}-collector-${each.key}"
  role     = aws_iam_role.collector_control[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = aws_dynamodb_table.source_state.arn
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = local.collector_keys[each.key] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        # TransactWriteItems authorizes each Put through the underlying action.
        Effect   = "Allow"
        Action   = "dynamodb:PutItem"
        Resource = aws_dynamodb_table.source_state.arn
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = local.collector_keys[each.key] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
          StringEquals              = { "dynamodb:EnclosingOperation" = "TransactWriteItems" }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.collector_control[each.key].arn}:*"
      }
      ], each.key == "monitor" && local.collector_notify ? [{
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.collector_incidents[0].arn
        }] : [], each.key == "monitor" && local.collector_live ? [{
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = var.collector_dispatch_secret_arn
    }] : [])
  })
}

resource "aws_lambda_function" "collector_control" {
  for_each         = local.collector_workers
  function_name    = "${var.project_name}-collector-${each.key}"
  role             = aws_iam_role.collector_control[each.key].arn
  runtime          = "python3.11"
  handler          = "app.${each.key}_handler"
  filename         = local.collector_zip
  source_code_hash = var.enable_collector_incidents ? filebase64sha256(local.collector_zip) : null
  timeout          = each.key == "monitor" ? 120 : 15
  memory_size      = 256

  environment {
    variables = merge(
      local.collector_environment,
      { SOURCE_STATE_TABLE = aws_dynamodb_table.source_state.name },
      each.key == "monitor" && local.collector_notify ? { COLLECTOR_TOPIC_ARN = aws_sns_topic.collector_incidents[0].arn } : {},
      each.key == "monitor" && local.collector_live ? { DISPATCH_SECRET_ARN = var.collector_dispatch_secret_arn } : {}
    )
  }

  depends_on = [aws_iam_role_policy.collector_control]
  tags       = local.tags
}

# Admin routes always use the existing API integration and server-side RBAC.
resource "aws_iam_role_policy" "collector_admin_invoke" {
  count = var.enable_collector_incidents ? 1 : 0
  name  = "${var.project_name}-collector-admin-invoke"
  role  = aws_iam_role.watchlist_api_lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.collector_control["admin"].arn
    }]
  })
}

resource "aws_apigatewayv2_route" "collector_admin" {
  for_each  = var.enable_collector_incidents ? toset(["/admin/collectors", "/admin/collectors/detail", "/admin/collectors/retry"]) : toset([])
  api_id    = aws_apigatewayv2_api.watchlist.id
  route_key = "POST ${each.key}"
  target    = "integrations/${aws_apigatewayv2_integration.watchlist_lambda.id}"

  depends_on = [aws_iam_role_policy.collector_admin_invoke]
}

resource "aws_iam_role" "collector_scheduler" {
  count = var.enable_collector_incidents ? 1 : 0
  name  = "${var.project_name}-collector-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.expected_account_id }
        ArnEquals    = { "aws:SourceArn" = aws_scheduler_schedule_group.this.arn }
      }
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "collector_scheduler" {
  count = var.enable_collector_incidents ? 1 : 0
  name  = "${var.project_name}-collector-scheduler"
  role  = aws_iam_role.collector_scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.collector_control["monitor"].arn
    }]
  })
}

resource "aws_scheduler_schedule" "collector_monitor" {
  count               = var.enable_collector_incidents ? 1 : 0
  name                = local.collector_alarm
  group_name          = aws_scheduler_schedule_group.this.name
  schedule_expression = "rate(5 minutes)"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.collector_control["monitor"].arn
    role_arn = aws_iam_role.collector_scheduler[0].arn
    input    = jsonencode({ task = "monitor" })
    retry_policy {
      maximum_event_age_in_seconds = 300
      maximum_retry_attempts       = 2
    }
  }

  depends_on = [aws_iam_role_policy.collector_scheduler]
}

# Every monitor invocation writes a numeric result including zero. Missing
# periods therefore catch both a silent schedule and a failed invocation.
resource "aws_cloudwatch_log_metric_filter" "collector_monitor" {
  count          = var.enable_collector_incidents ? 1 : 0
  name           = local.collector_alarm
  log_group_name = aws_cloudwatch_log_group.collector_control["monitor"].name
  pattern        = "{ $.event = \"collector_monitor\" && $.errors = * }"
  metric_transformation {
    name      = "MonitorErrors"
    namespace = "${var.project_name}/Collectors"
    value     = "$.errors"
  }
}

resource "aws_cloudwatch_metric_alarm" "collector_monitor" {
  count               = var.enable_collector_incidents ? 1 : 0
  alarm_name          = local.collector_alarm
  alarm_description   = "Collector monitor reported errors or missed two consecutive five-minute checks."
  namespace           = aws_cloudwatch_log_metric_filter.collector_monitor[0].metric_transformation[0].namespace
  metric_name         = aws_cloudwatch_log_metric_filter.collector_monitor[0].metric_transformation[0].name
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = local.collector_notify ? [aws_sns_topic.collector_incidents[0].arn] : []
  depends_on          = [aws_sns_topic_policy.collector_incidents]
  tags                = local.tags
}

resource "aws_sns_topic" "collector_incidents" {
  count = local.collector_notify ? 1 : 0
  name  = "${var.project_name}-collector-incidents"
  tags  = local.tags
}

resource "aws_sns_topic_policy" "collector_incidents" {
  count = local.collector_notify ? 1 : 0
  arn   = aws_sns_topic.collector_incidents[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowCollectorMonitorAlarm"
      Effect    = "Allow"
      Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.collector_incidents[0].arn
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.expected_account_id }
        ArnEquals    = { "aws:SourceArn" = "arn:aws:cloudwatch:${var.region}:${var.expected_account_id}:alarm:${local.collector_alarm}" }
      }
    }]
  })
}

resource "aws_sns_topic_subscription" "collector_incidents" {
  for_each  = local.collector_notify ? nonsensitive(toset(keys(local.collector_recipients))) : toset([])
  topic_arn = aws_sns_topic.collector_incidents[0].arn
  protocol  = "email"
  endpoint  = local.collector_recipients[each.key]
}

# GitHub may invoke only the bridge. It has no access to Lambda configuration,
# source documents, subscriber data, the dispatch secret or deployment APIs.
resource "aws_iam_role" "collector_repair" {
  count = local.collector_live ? 1 : 0
  name  = "${var.project_name}-collector-repair"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.collector_github_oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = local.collector_subject
        }
      }
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "collector_repair" {
  count = local.collector_live ? 1 : 0
  name  = "${var.project_name}-collector-bridge-invoke"
  role  = aws_iam_role.collector_repair[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.collector_control["bridge"].arn
    }]
  })
}

output "collector_repair_role_arn" {
  description = "AWS role for the trusted workflow's bridge calls."
  value       = local.collector_live ? aws_iam_role.collector_repair[0].arn : null
}

output "collector_bridge_function_arn" {
  description = "Only this function may be invoked by the repair workflow."
  value       = local.collector_live ? aws_lambda_function.collector_control["bridge"].arn : null
}

output "collector_repair_oidc_subject" {
  description = "Exact subject required on GitHub Actions OIDC tokens for live repair."
  value       = local.collector_live ? local.collector_subject : null
}

output "collector_incident_topic_arn" {
  description = "Dedicated operational destination for collector notifications."
  value       = local.collector_notify ? aws_sns_topic.collector_incidents[0].arn : null
}

output "collector_monitor_function" {
  description = "Independent collector watchdog and incident notification worker."
  value       = var.enable_collector_incidents ? aws_lambda_function.collector_control["monitor"].function_name : null
}

output "collector_admin_function" {
  description = "IAM-only collector administration entry point."
  value       = var.enable_collector_incidents ? aws_lambda_function.collector_control["admin"].function_name : null
}
