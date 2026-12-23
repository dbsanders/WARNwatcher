# Plan against dummy identities and verify the exact users-table scan boundary.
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
  target          = aws_apigatewayv2_integration.watchlist_lambda
  override_during = plan
  values          = { id = "mockintegration" }
}

variables {
  enable_custom_domains = false
}

run "admin_disabled_by_default" {
  command = plan
  plan_options {
    target = [aws_lambda_function.watchlist_api, aws_iam_role_policy.admin_users]
  }
  assert {
    condition = (
      aws_lambda_function.watchlist_api.environment[0].variables.ADMIN_EMAIL_SHA256 == "" &&
      length(aws_iam_role_policy.admin_users) == 0
    )
    error_message = "No administrator identity or users Scan permission should be configured by default."
  }
}

run "admin_projection_and_routes" {
  command = plan
  plan_options {
    target = [
      aws_lambda_function.watchlist_api, aws_iam_role_policy.admin_users,
      aws_apigatewayv2_route.watchlist_me, aws_apigatewayv2_route.watchlist_admin_users,
    ]
  }
  variables {
    administrator_email_sha256 = sha256("admin@example.invalid")
  }
  assert {
    condition = (
      aws_lambda_function.watchlist_api.environment[0].variables.ADMIN_EMAIL_SHA256 == var.administrator_email_sha256 &&
      aws_apigatewayv2_route.watchlist_me.route_key == "GET /me" &&
      aws_apigatewayv2_route.watchlist_admin_users.route_key == "POST /admin/users" &&
      aws_apigatewayv2_route.watchlist_me.target == "integrations/mockintegration" &&
      aws_apigatewayv2_route.watchlist_admin_users.target == "integrations/mockintegration"
    )
    error_message = "Both identity and administrator requests must reach the watchlist API."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.admin_users[0].policy).Statement == [{
      Effect   = "Allow"
      Action   = "dynamodb:Scan"
      Resource = aws_dynamodb_table.users.arn
      Condition = {
        StringEquals = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }
        Null         = { "dynamodb:Attributes" = "false" }
        "ForAllValues:StringEquals" = {
          "dynamodb:Attributes" = ["user_id", "email", "email_verified", "email_verified_at", "created_at"]
        }
      }
    }]
    error_message = "Allow Scan only with an explicit users-table projection limited to the five directory attributes."
  }
}

run "reject_plaintext_admin_email" {
  command = plan
  plan_options {
    target = [aws_lambda_function.watchlist_api]
  }
  variables {
    administrator_email_sha256 = "admin@example.invalid"
  }
  expect_failures = [var.administrator_email_sha256]
}

run "reject_uppercase_digest" {
  command = plan
  plan_options {
    target = [aws_lambda_function.watchlist_api]
  }
  variables {
    administrator_email_sha256 = upper(sha256("admin@example.invalid"))
  }
  expect_failures = [var.administrator_email_sha256]
}

run "two_admins_one_restricted_scan_grant" {
  command = plan
  plan_options {
    target = [aws_lambda_function.watchlist_api, aws_iam_role_policy.admin_users, aws_sesv2_email_identity.sandbox_recipient]
  }
  variables {
    administrator_email_sha256            = sha256("admin@example.invalid")
    additional_administrator_email_hashes = [sha256("admin@example.invalid"), sha256("second@example.invalid")]
  }
  assert {
    condition = (
      split(",", aws_lambda_function.watchlist_api.environment[0].variables.ADMIN_EMAIL_SHA256) == tolist([sha256("admin@example.invalid"), sha256("second@example.invalid")]) &&
      length(aws_iam_role_policy.admin_users) == 1 &&
      length(aws_sesv2_email_identity.sandbox_recipient) == 0
    )
    error_message = "Coalesce duplicate digests and leave SES verification independent of administrator roles."
  }
}

run "sandbox_verification_does_not_grant_site_access" {
  command = plan
  plan_options {
    target = [aws_lambda_function.watchlist_api, aws_iam_role_policy.admin_users, aws_sesv2_email_identity.sandbox_recipient]
  }
  variables {
    ses_sandbox_recipients = { sample = "sample@example.invalid" }
  }
  assert {
    condition = (
      aws_sesv2_email_identity.sandbox_recipient["sample"].email_identity == "sample@example.invalid" &&
      aws_lambda_function.watchlist_api.environment[0].variables.ADMIN_EMAIL_SHA256 == "" &&
      length(aws_iam_role_policy.admin_users) == 0
    )
    error_message = "A verified SES recipient must not become a site administrator."
  }
}

run "reject_additional_plaintext_admin_email" {
  command = plan
  plan_options {
    target = [aws_lambda_function.watchlist_api]
  }
  variables {
    additional_administrator_email_hashes = ["second@example.invalid"]
  }
  expect_failures = [var.additional_administrator_email_hashes]
}

run "reject_recipient_email_as_resource_key" {
  command = plan
  plan_options {
    target = [aws_sesv2_email_identity.sandbox_recipient]
  }
  variables {
    ses_sandbox_recipients = { "sample@example.invalid" = "sample@example.invalid" }
  }
  expect_failures = [var.ses_sandbox_recipients]
}
