variable "administrator_email_sha256" {
  description = "Lowercase SHA-256 hex digest of the normalized administrator email. Leave empty if there is no primary administrator."
  type        = string
  default     = ""
  nullable    = false
  sensitive   = true

  validation {
    condition     = var.administrator_email_sha256 == "" || can(regex("^[0-9a-f]{64}$", var.administrator_email_sha256))
    error_message = "Use an empty string or a 64-character lowercase hexadecimal digest."
  }
}

variable "additional_administrator_email_hashes" {
  description = "Additional verified administrators, using normalized SHA-256 email digests."
  type        = set(string)
  default     = []
  nullable    = false
  sensitive   = true

  validation {
    condition     = alltrue([for digest in var.additional_administrator_email_hashes : can(regex("^[0-9a-f]{64}$", digest))])
    error_message = "Use only 64-character lowercase hexadecimal email digests."
  }
}

locals {
  administrator_email_hashes = distinct(compact(concat(
    [var.administrator_email_sha256], sort(tolist(var.additional_administrator_email_hashes))
  )))
}

# Authentication still requires GetItem on a single user. Only the admin
# directory needs Scan, and only with an explicit, limited projection.
resource "aws_iam_role_policy" "admin_users" {
  count = nonsensitive(length(local.administrator_email_hashes) > 0) ? 1 : 0
  name  = "${var.project_name}-admin-users"
  role  = aws_iam_role.watchlist_api_lambda.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "dynamodb:Scan"
      Resource = aws_dynamodb_table.users.arn
      Condition = {
        StringEquals = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }
        # ForAllValues alone matches a missing attributes list.
        Null = { "dynamodb:Attributes" = "false" }
        "ForAllValues:StringEquals" = {
          "dynamodb:Attributes" = ["user_id", "email", "email_verified", "email_verified_at", "created_at"]
        }
      }
    }]
  })
}
