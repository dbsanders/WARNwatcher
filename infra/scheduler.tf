# The Lambda uses the same local check times to decide when a check is overdue.
locals {
  collection_schedules = jsondecode(file("${path.module}/../lambda/ingest/schedules.json"))
  weekdays             = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
  # Keep local calendars for source health and daily request limits. These
  # US zones observe the same DST dates and all checks run after the switch.
  scheduler_zone = "America/Los_Angeles"
  hours_ahead_of_pacific = {
    "America/Los_Angeles" = 0
    "America/Denver"      = 1
    "America/Chicago"     = 2
    "America/New_York"    = 3
  }
  collection_cron = {
    for state, source in local.collection_schedules : state => format(
      "cron(%d %d ? * %s *)", source.minute, source.hour - local.hours_ahead_of_pacific[source.zone],
      length(source.weekdays) == 7 ? "*" : join(",", [for day in source.weekdays : local.weekdays[day]])
    )
  }
  alert_states          = join(",", sort(tolist(var.alert_states)))
  approved_alert_states = toset(jsondecode(file("${path.module}/../lambda/ingest/alert_states.json")))
  reviewed_feeds = toset([
    for code, feed in local.collection_schedules : code
    if !feed.fixture_only && (code == "NC" || try(feed.collection_only, false)) &&
    try(contains(["notice", "received", "submitted"], feed.filing_date_basis), false)
  ])
}

variable "alert_states" {
  type        = set(string)
  description = "States approved for user alerts. Collection schedules are independent of delivery."
  default     = ["CA"]
  nullable    = false

  validation {
    condition = (
      length(setsubtract(var.alert_states, local.approved_alert_states)) == 0 &&
      length(setsubtract(var.alert_states, setunion(["CA"], var.published_collection_states))) == 0 &&
      (length(setsubtract(var.alert_states, ["CA"])) == 0 || var.new_filings_from != "")
    )
    error_message = "Alerts require a reviewed delivery path, a published schedule and a filing date cutoff for expanded coverage."
  }
}

variable "new_filings_from" {
  type        = string
  description = "Earliest eligible filing day in each state. Keep the original launch day across deployments."
  default     = ""
  nullable    = false

  validation {
    condition     = var.new_filings_from == "" || can(formatdate("YYYY-MM-DD", "${var.new_filings_from}T00:00:00Z"))
    error_message = "Use a valid YYYY-MM-DD filing date."
  }
}

variable "collection_states" {
  type        = set(string)
  description = "Reviewed states to collect in shadow mode. California keeps its existing delivery path."
  default     = []
  nullable    = false

  validation {
    condition = alltrue([
      for state in var.collection_states : state == "NC"
    ])
    error_message = "Only North Carolina supports the legacy shadow workflow."
  }
}

variable "validation_states" {
  type        = set(string)
  description = "Private one-time validation imports. No schedule, public display, incidents or alerts."
  default     = []
  nullable    = false

  validation {
    condition     = length(setsubtract(var.validation_states, local.reviewed_feeds)) == 0
    error_message = "Validation is restricted to reviewed HTTP adapters with a date basis."
  }
}

variable "published_collection_states" {
  type        = set(string)
  description = "Scheduled public coverage. Delivery requires independent approval in alert_states."
  default     = []
  nullable    = false

  validation {
    condition     = length(setsubtract(var.published_collection_states, local.reviewed_feeds)) == 0
    error_message = "Public coverage requires a reviewed collection-only source."
  }

  validation {
    condition = (
      length(setintersection(var.validation_states, var.published_collection_states)) == 0 &&
      length(setintersection(var.collection_states, setunion(var.validation_states, var.published_collection_states))) == 0
    )
    error_message = "Each state must use exactly one of validation, shadow or public collection."
  }
}

resource "aws_scheduler_schedule_group" "this" {
  name = "${var.project_name}-group"
  tags = local.tags
}

resource "aws_scheduler_schedule" "ingest" {
  name       = "${var.project_name}-ingest-schedule"
  group_name = aws_scheduler_schedule_group.this.name

  schedule_expression          = coalesce(var.schedule_expression, local.collection_cron.CA)
  schedule_expression_timezone = local.scheduler_zone

  lifecycle {
    precondition {
      condition     = !var.enable_collector_incidents || coalesce(var.schedule_expression, local.collection_cron.CA) == local.collection_cron.CA
      error_message = "Monitored California runs must follow the shared schedules.json clock for missed collection detection."
    }
  }

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.ingest.arn
    role_arn = aws_iam_role.scheduler_invoke.arn
    # Preserve the legacy payload by default. Scheduler needs literal angle brackets.
    input = (var.enable_collector_incidents ? <<-JSON
      {"state":"CA","force":false,"legacy":true,"scheduled_at":"<aws.scheduler.scheduled-time>"}
    JSON
    : jsonencode({ state = "CA", force = false, legacy = true }))
  }
}

# Each source gets its own schedule, invocation and retry budget. Existing
# Scheduler role permissions already cover the shared Lambda in this account.
resource "aws_scheduler_schedule" "state_ingest" {
  for_each = {
    for state, source in local.collection_schedules : state => source
    if state != "CA" && (state == "AL" || !try(source.collection_only, false) || contains(var.published_collection_states, state))
  }

  name                         = "${var.project_name}-ingest-${lower(each.key)}"
  group_name                   = aws_scheduler_schedule_group.this.name
  state                        = contains(setunion(var.collection_states, var.published_collection_states), each.key) ? "ENABLED" : "DISABLED"
  schedule_expression          = local.collection_cron[each.key]
  schedule_expression_timezone = local.scheduler_zone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.ingest.arn
    role_arn = aws_iam_role.scheduler_invoke.arn
    # Keep the placeholder literal. jsonencode escapes angle brackets.
    input = <<-JSON
      {"state":${jsonencode(each.key)},"scheduled_at":"<aws.scheduler.scheduled-time>"}
    JSON

    # Bounds delivery failures. Handler errors are retried by Lambda itself.
    retry_policy {
      maximum_event_age_in_seconds = 3600
      maximum_retry_attempts       = 2
    }
  }

  depends_on = [aws_iam_role_policy.scheduler_invoke_policy, aws_iam_role_policy.ingest_policy]
}

resource "aws_scheduler_schedule" "monthly_digest" {
  name       = "${var.project_name}-monthly-digest-schedule"
  group_name = aws_scheduler_schedule_group.this.name

  schedule_expression          = var.monthly_digest_schedule_expression
  schedule_expression_timezone = local.scheduler_zone

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.monthly_digest.arn
    role_arn = aws_iam_role.scheduler_invoke.arn
    input    = jsonencode({})
  }
}
