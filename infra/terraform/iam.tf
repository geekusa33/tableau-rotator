# Least privilege: three function roles and one state machine role.
#   start      DescribeSecret on the mapped secrets; Start/DescribeExecution on this state machine only.
#   worker     DescribeSecret + GetSecretValue on the mapped secrets and the Tableau PAT secrets only.
#   summarize  logs only.
#   sfn        InvokeFunction on the six workflow functions; Publish on the one topic; log delivery.

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

locals {
  log_group_arns = [for g in aws_cloudwatch_log_group.fn : "${g.arn}:*"]
}

data "aws_iam_policy_document" "logs" {
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = local.log_group_arns
  }
}

# --- start -------------------------------------------------------------------
resource "aws_iam_role" "start" {
  name               = "${var.name_prefix}-start"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "start" {
  source_policy_documents = [data.aws_iam_policy_document.logs.json]

  statement {
    sid       = "DescribeMappedSecrets"
    actions   = ["secretsmanager:DescribeSecret"]
    resources = local.secret_arns
  }
  statement {
    sid       = "StartThisStateMachine"
    actions   = ["states:StartExecution"]
    resources = [aws_sfn_state_machine.sync.arn]
  }
  statement {
    sid     = "CheckForDuplicateExecution"
    actions = ["states:DescribeExecution"]
    resources = [
      "arn:${data.aws_partition.current.partition}:states:${var.aws_region}:${data.aws_caller_identity.current.account_id}:execution:${local.state_machine_name}:*"
    ]
  }
}

resource "aws_iam_role_policy" "start" {
  name   = "start"
  role   = aws_iam_role.start.id
  policy = data.aws_iam_policy_document.start.json
}

# --- worker ------------------------------------------------------------------
resource "aws_iam_role" "worker" {
  name               = "${var.name_prefix}-worker"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "worker" {
  source_policy_documents = [data.aws_iam_policy_document.logs.json]

  statement {
    sid       = "ReadMappedSecretsAndPats"
    actions   = ["secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue"]
    resources = distinct(concat(local.secret_arns, local.pat_secret_arns))
  }

  dynamic "statement" {
    for_each = length(var.kms_key_arns) > 0 ? [1] : []
    content {
      sid       = "DecryptViaSecretsManagerOnly"
      actions   = ["kms:Decrypt"]
      resources = var.kms_key_arns
      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = ["secretsmanager.${var.aws_region}.amazonaws.com"]
      }
    }
  }
}

resource "aws_iam_role_policy" "worker" {
  name   = "worker"
  role   = aws_iam_role.worker.id
  policy = data.aws_iam_policy_document.worker.json
}

# --- summarize ---------------------------------------------------------------
resource "aws_iam_role" "summarize" {
  name               = "${var.name_prefix}-summarize"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy" "summarize" {
  name   = "logs"
  role   = aws_iam_role.summarize.id
  policy = data.aws_iam_policy_document.logs.json
}

# --- state machine -----------------------------------------------------------
data "aws_iam_policy_document" "sfn_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "sfn" {
  name               = "${var.name_prefix}-sfn"
  assume_role_policy = data.aws_iam_policy_document.sfn_assume.json
}

data "aws_iam_policy_document" "sfn" {
  statement {
    sid       = "InvokeWorkflowFunctions"
    actions   = ["lambda:InvokeFunction"]
    resources = [for f in aws_lambda_function.workflow : f.arn]
  }
  statement {
    sid       = "PublishNotifications"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.notifications.arn]
  }
  dynamic "statement" {
    for_each = var.sns_kms_key_id == "alias/aws/sns" ? [] : [1]
    content {
      sid       = "EncryptForTopic"
      actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
      resources = [var.sns_kms_key_id]
    }
  }
  # Step Functions log delivery requires these on "*" (AWS documented requirement).
  statement {
    sid = "LogDelivery"
    actions = [
      "logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery",
      "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "sfn" {
  name   = "sfn"
  role   = aws_iam_role.sfn.id
  policy = data.aws_iam_policy_document.sfn.json
}
