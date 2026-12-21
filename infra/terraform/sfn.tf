resource "aws_cloudwatch_log_group" "sfn" {
  name              = "/aws/vendedlogs/states/${local.state_machine_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_sfn_state_machine" "sync" {
  name     = local.state_machine_name
  type     = "STANDARD"
  role_arn = aws_iam_role.sfn.arn

  definition = templatefile("${path.module}/../../statemachine/rotation_sync.asl.json.tftpl", {
    resolve_version_arn    = aws_lambda_function.workflow["resolve_version"].arn
    load_targets_arn       = aws_lambda_function.workflow["load_targets"].arn
    update_connection_arn  = aws_lambda_function.workflow["update_connection"].arn
    summarize_arn          = aws_lambda_function.workflow["summarize"].arn
    start_refresh_arn      = aws_lambda_function.workflow["start_refresh"].arn
    poll_refresh_arn       = aws_lambda_function.workflow["poll_refresh"].arn
    topic_arn              = aws_sns_topic.notifications.arn
    max_concurrency        = var.max_concurrency
    retry_interval_seconds = var.retry_interval_seconds
    retry_max_attempts     = var.retry_max_attempts
    refresh_poll_seconds   = var.refresh_poll_seconds
    refresh_max_polls      = var.refresh_max_polls
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.sfn.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }
}
