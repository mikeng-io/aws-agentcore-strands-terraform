data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  prefix     = "study-${var.run_id}"
  runtime    = "study_${replace(var.run_id, "-", "_")}"
  arn_prefix = "arn:${data.aws_partition.current.partition}"
  account    = data.aws_caller_identity.current.account_id
  log_groups = "${local.arn_prefix}:logs:${var.region}:${local.account}:log-group:/aws/bedrock-agentcore/*"
}

resource "aws_ecr_repository" "study" {
  name                 = local.prefix
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values = [
        "${local.arn_prefix}:bedrock-agentcore:${var.region}:${local.account}:runtime/${local.runtime}_v1-*",
        "${local.arn_prefix}:bedrock-agentcore:${var.region}:${local.account}:runtime/${local.runtime}_v2-*",
      ]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = local.prefix
  assume_role_policy = data.aws_iam_policy_document.trust.json
}

data "aws_iam_policy_document" "execution" {
  statement {
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    actions   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.study.arn]
  }

  statement {
    actions   = ["logs:CreateLogGroup", "logs:DescribeLogStreams"]
    resources = [local.log_groups]
  }

  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_groups}:log-stream:*"]
  }

  statement {
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = ["arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-micro-v1:0"]
  }
}

resource "aws_iam_role_policy" "execution" {
  name   = "runtime-execution"
  role   = aws_iam_role.execution.name
  policy = data.aws_iam_policy_document.execution.json
}
