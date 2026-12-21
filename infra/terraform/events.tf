# Secrets Manager reports a finished rotation as the CloudTrail event RotationSucceeded, which EventBridge
# receives on the default bus as "AWS Service Event via CloudTrail".
resource "aws_cloudwatch_event_rule" "rotation_succeeded" {
  name        = local.rule_name
  description = "tableau-rotator: start delivery when a mapped secret finishes rotating"
  event_pattern = templatefile("${path.module}/../../statemachine/rotation_event_pattern.json.tftpl", {
    secret_arns_json = jsonencode(local.secret_arns)
  })
}

resource "aws_cloudwatch_event_target" "start" {
  rule      = aws_cloudwatch_event_rule.rotation_succeeded.name
  target_id = "start"
  arn       = aws_lambda_function.start.arn

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 8
  }
}

resource "aws_lambda_permission" "events" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.start.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.rotation_succeeded.arn
}
