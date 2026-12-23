mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}
mock_provider "aws" {
  alias = "us_east_1"
}
mock_provider "random" {}

variables {
  enable_custom_domains = false
}

run "default_email_senders" {
  command = plan
  plan_options {
    target = [aws_lambda_function.matcher, aws_lambda_function.monthly_digest, aws_lambda_function.watchlist_api]
  }
  assert {
    condition = (
      aws_lambda_function.matcher.environment[0].variables.ALERT_SENDER_EMAIL == "alerts@warnwatcher.com" &&
      aws_lambda_function.monthly_digest.environment[0].variables.ALERT_SENDER_EMAIL == "alerts@warnwatcher.com" &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_SENDER_EMAIL == "alerts@warnwatcher.com" &&
      aws_lambda_function.watchlist_api.environment[0].variables.PASSWORD_RESET_FROM_EMAIL == "support@warnwatcher.com"
    )
    error_message = "Matches and digests use the alerts address. Verification and resets use the account address."
  }
}

run "independent_email_sender_overrides" {
  command = plan
  plan_options {
    target = [aws_lambda_function.matcher, aws_lambda_function.monthly_digest, aws_lambda_function.watchlist_api]
  }
  variables {
    alert_sender_email   = "notices@example.invalid"
    account_sender_email = "accounts@example.invalid"
  }
  assert {
    condition = (
      aws_lambda_function.matcher.environment[0].variables.ALERT_SENDER_EMAIL == var.alert_sender_email &&
      aws_lambda_function.monthly_digest.environment[0].variables.ALERT_SENDER_EMAIL == var.alert_sender_email &&
      aws_lambda_function.watchlist_api.environment[0].variables.ALERT_SENDER_EMAIL == var.alert_sender_email &&
      aws_lambda_function.watchlist_api.environment[0].variables.PASSWORD_RESET_FROM_EMAIL == var.account_sender_email
    )
    error_message = "Notification and account senders must be independently configurable."
  }
}
