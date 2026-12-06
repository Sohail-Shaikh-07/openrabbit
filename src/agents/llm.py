"""Shared LLM utilities used by all OpenRabbit review agents.

Contains:
- LLMClient: async review-generation contract implemented by model providers
- LLMUsageRecord: structured token and latency telemetry for each model call
- OllamaClient, OpenAIClient, OpenAICompatibleClient, AnthropicClient,
  GeminiClient, VLLMClient, LiteLLMClient
- parse_findings: JSON -> Finding list parser (shared across agents)
- mean_confidence: aggregate confidence helper

The default provider is local-first. Hosted providers plug into the same
contract but are only used when explicitly configured.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from agents.models import Finding, Severity

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "http://localhost:11434"
_DEFAULT_MODEL = "qwen2.5-coder:7b"
_OPENAI_BASE_URL = "https://api.openai.com/v1"
_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
_VLLM_BASE_URL = "http://localhost:8000/v1"
_LITELLM_BASE_URL = "http://localhost:4000/v1"
_OPENAI_TIMEOUT = 120.0
_TIMEOUT = 300.0
_TIMEOUT_ENV = "OPENRABBIT_OLLAMA_TIMEOUT_SECONDS"

CONFIDENCE_THRESHOLD = 0.70

_SEVERITY_MAP: dict[str, Severity] = {
    "critical": Severity.critical,
    "high": Severity.high,
    "medium": Severity.medium,
    "low": Severity.low,
}

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(?P<body>\{.*?\})\s*```", re.DOTALL)


@dataclass(frozen=True)
class LLMUsageRecord:
    """Structured token and latency telemetry for a single LLM request."""

    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    latency_ms: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": round(self.latency_ms, 2),
        }


class _UsageTrackingMixin:
    """Tracks per-call token and latency telemetry across LLM adapters."""

    def _init_usage_tracking(self) -> None:
        self._usage_history: list[LLMUsageRecord] = []

    @property
    def usage_history(self) -> list[LLMUsageRecord]:
        return list(self._usage_history)

    @property
    def last_usage(self) -> LLMUsageRecord | None:
        return self._usage_history[-1] if self._usage_history else None

    def _record_usage(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: float,
    ) -> None:
        safe_in = max(0, int(input_tokens))
        safe_out = max(0, int(output_tokens))
        self._usage_history.append(
            LLMUsageRecord(
                provider=provider,
                model=model,
                input_tokens=safe_in,
                output_tokens=safe_out,
                total_tokens=safe_in + safe_out,
                latency_ms=max(0.0, float(latency_ms)),
            )
        )


class LLMClient(Protocol):
    """Small async contract every review model provider must implement."""

    @property
    def provider_name(self) -> str:
        """Provider identifier used in logs, diagnostics, and tests."""
        ...

    @property
    def model_name(self) -> str:
        """Configured model name sent to the provider."""
        ...

    async def generate(self, prompt: str) -> str:
        """Generate a raw response for a review prompt."""
        ...


class OllamaClient(_UsageTrackingMixin):
    """Async HTTP client for the Ollama /api/generate endpoint."""

    def __init__(
        self,
        base_url: str = _DEFAULT_BASE_URL,
        model: str = _DEFAULT_MODEL,
        timeout: float | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout = _resolve_timeout(timeout)
        self._init_usage_tracking()

    @property
    def provider_name(self) -> str:
        """Provider identifier for the local Ollama runtime."""
        return "ollama"

    @property
    def model_name(self) -> str:
        """Configured Ollama model name."""
        return self._model

    @property
    def timeout(self) -> float:
        """Request timeout in seconds."""
        return self._timeout

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider_name={self.provider_name!r}, "
            f"model_name={self.model_name!r})"
        )

    async def generate(self, prompt: str) -> str:
        """Send *prompt* to Ollama and return the raw response text."""
        url = f"{self._base_url}/api/generate"
        payload = {
            "model": self._model,
            "prompt": prompt,
            "format": "json",
            "stream": False,
        }
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            data = response.json()
        text = str(data.get("response", "")) if isinstance(data, dict) else ""
        in_tok = int(data.get("prompt_eval_count") or 0) if isinstance(data, dict) else 0
        out_tok = int(data.get("eval_count") or 0) if isinstance(data, dict) else 0
        self._record_usage(
            provider=self.provider_name,
            model=self._model,
            input_tokens=in_tok or _approx_tokens(prompt),
            output_tokens=out_tok or _approx_tokens(text),
            latency_ms=(time.monotonic() - started) * 1000.0,
        )
        return text


class OpenAIClient(_UsageTrackingMixin):
    """Async HTTP client for OpenAI-style Chat Completions APIs."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = _OPENAI_BASE_URL,
        provider_name: str = "openai",
        timeout: float = _OPENAI_TIMEOUT,
    ) -> None:
        if not api_key.strip():
            raise ValueError("OpenAI API key is required")
        if not model.strip():
            raise ValueError("OpenAI model name is required")
        normalized_base_url = base_url.strip().rstrip("/")
        if not normalized_base_url.startswith(("http://", "https://")):
            raise ValueError("OpenAI base URL must start with http:// or https://")
        self._api_key = api_key
        self._model = model
        self._base_url = normalized_base_url
        self._provider_name = provider_name
        self._timeout = timeout
        self._init_usage_tracking()

    @property
    def provider_name(self) -> str:
        """Provider identifier for diagnostics and tests."""
        return self._provider_name

    @property
    def model_name(self) -> str:
        """Configured OpenAI model name."""
        return self._model

    @property
    def timeout(self) -> float:
        """Request timeout in seconds."""
        return self._timeout

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider_name={self.provider_name!r}, "
            f"model_name={self.model_name!r})"
        )

    async def generate(self, prompt: str) -> str:
        """Send *prompt* to OpenAI and return the raw model text."""
        payload = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                }
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
        text = _extract_openai_content(data)
        usage = data.get("usage") if isinstance(data, dict) else None
        in_tok = int(usage.get("prompt_tokens") or 0) if isinstance(usage, dict) else 0
        out_tok = int(usage.get("completion_tokens") or 0) if isinstance(usage, dict) else 0
        self._record_usage(
            provider=self._provider_name,
            model=self._model,
            input_tokens=in_tok or _approx_tokens(prompt),
            output_tokens=out_tok or _approx_tokens(text),
            latency_ms=(time.monotonic() - started) * 1000.0,
        )
        return text


class OpenAICompatibleClient(OpenAIClient):
    """Client for OpenAI-compatible chat/completions endpoints."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        provider_name: str = "openai-compatible",
        timeout: float = _OPENAI_TIMEOUT,
    ) -> None:
        super().__init__(
            api_key=api_key,
            model=model,
            base_url=base_url,
            provider_name=provider_name,
            timeout=timeout,
        )


class VLLMClient(OpenAICompatibleClient):
    """Client for self-hosted vLLM OpenAI-compatible inference servers."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = _VLLM_BASE_URL,
        api_key: str | None = None,
        timeout: float = _OPENAI_TIMEOUT,
    ) -> None:
        super().__init__(
            api_key=(api_key or "vllm").strip() or "vllm",
            model=model,
            base_url=base_url,
            provider_name="vllm",
            timeout=timeout,
        )


class LiteLLMClient(OpenAICompatibleClient):
    """Client for LiteLLM proxy gateways exposing /v1/chat/completions."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = _LITELLM_BASE_URL,
        api_key: str | None = None,
        timeout: float = _OPENAI_TIMEOUT,
    ) -> None:
        super().__init__(
            api_key=(api_key or "litellm").strip() or "litellm",
            model=model,
            base_url=base_url,
            provider_name="litellm",
            timeout=timeout,
        )


class AnthropicClient(_UsageTrackingMixin):
    """Async HTTP client for Anthropic Messages API (``/v1/messages``)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = _ANTHROPIC_BASE_URL,
        timeout: float = _OPENAI_TIMEOUT,
        max_tokens: int = 4096,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Anthropic API key is required")
        if not model.strip():
            raise ValueError("Anthropic model name is required")
        normalized_base_url = base_url.strip().rstrip("/")
        if not normalized_base_url.startswith(("http://", "https://")):
            raise ValueError("Anthropic base URL must start with http:// or https://")
        self._api_key = api_key
        self._model = model
        self._base_url = normalized_base_url
        self._timeout = timeout
        self._max_tokens = max_tokens
        self._init_usage_tracking()

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return self._model

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider_name={self.provider_name!r}, "
            f"model_name={self.model_name!r})"
        )

    async def generate(self, prompt: str) -> str:
        payload = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"{self._base_url}/v1/messages",
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
        text = _extract_anthropic_content(data)
        usage = data.get("usage") if isinstance(data, dict) else None
        in_tok = int(usage.get("input_tokens") or 0) if isinstance(usage, dict) else 0
        out_tok = int(usage.get("output_tokens") or 0) if isinstance(usage, dict) else 0
        self._record_usage(
            provider=self.provider_name,
            model=self._model,
            input_tokens=in_tok or _approx_tokens(prompt),
            output_tokens=out_tok or _approx_tokens(text),
            latency_ms=(time.monotonic() - started) * 1000.0,
        )
        return text


class GeminiClient(_UsageTrackingMixin):
    """Async HTTP client for Google Gemini ``generateContent`` API."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = _GEMINI_BASE_URL,
        timeout: float = _OPENAI_TIMEOUT,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Gemini API key is required")
        if not model.strip():
            raise ValueError("Gemini model name is required")
        normalized_base_url = base_url.strip().rstrip("/")
        if not normalized_base_url.startswith(("http://", "https://")):
            raise ValueError("Gemini base URL must start with http:// or https://")
        self._api_key = api_key
        self._model = model
        self._base_url = normalized_base_url
        self._timeout = timeout
        self._init_usage_tracking()

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider_name={self.provider_name!r}, "
            f"model_name={self.model_name!r})"
        )

    async def generate(self, prompt: str) -> str:
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
            },
        }
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"{self._base_url}/v1beta/models/{self._model}:generateContent",
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
        text = _extract_gemini_content(data)
        usage = data.get("usageMetadata") if isinstance(data, dict) else None
        in_tok = int(usage.get("promptTokenCount") or 0) if isinstance(usage, dict) else 0
        out_tok = int(usage.get("candidatesTokenCount") or 0) if isinstance(usage, dict) else 0
        self._record_usage(
            provider=self.provider_name,
            model=self._model,
            input_tokens=in_tok or _approx_tokens(prompt),
            output_tokens=out_tok or _approx_tokens(text),
            latency_ms=(time.monotonic() - started) * 1000.0,
        )
        return text


# ---------------------------------------------------------------------------
# Shared parsing helpers
# ---------------------------------------------------------------------------


def parse_findings(raw: str, category: str) -> list[Finding]:
    """Parse an LLM JSON response into :class:`~agents.models.Finding` objects."""
    data = _load_json_object(raw)
    if data is None:
        logger.warning("LLM response was not valid JSON (category=%s)", category)
        return []

    results: list[Finding] = []
    raw_findings = data.get("findings", [])
    if not isinstance(raw_findings, list):
        return []

    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        try:
            confidence = float(item.get("confidence", 0.0))
            if confidence < CONFIDENCE_THRESHOLD:
                continue
            severity = _SEVERITY_MAP.get(str(item.get("severity", "low")).lower(), Severity.low)
            results.append(
                Finding(
                    severity=severity,
                    category=category,
                    file=str(item.get("file", "")),
                    line=int(item.get("line", 0)),
                    confidence=confidence,
                    title=str(item.get("title", "")),
                    reason=str(item.get("reason", "")),
                    suggestion=str(item.get("suggestion", "")),
                    fix=str(item.get("fix", "")),
                )
            )
        except (TypeError, ValueError):
            logger.warning("Skipping malformed finding: %s", item)

    return results


def _approx_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _load_json_object(raw: str) -> dict[str, object] | None:
    """Load a JSON object from raw model output, tolerating common wrappers."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        return data

    fenced = _JSON_FENCE_RE.search(raw.strip())
    if fenced:
        try:
            data = json.loads(fenced.group("body"))
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return data

    extracted = _extract_first_json_object(raw)
    if extracted is None:
        return None
    try:
        data = json.loads(extracted)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        return data
    return None


def _extract_openai_content(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    return str(message.get("content", "") or "")


def _extract_anthropic_content(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return ""
    parts = [
        str(block.get("text", ""))
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part)


def _extract_gemini_content(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0]
    if not isinstance(first, dict):
        return ""
    content = first.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        str(part.get("text", "")) for part in parts if isinstance(part, dict) and part.get("text")
    )


def _extract_first_json_object(raw: str) -> str | None:
    start = raw.find("{")
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for idx, char in enumerate(raw[start:], start=start):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return raw[start : idx + 1]
    return None


def mean_confidence(findings: list[Finding]) -> float:
    """Return the mean confidence of *findings*, or 0.0 when empty."""
    if not findings:
        return 0.0
    return sum(f.confidence for f in findings) / len(findings)


def _resolve_timeout(explicit: float | None) -> float:
    if explicit is not None:
        return explicit

    raw = os.getenv(_TIMEOUT_ENV)
    if raw is None:
        return _TIMEOUT

    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r", _TIMEOUT_ENV, raw)
        return _TIMEOUT
    return value if value > 0 else _TIMEOUT
