resource "aws_sns_topic" "new_notice" {
  name = "${var.project_name}-new-notice"
  tags = local.tags
}

resource "aws_sesv2_email_identity" "sender_domain" {
  email_identity = var.root_domain

  tags = local.tags
}

# Creating an SES recipient identity sends an AWS verification link. Keep
# addresses in ignored inputs. Resource keys are non-identifying aliases.
variable "ses_sandbox_recipients" {
  description = "Explicitly approved sandbox recipient verifications, keyed by a stable, non-email alias."
  type        = map(string)
  sensitive   = true
  nullable    = false
  default     = {}

  validation {
    condition = alltrue([for alias, address in var.ses_sandbox_recipients :
      can(regex("^[a-z][a-z0-9_-]*$", alias)) && can(regex("^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$", address))
    ]) && length(distinct(values(var.ses_sandbox_recipients))) == length(var.ses_sandbox_recipients)
    error_message = "Use non-identifying aliases and distinct email addresses."
  }
}

resource "aws_sesv2_email_identity" "sandbox_recipient" {
  for_each       = nonsensitive(toset(keys(var.ses_sandbox_recipients)))
  email_identity = var.ses_sandbox_recipients[each.key]
  tags           = local.tags
}

resource "aws_sns_topic_subscription" "matcher_subscription" {
  topic_arn = aws_sns_topic.new_notice.arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.matcher.arn
}

resource "aws_lambda_permission" "allow_sns" {
  statement_id  = "AllowExecutionFromSNS"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.matcher.function_name
  principal     = "sns.amazonaws.com"
  source_arn    = aws_sns_topic.new_notice.arn
}
