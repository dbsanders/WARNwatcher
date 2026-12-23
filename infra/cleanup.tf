# This schedule is independent of ingestion and the Pacific-time digest.
variable "enable_unverified_cleanup" {
  type        = bool
  description = "Provision hourly cleanup of unverified signups at least 72 hours old."
  default     = false
}

variable "delete_unverified_users" {
  type        = bool
  description = "Allow conditional user deletion. Leave false for read-only counts."
  default     = false
}

locals {
  cleanup_name     = "${var.project_name}-cleanup-unverified"
  cleanup_zip_path = "${path.module}/../dist/cleanup_unverified.zip"
}

resource "aws_cloudwatch_log_group" "cleanup_unverified" {
  count             = var.enable_unverified_cleanup ? 1 : 0
  name              = "/aws/lambda/${local.cleanup_name}"
  retention_in_days = 14
  tags              = local.tags
}

resource "aws_iam_role" "cleanup_unverified" {
  count              = var.enable_unverified_cleanup ? 1 : 0
  name               = "${local.cleanup_name}-lambda-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "cleanup_unverified" {
  count = var.enable_unverified_cleanup ? 1 : 0
  name  = "${local.cleanup_name}-lambda-policy"
  role  = aws_iam_role.cleanup_unverified[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = var.delete_unverified_users ? ["dynamodb:Scan", "dynamodb:DeleteItem"] : ["dynamodb:Scan"]
        Resource = aws_dynamodb_table.users.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.cleanup_unverified[0].arn}:*"
      }
    ]
  })
}

resource "aws_lambda_function" "cleanup_unverified" {
  count            = var.enable_unverified_cleanup ? 1 : 0
  function_name    = local.cleanup_name
  role             = aws_iam_role.cleanup_unverified[0].arn
  runtime          = "python3.11"
  handler          = "app.handler"
  filename         = local.cleanup_zip_path
  source_code_hash = var.enable_unverified_cleanup ? filebase64sha256(local.cleanup_zip_path) : null
  timeout          = 120
  memory_size      = 128

  environment {
    variables = {
      USERS_TABLE             = aws_dynamodb_table.users.name
      DELETE_UNVERIFIED_USERS = tostring(var.delete_unverified_users)
    }
  }

  depends_on = [aws_iam_role_policy.cleanup_unverified]
  tags       = local.tags
}

# Keep invocation separate from the existing ingestion and digest role.
resource "aws_iam_role" "cleanup_scheduler" {
  count = var.enable_unverified_cleanup ? 1 : 0
  name  = "${local.cleanup_name}-scheduler-role"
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

resource "aws_iam_role_policy" "cleanup_scheduler" {
  count = var.enable_unverified_cleanup ? 1 : 0
  name  = "${local.cleanup_name}-scheduler-policy"
  role  = aws_iam_role.cleanup_scheduler[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.cleanup_unverified[0].arn
    }]
  })
}

resource "aws_scheduler_schedule" "cleanup_unverified" {
  count               = var.enable_unverified_cleanup ? 1 : 0
  name                = "${local.cleanup_name}-schedule"
  group_name          = aws_scheduler_schedule_group.this.name
  schedule_expression = "rate(1 hour)"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.cleanup_unverified[0].arn
    role_arn = aws_iam_role.cleanup_scheduler[0].arn
    input    = jsonencode({})
  }

  depends_on = [aws_iam_role_policy.cleanup_scheduler]
}
