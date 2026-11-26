# ---------------------------------------------------------------------------
# AVD AI Agent - AWS side for LLM_PROVIDER=bedrock
#
# Lets the agent's Azure Managed Identity call Bedrock with NO AWS keys:
#
#   Managed Identity --Entra token--> AWS STS AssumeRoleWithWebIdentity
#                                       --> this role --> bedrock:InvokeModel
#
# Only that one identity (matched on the token's `sub` = its object id) can
# assume the role, and the role can only invoke the listed models.
# Apply after ../terraform has created the Managed Identity.
# ---------------------------------------------------------------------------

terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source = "hashicorp/aws"
      # thumbprint_list is optional from 5.81 (AWS trusts the issuer's CA).
      version = ">= 5.81"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

locals {
  # Managed Identity tokens are v1 Entra tokens issued by sts.windows.net.
  issuer_host = "sts.windows.net/${var.azure_tenant_id}/"
}

resource "aws_iam_openid_connect_provider" "entra" {
  count          = var.existing_oidc_provider_arn == "" ? 1 : 0
  url            = "https://${local.issuer_host}"
  client_id_list = [var.federation_audience]
  tags           = var.tags
}

locals {
  oidc_provider_arn = (
    var.existing_oidc_provider_arn != ""
    ? var.existing_oidc_provider_arn
    : aws_iam_openid_connect_provider.entra[0].arn
  )
}

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${local.issuer_host}:aud"
      values   = [var.federation_audience]
    }

    # Only the agent's Managed Identity - not any token from the tenant.
    condition {
      test     = "StringEquals"
      variable = "${local.issuer_host}:sub"
      values   = [var.agent_identity_principal_id]
    }
  }
}

resource "aws_iam_role" "bedrock" {
  name                 = "avd-ai-agent-bedrock-${var.environment}"
  description          = "Assumed by the AVD AI agent's Azure Managed Identity to call Bedrock."
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = 3600
  tags                 = var.tags
}

data "aws_iam_policy_document" "invoke" {
  statement {
    sid = "InvokeApprovedModels"
    # Converse is authorised by bedrock:InvokeModel.
    actions   = ["bedrock:InvokeModel"]
    resources = var.bedrock_resource_arns
  }
}

resource "aws_iam_role_policy" "invoke" {
  name   = "bedrock-invoke"
  role   = aws_iam_role.bedrock.id
  policy = data.aws_iam_policy_document.invoke.json
}
