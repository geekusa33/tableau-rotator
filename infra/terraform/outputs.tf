output "state_machine_arn" {
  description = "Step Functions state machine."
  value       = aws_sfn_state_machine.sync.arn
}

output "start_function_name" {
  description = "Invoke this for a manual start: {\"secret_arn\": \"...\"} (optionally version_id, attempt, only_connections)."
  value       = aws_lambda_function.start.function_name
}

output "notification_topic_arn" {
  description = "SNS topic for summaries and failures."
  value       = aws_sns_topic.notifications.arn
}

output "event_rule_name" {
  description = "EventBridge rule on RotationSucceeded."
  value       = aws_cloudwatch_event_rule.rotation_succeeded.name
}
