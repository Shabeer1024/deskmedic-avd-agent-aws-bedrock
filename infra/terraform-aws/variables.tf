variable "environment" {
  type        = string
  description = "Environment name (dev, test, prod)."
  default     = "prod"
}

variable "aws_region" {
  type        = string
  description = "AWS region for Bedrock (same value as aws_region in ../terraform)."
  default     = "us-east-1"
}

variable "azure_tenant_id" {
  type        = string
  description = "Entra tenant id (output tenant_id of ../terraform)."
}

variable "agent_identity_principal_id" {
  type        = string
  description = "Object id of the agent's Managed Identity (output agent_identity_principal_id of ../terraform)."
}

variable "federation_audience" {
  type        = string
  description = "Token audience; must equal aws_federation_audience in ../terraform."
  default     = "api://AzureADTokenExchange"
}

variable "existing_oidc_provider_arn" {
  type        = string
  description = "Reuse an IAM OIDC provider for this tenant if one already exists (AWS allows one per URL)."
  default     = ""
}

variable "bedrock_resource_arns" {
  type        = list(string)
  description = <<-EOT
    Exactly what the agent may invoke. For a foundation model:
      arn:aws:bedrock:us-east-1::foundation-model/<model-id>
    For a cross-region inference profile (ids starting us./eu./apac.), list the
    profile AND the underlying model in every region it routes to:
      arn:aws:bedrock:us-east-1:<account>:inference-profile/<profile-id>
      arn:aws:bedrock:*::foundation-model/<model-id>
  EOT

  validation {
    condition     = length(var.bedrock_resource_arns) > 0
    error_message = "List at least one Bedrock model or inference profile ARN."
  }
}

variable "tags" {
  type    = map(string)
  default = { workload = "avd-ai-agent", managed_by = "terraform" }
}
