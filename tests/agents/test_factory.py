"""Tests for building configured review agents."""

from __future__ import annotations

import pytest

from agents.factory import (
    MissingModelAPIKeyError,
    MissingModelBaseURLError,
    build_llm_client,
    build_review_agents,
)
from agents.llm import (
    AnthropicClient,
    GeminiClient,
    LiteLLMClient,
    OllamaClient,
    OpenAIClient,
    OpenAICompatibleClient,
    VLLMClient,
)
from configs.schema import ModelSettings, ReviewSettings
from configs.settings import Settings


def test_build_llm_client_returns_ollama_contract_client() -> None:
    client = build_llm_client(ModelSettings(provider="ollama", model_name="qwen2.5-coder:7b"))

    assert isinstance(client, OllamaClient)
    assert client.provider_name == "ollama"
    assert client.model_name == "qwen2.5-coder:7b"


def test_build_llm_client_returns_openai_contract_client() -> None:
    client = build_llm_client(
        ModelSettings(provider="openai", model_name="gpt-4.1-mini"),
        api_key="sk-test",
    )

    assert isinstance(client, OpenAIClient)
    assert client.provider_name == "openai"
    assert client.model_name == "gpt-4.1-mini"


def test_build_llm_client_returns_openai_compatible_contract_client() -> None:
    client = build_llm_client(
        ModelSettings(
            provider="openai-compatible",
            model_name="openai/gpt-oss-20b",
            base_url="http://localhost:8000/v1",
            api_key_env="OPENAI_COMPATIBLE_API_KEY",
        ),
        api_key="local-key",
    )

    assert isinstance(client, OpenAICompatibleClient)
    assert client.provider_name == "openai-compatible"
    assert client.model_name == "openai/gpt-oss-20b"


def test_build_llm_client_preserves_custom_provider_name() -> None:
    client = build_llm_client(
        ModelSettings(
            provider="openrouter",
            model_name="openai/gpt-oss-20b",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
        ),
        api_key="openrouter-key",
    )

    assert isinstance(client, OpenAICompatibleClient)
    assert client.provider_name == "openrouter"
    assert client.model_name == "openai/gpt-oss-20b"


def test_build_llm_client_requires_openai_api_key() -> None:
    model = ModelSettings(
        provider="openai", model_name="gpt-4.1-mini", api_key_env="OPENAI_API_KEY"
    )

    with pytest.raises(MissingModelAPIKeyError, match="OPENAI_API_KEY") as exc:
        build_llm_client(model)

    assert "sk-" not in str(exc.value)


def test_build_llm_client_requires_compatible_base_url() -> None:
    model = ModelSettings.model_construct(
        provider="openrouter",
        model_name="openai/gpt-oss-20b",
        api_key_env="OPENROUTER_API_KEY",
    )

    with pytest.raises(MissingModelBaseURLError, match=r"model\.base_url"):
        build_llm_client(model, api_key="openrouter-key")


def test_build_llm_client_requires_compatible_api_key() -> None:
    model = ModelSettings(
        provider="openrouter",
        model_name="openai/gpt-oss-20b",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
    )

    with pytest.raises(MissingModelAPIKeyError, match="OPENROUTER_API_KEY") as exc:
        build_llm_client(model)

    assert "openrouter-key" not in str(exc.value)


def test_build_review_agents_honors_enabled_agents_and_model_name() -> None:
    settings = Settings(
        review=ReviewSettings(
            security=True,
            performance=False,
            architecture=False,
            bug=False,
            test_coverage=False,
        ),
        model=ModelSettings(provider="ollama", model_name="openrabbit-reviewer-v1"),
    )

    agents = build_review_agents(settings)

    assert [agent.name for agent in agents] == ["security"]
    assert agents[0]._client.model_name == "openrabbit-reviewer-v1"


def test_build_review_agents_reuses_one_model_client_for_enabled_agents() -> None:
    settings = Settings(
        review=ReviewSettings(
            security=True,
            performance=True,
            architecture=True,
            bug=False,
            test_coverage=False,
        ),
        model=ModelSettings(provider="ollama", model_name="openrabbit-reviewer-v1"),
    )

    agents = build_review_agents(settings)

    assert len({id(agent._client) for agent in agents}) == 1
    assert {agent._client.provider_name for agent in agents} == {"ollama"}


def test_build_review_agents_wires_openai_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    settings = Settings(
        review=ReviewSettings(
            security=True,
            performance=False,
            architecture=False,
            bug=False,
            test_coverage=False,
        ),
        model=ModelSettings(provider="openai", model_name="gpt-4.1-mini"),
    )

    agents = build_review_agents(settings)

    assert [agent.name for agent in agents] == ["security"]
    assert agents[0]._client.provider_name == "openai"
    assert agents[0]._client.model_name == "gpt-4.1-mini"


def test_build_review_agents_resolves_openai_key_from_env_mapping() -> None:
    settings = Settings(
        review=ReviewSettings(
            security=True,
            performance=False,
            architecture=False,
            bug=False,
            test_coverage=False,
        ),
        model=ModelSettings(provider="openai", model_name="gpt-4.1-mini"),
    )

    agents = build_review_agents(settings, env={"OPENAI_API_KEY": "sk-test"})

    assert [agent.name for agent in agents] == ["security"]
    assert agents[0]._client.provider_name == "openai"


def test_build_review_agents_wires_openai_compatible_provider() -> None:
    settings = Settings(
        review=ReviewSettings(
            security=True,
            performance=False,
            architecture=False,
            bug=False,
            test_coverage=False,
        ),
        model=ModelSettings(
            provider="openai-compatible",
            model_name="openai/gpt-oss-20b",
            base_url="http://localhost:8000/v1",
            api_key_env="OPENAI_COMPATIBLE_API_KEY",
        ),
    )

    agents = build_review_agents(settings, env={"OPENAI_COMPATIBLE_API_KEY": "local-key"})

    assert [agent.name for agent in agents] == ["security"]
    assert agents[0]._client.provider_name == "openai-compatible"
    assert agents[0]._client.model_name == "openai/gpt-oss-20b"


def test_build_review_agents_wires_custom_openai_compatible_provider() -> None:
    settings = Settings(
        review=ReviewSettings(
            security=True,
            performance=False,
            architecture=False,
            bug=False,
            test_coverage=False,
        ),
        model=ModelSettings(
            provider="openrouter",
            model_name="openai/gpt-oss-20b",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
        ),
    )

    agents = build_review_agents(settings, env={"OPENROUTER_API_KEY": "openrouter-key"})

    assert [agent.name for agent in agents] == ["security"]
    assert agents[0]._client.provider_name == "openrouter"
    assert agents[0]._client.model_name == "openai/gpt-oss-20b"


def test_build_llm_client_supports_anthropic_gemini_vllm_and_litellm() -> None:
    anthropic = build_llm_client(
        ModelSettings(
            provider="anthropic",
            model_name="claude-sonnet-4-5",
            api_key_env="ANTHROPIC_API_KEY",
        ),
        api_key="ant-key",
    )
    assert isinstance(anthropic, AnthropicClient)
    assert anthropic.provider_name == "anthropic"
    assert "ant-key" not in repr(anthropic)

    gemini = build_llm_client(
        ModelSettings(
            provider="gemini",
            model_name="gemini-2.5-pro",
            api_key_env="GEMINI_API_KEY",
        ),
        api_key="gem-key",
    )
    assert isinstance(gemini, GeminiClient)
    assert gemini.provider_name == "gemini"
    assert "gem-key" not in repr(gemini)

    vllm = build_llm_client(
        ModelSettings(provider="vllm", model_name="Qwen/Qwen2.5-Coder-7B-Instruct")
    )
    assert isinstance(vllm, VLLMClient)
    assert vllm.provider_name == "vllm"

    litellm = build_llm_client(ModelSettings(provider="litellm", model_name="gpt-4o-mini"))
    assert isinstance(litellm, LiteLLMClient)
    assert litellm.provider_name == "litellm"


@pytest.mark.asyncio
async def test_anthropic_and_gemini_clients_record_usage_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeResponse:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, payload: dict[str, object]) -> None:
            self._payload = payload

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> _FakeResponse:
            _ = (url, kwargs)
            return _FakeResponse(self._payload)

    monkeypatch.setattr(
        "agents.llm.httpx.AsyncClient",
        lambda **kwargs: _FakeAsyncClient(
            {
                "content": [{"type": "text", "text": '{"findings": []}'}],
                "usage": {"input_tokens": 120, "output_tokens": 18},
            }
        ),
    )
    ant = AnthropicClient(api_key="ant-key", model="claude-sonnet-4-5")
    assert await ant.generate("review diff") == '{"findings": []}'
    assert ant.last_usage is not None
    assert ant.last_usage.input_tokens == 120
    assert ant.last_usage.output_tokens == 18
    assert ant.last_usage.total_tokens == 138

    monkeypatch.setattr(
        "agents.llm.httpx.AsyncClient",
        lambda **kwargs: _FakeAsyncClient(
            {
                "candidates": [{"content": {"parts": [{"text": '{"findings": []}'}]}}],
                "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 12},
            }
        ),
    )
    gem = GeminiClient(api_key="gem-key", model="gemini-2.5-pro")
    assert await gem.generate("review diff") == '{"findings": []}'
    assert gem.last_usage is not None
    assert gem.last_usage.input_tokens == 90
    assert gem.last_usage.output_tokens == 12
    assert gem.last_usage.total_tokens == 102
