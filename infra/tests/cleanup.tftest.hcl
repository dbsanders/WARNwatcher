# No deployed backend, credentials, state or resource changes.
mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}
mock_provider "aws" {
  alias = "us_east_1"
}
mock_provider "random" {}

override_resource {
  target          = aws_dynamodb_table.users
  override_during = plan
  values          = { arn = "arn:aws:dynamodb:us-west-2:123456789012:table/mock-users" }
}
override_resource {
  target          = aws_cloudwatch_log_group.cleanup_unverified
  override_during = plan
  values          = { arn = "arn:aws:logs:us-west-2:123456789012:log-group:mock-cleanup" }
}

variables {
  enable_custom_domains = false
}

run "disabled_by_default" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.cleanup_unverified]
  }
  assert {
    condition     = length(aws_scheduler_schedule.cleanup_unverified) == 0 && length(aws_lambda_function.cleanup_unverified) == 0
    error_message = "Default settings must not provision a cleanup job."
  }
}

run "counts_only" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.cleanup_unverified]
  }
  variables {
    enable_unverified_cleanup = true
  }
  assert {
    condition     = aws_lambda_function.cleanup_unverified[0].environment[0].variables.DELETE_UNVERIFIED_USERS == "false"
    error_message = "Initial cleanup must only count candidates."
  }
  assert {
    condition     = !strcontains(aws_iam_role_policy.cleanup_unverified[0].policy, "dynamodb:DeleteItem")
    error_message = "Read-only mode must not grant deletion."
  }
  assert {
    condition     = aws_scheduler_schedule.cleanup_unverified[0].schedule_expression == "rate(1 hour)"
    error_message = "Expect one check per hour."
  }
}

run "explicit_deletion" {
  command = plan
  plan_options {
    target = [aws_scheduler_schedule.cleanup_unverified]
  }
  variables {
    enable_unverified_cleanup = true
    delete_unverified_users   = true
  }
  assert {
    condition     = aws_lambda_function.cleanup_unverified[0].environment[0].variables.DELETE_UNVERIFIED_USERS == "true"
    error_message = "Deletion must require both settings."
  }
  assert {
    condition     = contains(jsondecode(aws_iam_role_policy.cleanup_unverified[0].policy).Statement[0].Action, "dynamodb:DeleteItem") && jsondecode(aws_iam_role_policy.cleanup_unverified[0].policy).Statement[0].Resource == aws_dynamodb_table.users.arn
    error_message = "Restrict conditional deletes to the user table."
  }
}
