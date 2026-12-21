resource "aws_cloudwatch_log_group" "fn" {
  for_each          = merge(local.workflow_functions, { start = "" })
  name              = "/aws/lambda/${var.name_prefix}-${replace(each.key, "_", "-")}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "workflow" {
  for_each = local.workflow_functions

  function_name    = "${var.name_prefix}-${replace(each.key, "_", "-")}"
  description      = "tableau-rotator ${each.key}"
  role             = local.function_role[each.key] == "worker" ? aws_iam_role.worker.arn : aws_iam_role.summarize.arn
  handler          = each.value
  runtime          = var.lambda_runtime
  architectures    = [var.lambda_architecture]
  filename         = var.lambda_package_path
  source_code_hash = filebase64sha256(var.lambda_package_path)
  timeout          = var.lambda_timeout_seconds
  memory_size      = 256

  environment {
    variables = local.common_env
  }

  depends_on = [aws_cloudwatch_log_group.fn]
}

resource "aws_lambda_function" "start" {
  function_name    = "${var.name_prefix}-start"
  description      = "tableau-rotator: EventBridge target / manual entry; starts one execution per secret version"
  role             = aws_iam_role.start.arn
  handler          = "tableau_rotator.serverless.handlers.start_handler"
  runtime          = var.lambda_runtime
  architectures    = [var.lambda_architecture]
  filename         = var.lambda_package_path
  source_code_hash = filebase64sha256(var.lambda_package_path)
  timeout          = 30
  memory_size      = 128

  environment {
    variables = merge(local.common_env, { TR_STATE_MACHINE_ARN = aws_sfn_state_machine.sync.arn })
  }

  depends_on = [aws_cloudwatch_log_group.fn]
}
