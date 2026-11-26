"""Provider selection (Bedrock / mock) and the Bedrock client,
exercised with a fake bedrock-runtime client so no AWS access is needed."""

from __future__ import annotations

import pytest
from app.agent.llm import (
    BedrockClient,
    LlmUnavailable,
    MockLlmClient,
    _parse_json_object,
    build_llm_client,
)
from app.config import LlmProvider, Settings


def _settings(**overrides) -> Settings:
    base = {
        "llm_provider": LlmProvider.BEDROCK,
        "bedrock_model_id": "",
        "aws_profile": "",
        "aws_role_arn": "",
        "app_env": "test",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


# ---- selection --------------------------------------------------------------


def test_default_provider_is_bedrock():
    assert Settings(_env_file=None).llm_provider is LlmProvider.BEDROCK


def test_bedrock_selected_when_model_set():
    s = _settings(bedrock_model_id="amazon.nova-pro-v1:0")
    assert isinstance(build_llm_client(s), BedrockClient)
    assert s.redacted()["llm"] == "bedrock"
    assert s.redacted()["llm_deployment"] == "amazon.nova-pro-v1:0"
    assert s.redacted()["llm_auth_mode"] == "aws_credential_chain"


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"llm_provider": LlmProvider.MOCK, "bedrock_model_id": "amazon.nova-pro-v1:0"},
    ],
)
def test_falls_back_to_mock(overrides):
    s = _settings(**overrides)
    assert isinstance(build_llm_client(s), MockLlmClient)
    assert s.redacted()["llm"] == "mock"


# ---- Bedrock client ---------------------------------------------------------


class _FakeRuntime:
    def __init__(self, reply: str | None = None, error: Exception | None = None) -> None:
        self.reply, self.error, self.calls = reply, error, []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": self.reply}]}},
            "usage": {"inputTokens": 120, "outputTokens": 30},
        }


def _bedrock(fake: _FakeRuntime) -> BedrockClient:
    client = BedrockClient(
        _settings(llm_provider=LlmProvider.BEDROCK, bedrock_model_id="test-model")
    )
    client._client = fake
    return client


async def test_bedrock_returns_parsed_json_and_usage():
    fake = _FakeRuntime('{"scenario": "slow_logon", "confidence": "high"}')
    resp = await _bedrock(fake).complete_json(
        system_prompt="sys", user_content="user", schema_hint={"scenario": "str"}, purpose="t"
    )
    assert resp.data == {"scenario": "slow_logon", "confidence": "high"}
    assert resp.model == "test-model"
    assert resp.tokens == {"prompt": 120, "completion": 30}
    call = fake.calls[0]
    assert call["modelId"] == "test-model"
    assert call["inferenceConfig"]["temperature"] == 0
    assert '"scenario"' in call["messages"][0]["content"][0]["text"]


async def test_bedrock_tolerates_markdown_fences():
    fake = _FakeRuntime('```json\n{"ok": true}\n```')
    resp = await _bedrock(fake).complete_json(
        system_prompt="s", user_content="u", schema_hint={}, purpose="t"
    )
    assert resp.data == {"ok": True}


async def test_bedrock_non_json_degrades():
    with pytest.raises(LlmUnavailable):
        await _bedrock(_FakeRuntime("I cannot help with that.")).complete_json(
            system_prompt="s", user_content="u", schema_hint={}, purpose="t"
        )


async def test_bedrock_api_error_degrades():
    with pytest.raises(LlmUnavailable):
        await _bedrock(_FakeRuntime(error=RuntimeError("AccessDenied"))).complete_json(
            system_prompt="s", user_content="u", schema_hint={}, purpose="t"
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('Here you go:\n{"a": 1}', {"a": 1}),
        ("[1, 2]", None),
        ("", None),
    ],
)
def test_parse_json_object(raw, expected):
    assert _parse_json_object(raw) == expected


# ---- production -------------------------------------------------------------


def test_production_refuses_silent_mock_fallback():
    with pytest.raises(RuntimeError, match="APP_ENV=prod"):
        build_llm_client(_settings(app_env="prod"))


def test_production_allows_explicit_mock():
    s = _settings(llm_provider=LlmProvider.MOCK, app_env="prod")
    assert isinstance(build_llm_client(s), MockLlmClient)


def test_production_bedrock_reports_federation():
    s = _settings(
        llm_provider=LlmProvider.BEDROCK,
        app_env="prod",
        bedrock_model_id="amazon.nova-pro-v1:0",
        aws_role_arn="arn:aws:iam::123456789012:role/r",
    )
    assert isinstance(build_llm_client(s), BedrockClient)
    assert s.redacted()["llm_auth_mode"] == "azure_federation"


def test_federated_session_exchanges_managed_identity_token(monkeypatch):
    import datetime as dt

    import azure.identity
    import boto3
    from app.agent import llm as llm_module

    scopes, sts_calls = [], []

    class FakeCredential:
        def __init__(self, **_):
            pass

        def get_token(self, scope):
            scopes.append(scope)
            return type("T", (), {"token": "entra-jwt"})()

    class FakeSts:
        def assume_role_with_web_identity(self, **kwargs):
            sts_calls.append(kwargs)
            return {
                "Credentials": {
                    "AccessKeyId": "ASIAEXAMPLE",
                    "SecretAccessKey": "secret",
                    "SessionToken": "session",
                    "Expiration": dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
                }
            }

    real_client = boto3.client
    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", FakeCredential)
    monkeypatch.setattr(
        boto3, "client", lambda svc, **kw: FakeSts() if svc == "sts" else real_client(svc, **kw)
    )

    s = _settings(
        llm_provider=LlmProvider.BEDROCK,
        bedrock_model_id="m",
        aws_region="eu-west-1",
        aws_role_arn="arn:aws:iam::123456789012:role/avd-ai-agent-bedrock-prod",
    )
    session = llm_module._federated_aws_session(s)
    frozen = session.get_credentials().get_frozen_credentials()

    assert scopes == ["api://AzureADTokenExchange/.default"]
    assert sts_calls[0]["RoleArn"] == s.aws_role_arn
    assert sts_calls[0]["WebIdentityToken"] == "entra-jwt"
    assert frozen.access_key == "ASIAEXAMPLE" and frozen.token == "session"
    assert session.region_name == "eu-west-1"
