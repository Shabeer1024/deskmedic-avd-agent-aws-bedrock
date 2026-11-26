"""LLM abstraction - the reasoning layer, served by AWS Bedrock.

Providers (selected with LLM_PROVIDER): AWS Bedrock (default) or the
deterministic mock.

Hard boundaries (spec section 2):

* The model NEVER receives Azure or AWS credentials and NEVER calls Azure.
* The model NEVER returns executable text that we run. It returns structured
  JSON whose every identifier is checked against a closed set the backend
  supplied in the same call. An unknown id is discarded, not "best-effort
  matched".
* Untrusted content (event messages, log rows, the engineer's own free text)
  reaches the model only inside fenced UNTRUSTED_DATA blocks.
* Every call is audited with token counts and latency; prompts are logged with
  secret-shaped fields redacted.

`MockLlmClient` implements the same contract deterministically so the whole
application - including the tests - runs with no Bedrock access.
"""

from __future__ import annotations

import asyncio
import json
import time
from abc import ABC, abstractmethod
from typing import Any

from ..config import LlmProvider, Settings
from ..logging_config import get_logger
from ..models import Confidence

logger = get_logger(__name__)

MAX_OUTPUT_TOKENS = 1200
REQUEST_TIMEOUT_S = 45
MAX_RETRIES = 2


class LlmUnavailable(RuntimeError):
    """The reasoning layer could not be reached. The agent degrades to rules."""


class LlmResponse:
    def __init__(
        self, data: dict[str, Any], *, model: str, latency_ms: int, tokens: dict[str, int]
    ) -> None:
        self.data = data
        self.model = model
        self.latency_ms = latency_ms
        self.tokens = tokens


class ILlmClient(ABC):
    """Structured-output contract. There is no free-text completion method by
    design: everything the model returns is a validated JSON object."""

    name: str = "abstract"

    @abstractmethod
    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_content: str,
        schema_hint: dict[str, Any],
        purpose: str,
    ) -> LlmResponse: ...


class BedrockClient(ILlmClient):
    """AWS Bedrock via the model-agnostic Converse API.

    Works with any Bedrock chat model (Anthropic Claude, Amazon Nova, Meta Llama,
    Mistral, ...). Bedrock has no universal "JSON mode", so the JSON shape is
    requested in the prompt and the reply is parsed defensively; anything that
    is not a JSON object raises LlmUnavailable and the agent falls back to rules.

    Credentials come from the standard AWS chain (env vars, AWS_PROFILE / SSO,
    or the IAM role of the host). No key is read from settings.
    """

    name = "bedrock"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None

    def _build_client(self) -> Any:
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise LlmUnavailable("boto3 is not installed; pip install '.[aws]'") from exc

        if self._settings.aws_role_arn:
            session = _federated_aws_session(self._settings)
        else:
            session = boto3.Session(
                profile_name=self._settings.aws_profile or None,
                region_name=self._settings.aws_region,
            )
        return session.client(
            "bedrock-runtime",
            region_name=self._settings.aws_region,
            config=Config(
                read_timeout=REQUEST_TIMEOUT_S,
                connect_timeout=10,
                retries={"max_attempts": MAX_RETRIES + 1, "mode": "standard"},
            ),
        )

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._build_client()
        return self._client

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_content: str,
        schema_hint: dict[str, Any],
        purpose: str,
    ) -> LlmResponse:
        model_id = self._settings.bedrock_model_id
        started = time.perf_counter()
        request = {
            "modelId": model_id,
            "system": [
                {
                    "text": (
                        f"{system_prompt}\n\n"
                        "Reply with ONE JSON object only: no prose, no markdown fences."
                    )
                }
            ],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "text": (
                                f"{user_content}\n\n"
                                "Respond with a single JSON object matching this shape:\n"
                                f"{json.dumps(schema_hint, indent=2)}"
                            )
                        }
                    ],
                }
            ],
            # Deterministic: the same evidence should produce the same answer.
            "inferenceConfig": {"temperature": 0, "maxTokens": MAX_OUTPUT_TOKENS},
        }
        try:
            # boto3 is synchronous; keep the event loop free.
            response = await asyncio.to_thread(lambda: self.client.converse(**request))
        except LlmUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - the agent must degrade, not crash
            logger.warning("llm_call_failed", purpose=purpose, error=str(exc))
            raise LlmUnavailable(str(exc)) from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        blocks = response.get("output", {}).get("message", {}).get("content", []) or []
        raw = "".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
        data = _parse_json_object(raw)
        if data is None:
            logger.warning("llm_invalid_json", purpose=purpose, length=len(raw))
            raise LlmUnavailable("model did not return valid JSON")

        usage = response.get("usage", {}) or {}
        tokens = {
            "prompt": int(usage.get("inputTokens", 0) or 0),
            "completion": int(usage.get("outputTokens", 0) or 0),
        }
        logger.info(
            "llm_invoked",
            purpose=purpose,
            model=model_id,
            latency_ms=latency_ms,
            prompt_tokens=tokens["prompt"],
            completion_tokens=tokens["completion"],
        )
        return LlmResponse(data, model=model_id, latency_ms=latency_ms, tokens=tokens)


FEDERATED_SESSION_SECONDS = 3600


def _federated_aws_session(settings: Settings) -> Any:
    """A boto3 session whose credentials come from the Azure Managed Identity.

    Flow (no AWS secret anywhere):
      Managed Identity --Entra token (aud = AWS_FEDERATION_AUDIENCE)-->
      AWS STS AssumeRoleWithWebIdentity(AWS_ROLE_ARN) --> 1h session.
    botocore refreshes the session automatically before it expires.
    """
    import boto3
    from azure.identity import DefaultAzureCredential
    from botocore import UNSIGNED
    from botocore.config import Config
    from botocore.credentials import RefreshableCredentials
    from botocore.session import get_session

    azure_credential = DefaultAzureCredential(exclude_interactive_browser_credential=True)
    scope = f"{settings.aws_federation_audience.rstrip('/')}/.default"
    # AssumeRoleWithWebIdentity is authenticated by the token itself, not SigV4.
    sts = boto3.client(
        "sts", region_name=settings.aws_region, config=Config(signature_version=UNSIGNED)
    )

    def fetch() -> dict[str, str]:
        token = azure_credential.get_token(scope).token
        creds = sts.assume_role_with_web_identity(
            RoleArn=settings.aws_role_arn,
            RoleSessionName=f"avd-ai-agent-{settings.app_env}"[:64],
            WebIdentityToken=token,
            DurationSeconds=FEDERATED_SESSION_SECONDS,
        )["Credentials"]
        logger.info("aws_federated_session_issued", expires=creds["Expiration"].isoformat())
        return {
            "access_key": creds["AccessKeyId"],
            "secret_key": creds["SecretAccessKey"],
            "token": creds["SessionToken"],
            "expiry_time": creds["Expiration"].isoformat(),
        }

    botocore_session = get_session()
    botocore_session._credentials = RefreshableCredentials.create_from_metadata(
        metadata=fetch(),
        refresh_using=fetch,
        method="assume-role-with-web-identity",
    )
    return boto3.Session(botocore_session=botocore_session, region_name=settings.aws_region)


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    """Parse a JSON object from a model reply, tolerating ```json fences or a
    short preamble. Returns None unless the result is a JSON object."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


class MockLlmClient(ILlmClient):
    """Deterministic stand-in.

    It reproduces the *shape* of a good model response from the structured
    evidence the backend already computed, so the orchestration, validation and
    fallback paths are all exercised without Bedrock access. It never
    invents a root cause id or an action id that was not offered to it.
    """

    name = "mock"

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_content: str,
        schema_hint: dict[str, Any],
        purpose: str,
    ) -> LlmResponse:
        started = time.perf_counter()
        payload = _extract_payload(user_content)
        if purpose == "classify_incident":
            data = _mock_classify(payload)
        elif purpose == "rank_root_causes":
            data = _mock_rank(payload)
        elif purpose == "summarise_diagnosis":
            data = _mock_summary(payload)
        else:
            data = {}
        latency_ms = int((time.perf_counter() - started) * 1000)
        logger.info("llm_invoked", purpose=purpose, model="mock", latency_ms=latency_ms)
        return LlmResponse(
            data, model="mock", latency_ms=latency_ms, tokens={"prompt": 0, "completion": 0}
        )


def _extract_payload(user_content: str) -> dict[str, Any]:
    """The backend embeds a JSON payload block in every prompt; parse it back."""
    start = user_content.find("<<<PAYLOAD")
    end = user_content.find("PAYLOAD>>>")
    if start == -1 or end == -1:
        return {}
    body = user_content[user_content.find("\n", start) + 1 : end].strip()
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {}


_SCENARIO_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("health_check", ("health check", "healthcheck", "check everything")),
    ("thin_client", ("thin client", "thinos", "wyse", "igel")),
    ("sso_authentication", ("sso ", " sso", "single sign", "password prompt", "mfa", "conditional access")),
    ("client_side", ("windows app", "remote desktop client", "msrdc", "subscribe", "web client")),
    ("slow_logon", ("slow logon", "slow login", "logon takes", "login takes")),
    ("session_disconnects", ("keeps disconnecting", "disconnects", "session drops", "kicked out")),
    ("scaling_plan", ("scaling plan", "autoscale", "not starting", "not stopping")),
    ("profile_disk_full", ("disk full", "profile full", "out of space", "vhdx full")),
    ("domain_trust", ("trust relationship", "secure channel", "domain trust")),
    ("remoteapp", ("remoteapp", "remote app", "app not launching")),
    ("app_attach", ("app attach", "msix")),
    ("teams_optimization", ("teams", "webrtc", "camera")),
    ("device_redirection", ("redirection", "printer", "clipboard", "usb")),
    ("performance", ("high cpu", "high memory", "sluggish", "laggy", "freezing")),
    ("network_endpoints", ("required url", "proxy", "firewall", "private dns", "private link")),
    ("black_screen", ("black screen", "blank screen", "stuck at welcome", "explorer", "appreadiness")),
    ("stuck_session", ("stuck session", "session is stuck", "clear the session", "clear session",
                       "reset the session", "orphaned session", "disconnected session", "reconnect",
                       "logoff")),
    ("host_not_registering", ("not registering", "not registered", "registration token", "re-register")),
    ("pending_reboot", ("pending reboot", "reboot pending", "restart pending", "windows update", "patching")),
    ("time_sync",
     ("clock skew", "clock is wrong", "time sync", "time skew", "w32time", "kerberos", "time drift")),
    ("fslogix_temp_profile", ("temp profile", "temporary profile", "fslogix", "profile not load")),
    ("storage_connectivity", ("azure files", "storage", "smb", "share", "file share")),
    (
        "user_cannot_connect",
        ("cannot connect", "can't connect", "unable to connect", "no resources", "login fail"),
    ),
    ("avd_agent_unhealthy", ("agent", "unhealthy", "needs assistance", "rdagent")),
    ("session_host_unavailable", ("unavailable", "session host", "host down", "not available", "offline")),
)


def _mock_classify(payload: dict[str, Any]) -> dict[str, Any]:
    text = str(payload.get("description", "")).lower()
    for scenario, keywords in _SCENARIO_KEYWORDS:
        if any(k in text for k in keywords):
            return {
                "scenario": scenario,
                "confidence": "medium",
                "reasoning": f"The description matches known indicators for {scenario}.",
            }
    return {
        "scenario": "unknown",
        "confidence": "low",
        "reasoning": (
            "The description does not match a known MVP scenario; "
            "running the broad triage playbook."
        ),
    }


def _mock_rank(payload: dict[str, Any]) -> dict[str, Any]:
    """Rank the candidates the backend already scored from evidence."""
    candidates = payload.get("candidates", [])
    if not candidates:
        return {
            "ranked": [],
            "confidence": Confidence.INSUFFICIENT.value,
            "reasoning": "No candidate root cause is supported by the collected evidence.",
            "missing_evidence": payload.get("missing_evidence", []),
        }
    ordered = sorted(candidates, key=lambda c: c.get("score", 0), reverse=True)
    top = ordered[0]
    return {
        "ranked": [
            {
                "id": c["id"],
                "score": c.get("score", 0),
                "confidence": c.get("confidence", "medium"),
                "why": c.get("supporting_facts", [])[:3],
            }
            for c in ordered
        ],
        "confidence": top.get("confidence", "medium"),
        "reasoning": (
            f"{top.get('title')} is the best-supported explanation: "
            + "; ".join(top.get("supporting_facts", [])[:3])
        ),
        "missing_evidence": payload.get("missing_evidence", []),
    }


def _mock_summary(payload: dict[str, Any]) -> dict[str, Any]:
    root = payload.get("root_cause") or {}
    facts = root.get("supporting_facts", [])
    return {
        "summary": root.get("description", "No root cause determined."),
        "engineer_notes": facts[:4],
        "next_steps": payload.get("next_steps", []),
    }


def build_llm_client(settings: Settings) -> ILlmClient:
    provider = settings.llm_provider
    if provider is LlmProvider.BEDROCK and settings.llm_configured:
        logger.info("llm_client_selected", client="bedrock", model=settings.bedrock_model_id)
        return BedrockClient(settings)
    if provider is LlmProvider.BEDROCK and settings.is_production:
        # In production a silent fallback to the mock would put canned
        # reasoning in front of engineers. Fail the deployment instead.
        raise RuntimeError("LLM_PROVIDER=bedrock but BEDROCK_MODEL_ID is not set (APP_ENV=prod)")
    reason = "LLM_PROVIDER=mock" if provider is LlmProvider.MOCK else "BEDROCK_MODEL_ID not set"
    logger.info("llm_client_selected", client="mock", reason=reason)
    return MockLlmClient()
