# Running on AWS Bedrock in production

The agent stays in Azure (Container Apps, Managed Identity, Automation) and
only the reasoning model moves to AWS Bedrock. No AWS access key exists
anywhere:

```
Container App ── Managed Identity ── Entra token (aud = api://AzureADTokenExchange)
      │
      └─► AWS STS AssumeRoleWithWebIdentity ─► IAM role ─► bedrock:InvokeModel
          (1-hour session, refreshed automatically)
```

The IAM role trusts **only** the agent's Managed Identity (token `sub` = its
object id) and can invoke **only** the models you list.

## Prerequisites

- The Bedrock model is enabled in **Model access** for your AWS account and region.
- The container image is built with `pip install ".[azure,aws]"` (adds `boto3`).
- Terraform >= 1.9.

## Deploy

1. **Azure, first pass** with `aws_role_arn = ""` (creates the Managed Identity). Until
   step 3 the model calls fail and the agent runs on its deterministic rules.
   ```sh
   cd infra/terraform && terraform apply
   terraform output tenant_id
   terraform output agent_identity_principal_id
   ```
2. **AWS** (OIDC provider + IAM role). Run with AWS admin credentials:
   ```sh
   cd infra/terraform-aws
   cp terraform.tfvars.example terraform.tfvars   # fill tenant, principal id, model ARNs
   terraform init && terraform apply
   terraform output role_arn
   ```
   AWS allows one OIDC provider per issuer URL. If `https://sts.windows.net/<tenant>/`
   is already registered in the account, set `existing_oidc_provider_arn`.
3. **Azure, second pass.** Point the app at the role in `infra/terraform/terraform.tfvars`:
   ```hcl
   environment      = "prod"
   bedrock_model_id = "us.anthropic.claude-..."
   aws_region       = "us-east-1"
   aws_role_arn     = "<role_arn from step 2>"
   ```
   ```sh
   terraform apply
   ```

## Verify

- `GET /api/health` reports `"llm": "bedrock"` and `"llm_auth_mode": "azure_federation"`.
- Logs show `llm_client_selected client=bedrock`, then `aws_federated_session_issued`
  and `llm_invoked` on the first incident.
- With `APP_ENV=prod` the app **refuses to start** if Bedrock is selected but
  `BEDROCK_MODEL_ID` is missing, rather than silently answering with the mock.

## Troubleshooting

| Error | Cause |
|---|---|
| `InvalidIdentityToken` / `Incorrect token audience` | The token `aud` doesn't match the OIDC provider client id. Decode a token (`az account get-access-token --resource api://AzureADTokenExchange` from the identity) and set `federation_audience` / `aws_federation_audience` to its `aud` value in **both** Terraform folders. |
| `AccessDenied ... AssumeRoleWithWebIdentity` | `sub` mismatch: `agent_identity_principal_id` must be the identity's **object (principal) id**, not its client id. |
| `AccessDeniedException ... bedrock:InvokeModel` | The model or inference-profile ARN isn't in `bedrock_resource_arns`. Inference profiles need the profile ARN **and** the foundation-model ARN in each routed region. |
| `ValidationException ... model access` | Enable the model under Bedrock **Model access**. |
