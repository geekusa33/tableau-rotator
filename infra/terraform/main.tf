locals {
  secret_arns     = distinct([for d in var.destinations : d.aws.secret_id])
  pat_secret_arns = distinct([for d in var.destinations : d.pat_secret_arn])

  # Functions called by the state machine. The start function is separate (EventBridge target).
  workflow_functions = {
    resolve_version   = "tableau_rotator.serverless.handlers.resolve_version_handler"
    load_targets      = "tableau_rotator.serverless.handlers.load_targets_handler"
    update_connection = "tableau_rotator.serverless.handlers.update_connection_handler"
    summarize         = "tableau_rotator.serverless.handlers.summarize_handler"
    start_refresh     = "tableau_rotator.serverless.handlers.start_refresh_handler"
    poll_refresh      = "tableau_rotator.serverless.handlers.poll_refresh_handler"
  }

  # summarize needs no AWS access; the others read secrets.
  function_role = {
    resolve_version   = "worker"
    load_targets      = "worker"
    update_connection = "worker"
    summarize         = "summarize"
    start_refresh     = "worker"
    poll_refresh      = "worker"
  }

  common_env = merge(
    {
      TR_DESTINATIONS_JSON = jsonencode(var.destinations)
      TR_REFRESH_MAX_POLLS = tostring(var.refresh_max_polls)
    },
    var.lambda_aws_endpoint_url == null ? {} : { TR_AWS_ENDPOINT_URL = var.lambda_aws_endpoint_url },
    var.tableau_base_url_override == null ? {} : { TR_TABLEAU_BASE_URL = var.tableau_base_url_override },
  )

  state_machine_name = "${var.name_prefix}-sync"
  rule_name          = "${var.name_prefix}-rotation-succeeded"
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
