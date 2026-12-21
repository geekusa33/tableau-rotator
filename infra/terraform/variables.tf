variable "name_prefix" {
  description = "Prefix for every resource name. Use one deployment per prefix (for example per environment, set from CI)."
  type        = string
  default     = "tableau-rotator"

  validation {
    condition     = can(regex("^[A-Za-z0-9-]{1,40}$", var.name_prefix))
    error_message = "name_prefix may contain letters, digits and '-' (max 40)."
  }
}

variable "aws_region" {
  description = "AWS region to deploy to."
  type        = string
}

variable "destinations" {
  description = <<-EOT
    Destination mappings: which Tableau site and connections each Secrets Manager secret is delivered to.
    Each entry is a tableau-rotator config object (name, aws.secret_id, credential, tableau) plus
    pat_secret_arn, the ARN of a secret holding {"name": "...", "secret": "..."} for a Tableau personal
    access token. aws.secret_id must be the full secret ARN. tableau.expected_site_id is required.
    See examples/destinations.example.json. No secret values belong here.
  EOT
  type        = any

  validation {
    condition     = length(var.destinations) > 0
    error_message = "At least one destination is required."
  }
}

variable "lambda_package_path" {
  description = "Path to the Lambda deployment zip built by `make lambda-package` (build/lambda.zip)."
  type        = string
  default     = "../../build/lambda.zip"
}

variable "lambda_runtime" {
  description = "Python runtime for the functions."
  type        = string
  default     = "python3.12"
}

variable "lambda_architecture" {
  description = "arm64 or x86_64. Must match the platform the package was built for."
  type        = string
  default     = "arm64"
}

variable "notification_emails" {
  description = "Email addresses subscribed to the notification topic (each must confirm the subscription)."
  type        = list(string)
  default     = []
}

variable "kms_key_arns" {
  description = "Customer-managed KMS keys that encrypt the database or PAT secrets (empty if they use aws/secretsmanager)."
  type        = list(string)
  default     = []
}

variable "sns_kms_key_id" {
  description = "KMS key for the SNS topic. Defaults to the AWS-managed key."
  type        = string
  default     = "alias/aws/sns"
}

variable "max_concurrency" {
  description = "How many Tableau connections are updated in parallel."
  type        = number
  default     = 4
}

variable "retry_interval_seconds" {
  description = "First retry delay for retryable Tableau errors (5xx, 429, network). Doubles each retry."
  type        = number
  default     = 5
}

variable "retry_max_attempts" {
  description = "Step Functions Retry MaxAttempts for retryable Tableau errors."
  type        = number
  default     = 3
}

variable "refresh_poll_seconds" {
  description = "Wait between extract-refresh job polls."
  type        = number
  default     = 30
}

variable "refresh_max_polls" {
  description = "Polls before a running refresh job counts as timed out."
  type        = number
  default     = 120
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the functions and the state machine."
  type        = number
  default     = 90
}

variable "lambda_timeout_seconds" {
  description = "Timeout for each function."
  type        = number
  default     = 120
}

variable "aws_endpoint_url" {
  description = "Emulator endpoint for the Terraform provider (for example http://localhost:4566). Null for real AWS."
  type        = string
  default     = null
}

variable "lambda_aws_endpoint_url" {
  description = "AWS endpoint the functions use (emulators only). Null for real AWS."
  type        = string
  default     = null
}

variable "tableau_base_url_override" {
  description = "Replaces every destination's tableau.server_url (emulators and local fakes only). Null for real use."
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default     = {}
}
