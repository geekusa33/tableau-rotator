# The environment (account, region, credentials) comes from the caller: CI, a profile, or tfvars.
# Nothing here is specific to dev, UAT or prod.
provider "aws" {
  region = var.aws_region

  # Point every service at an emulator (LocalStack) when aws_endpoint_url is set.
  # `tflocal` does the same automatically; this variable lets plain `terraform` do it too.
  skip_credentials_validation = var.aws_endpoint_url != null
  skip_requesting_account_id  = var.aws_endpoint_url != null
  skip_metadata_api_check     = var.aws_endpoint_url != null

  dynamic "endpoints" {
    for_each = var.aws_endpoint_url == null ? [] : [var.aws_endpoint_url]
    content {
      cloudwatchlogs = endpoints.value
      events         = endpoints.value
      iam            = endpoints.value
      kms            = endpoints.value
      lambda         = endpoints.value
      secretsmanager = endpoints.value
      sfn            = endpoints.value
      sns            = endpoints.value
      sts            = endpoints.value
    }
  }

  default_tags {
    tags = var.tags
  }
}
