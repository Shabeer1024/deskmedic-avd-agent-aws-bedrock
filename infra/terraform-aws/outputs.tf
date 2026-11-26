output "role_arn" {
  description = "Set as aws_role_arn in ../terraform."
  value       = aws_iam_role.bedrock.arn
}

output "oidc_provider_arn" {
  value = local.oidc_provider_arn
}
