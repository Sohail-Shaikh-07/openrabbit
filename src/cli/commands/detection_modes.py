"""Macroscope-style Detection Modes and per-PR token/cost budget guardrails (OP-172)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agents.prompting import (
    estimate_prompt_tokens,
    format_changed_line_evidence,
    format_prompt_diff,
)
from knowledge.context_packing import DEFAULT_SOURCE_TOKEN_BUDGETS

_LOCAL_PROVIDERS: frozenset[str] = frozenset({"ollama", "vllm"})
_TEMPLATE_AND_OUTPUT_RESERVE_TOKENS = 1200
_AUXILIARY_CONTEXT_RESERVE_TOKENS = (
    DEFAULT_SOURCE_TOKEN_BUDGETS["rag"]
    + DEFAULT_SOURCE_TOKEN_BUDGETS["connector"]
    + DEFAULT_SOURCE_TOKEN_BUDGETS["memory"]
    + DEFAULT_SOURCE_TOKEN_BUDGETS["linked_issue"]
    + DEFAULT_SOURCE_TOKEN_BUDGETS["quality"]
)

_DEFAULT_HOSTED_USD_PER_1K_TOKENS: dict[str, float] = {
    "budget": 0.0005,
    "balanced": 0.0015,
    "precise": 0.0030,
    "ultra": 0.0060,
}


@dataclass(frozen=True)
class DetectionModeProfile:
    """Execution profile controlling depth, parallelism, graph hops, and verification."""

    mode: str
    parallel_agents: bool
    single_pass_only: bool
    graph_max_hops: int
    llm_critic: bool
    max_concurrency: int | None


_PROFILES: dict[str, DetectionModeProfile] = {
    "budget": DetectionModeProfile(
        mode="budget",
        parallel_agents=False,
        single_pass_only=True,
        graph_max_hops=1,
        llm_critic=False,
        max_concurrency=1,
    ),
    "balanced": DetectionModeProfile(
        mode="balanced",
        parallel_agents=True,
        single_pass_only=False,
        graph_max_hops=1,
        llm_critic=False,
        max_concurrency=None,
    ),
    "precise": DetectionModeProfile(
        mode="precise",
        parallel_agents=True,
        single_pass_only=False,
        graph_max_hops=2,
        llm_critic=True,
        max_concurrency=None,
    ),
    "ultra": DetectionModeProfile(
        mode="ultra",
        parallel_agents=True,
        single_pass_only=False,
        graph_max_hops=3,
        llm_critic=True,
        max_concurrency=None,
    ),
}


@dataclass(frozen=True)
class ReviewBudgetCheck:
    """Pre-flight token and USD cost estimate for one PR review."""

    allowed: bool
    estimated_tokens: int
    estimated_cost_usd: float
    exceeded_reason: str | None = None


def resolve_detection_profile(mode: str | None) -> DetectionModeProfile:
    """Return the :class:`DetectionModeProfile` for *mode* (defaults to ``balanced``)."""
    normalized = (mode or "balanced").strip().lower()
    if normalized not in _PROFILES:
        raise ValueError(
            f"Unsupported detection_mode {mode!r}; expected one of {', '.join(_PROFILES)}"
        )
    return _PROFILES[normalized]


def estimate_pr_review_budget(
    pr_payload: Any,
    *,
    profile: DetectionModeProfile,
    provider: str = "ollama",
    agent_count: int = 1,
    max_tokens_per_pr: int | None = None,
    max_cost_per_pr_usd: float | None = None,
) -> ReviewBudgetCheck:
    """Estimate total tokens and USD cost before dispatching review agents."""
    diff_text = format_prompt_diff(pr_payload)
    evidence_text = format_changed_line_evidence(pr_payload)
    diff_tokens = estimate_prompt_tokens(diff_text)
    evidence_tokens = estimate_prompt_tokens(evidence_text)
    # Account for diff, changed-line evidence, packed auxiliary context budgets, and completion reserve.
    per_pass_tokens = (
        diff_tokens
        + evidence_tokens
        + _AUXILIARY_CONTEXT_RESERVE_TOKENS
        + _TEMPLATE_AND_OUTPUT_RESERVE_TOKENS
    )
    passes = max(1, agent_count) + (1 if profile.llm_critic else 0)
    estimated_tokens = per_pass_tokens * passes

    normalized_provider = (provider or "ollama").strip().lower()
    if normalized_provider in _LOCAL_PROVIDERS:
        estimated_cost_usd = 0.0
    else:
        rate = _DEFAULT_HOSTED_USD_PER_1K_TOKENS.get(profile.mode, 0.0015)
        estimated_cost_usd = round((estimated_tokens / 1000.0) * rate, 6)

    if max_tokens_per_pr is not None and estimated_tokens > max_tokens_per_pr:
        return ReviewBudgetCheck(
            allowed=False,
            estimated_tokens=estimated_tokens,
            estimated_cost_usd=estimated_cost_usd,
            exceeded_reason=(
                f"Estimated {estimated_tokens} tokens exceeds max_tokens_per_pr ({max_tokens_per_pr})."
            ),
        )

    if max_cost_per_pr_usd is not None and estimated_cost_usd > max_cost_per_pr_usd:
        return ReviewBudgetCheck(
            allowed=False,
            estimated_tokens=estimated_tokens,
            estimated_cost_usd=estimated_cost_usd,
            exceeded_reason=(
                f"Estimated ${estimated_cost_usd:.4f} exceeds max_cost_per_pr_usd (${max_cost_per_pr_usd:.4f})."
            ),
        )

    return ReviewBudgetCheck(
        allowed=True,
        estimated_tokens=estimated_tokens,
        estimated_cost_usd=estimated_cost_usd,
        exceeded_reason=None,
    )
