"""Tests for OP-172 Detection Modes and per-PR token/cost caps."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agents.base import BaseReviewAgent
from agents.models import AgentResult, Finding, ReviewState
from cli.commands.detection_modes import estimate_pr_review_budget, resolve_detection_profile
from cli.commands.review_pipeline import run_agent_review
from configs.schema import ReviewSettings
from configs.settings import Settings


class _StubAgent(BaseReviewAgent):
    def __init__(self, agent_name: str, *, findings: list[Finding] | None = None) -> None:
        self.name = agent_name
        self._findings = findings or []

    async def run(self, state: ReviewState) -> AgentResult:
        _ = state
        return AgentResult(agent=self.name, findings=list(self._findings), confidence=0.9)


def _pr_payload(
    diff_text: str = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n+x = 1\n",
) -> SimpleNamespace:
    return SimpleNamespace(
        number=42,
        diff=diff_text,
        files=[],
    )


def test_detection_mode_profiles_and_settings_validation() -> None:
    budget = resolve_detection_profile("budget")
    balanced = resolve_detection_profile("balanced")
    precise = resolve_detection_profile("precise")
    ultra = resolve_detection_profile("ultra")

    assert budget.single_pass_only is True
    assert budget.parallel_agents is False
    assert budget.graph_max_hops == 1
    assert budget.llm_critic is False

    assert balanced.parallel_agents is True
    assert balanced.graph_max_hops == 1
    assert balanced.llm_critic is False

    assert precise.parallel_agents is True
    assert precise.graph_max_hops == 2
    assert precise.llm_critic is True

    assert ultra.parallel_agents is True
    assert ultra.graph_max_hops == 3
    assert ultra.llm_critic is True

    with pytest.raises(ValueError, match="detection_mode"):
        resolve_detection_profile("turbo")

    settings = ReviewSettings(
        detection_mode="precise",
        max_tokens_per_pr=50_000,
        max_cost_per_pr_usd=2.5,
    )
    assert settings.detection_mode == "precise"
    assert settings.max_tokens_per_pr == 50_000
    assert settings.max_cost_per_pr_usd == 2.5

    with pytest.raises(ValidationError):
        ReviewSettings(max_tokens_per_pr=100)  # below ge=1000

    with pytest.raises(ValidationError):
        ReviewSettings(max_cost_per_pr_usd=0.0)  # not gt=0.0


def test_estimate_pr_review_budget_local_vs_hosted_caps() -> None:
    pr = _pr_payload("x" * 8000)
    ultra = resolve_detection_profile("ultra")

    local_check = estimate_pr_review_budget(
        pr,
        profile=ultra,
        provider="ollama",
        agent_count=5,
        max_cost_per_pr_usd=0.01,
    )
    assert local_check.allowed is True
    assert local_check.estimated_cost_usd == 0.0

    hosted_cost_cap = estimate_pr_review_budget(
        pr,
        profile=ultra,
        provider="openai",
        agent_count=5,
        max_cost_per_pr_usd=0.01,
    )
    assert hosted_cost_cap.allowed is False
    assert hosted_cost_cap.exceeded_reason is not None
    assert "max_cost_per_pr_usd" in hosted_cost_cap.exceeded_reason

    token_cap = estimate_pr_review_budget(
        pr,
        profile=ultra,
        provider="ollama",
        agent_count=5,
        max_tokens_per_pr=1000,
    )
    assert token_cap.allowed is False
    assert token_cap.exceeded_reason is not None
    assert "max_tokens_per_pr" in token_cap.exceeded_reason


@pytest.mark.asyncio
async def test_run_agent_review_budget_mode_uses_single_pass(monkeypatch) -> None:
    built = [_StubAgent("security"), _StubAgent("bug_detection"), _StubAgent("architecture")]
    monkeypatch.setattr(
        "cli.commands.review_pipeline.build_review_agents", lambda settings, env=None: built
    )

    settings = Settings(review=ReviewSettings(detection_mode="budget"))
    result = await run_agent_review(_pr_payload(), settings=settings)

    assert result.detection_mode == "budget"
    assert result.budget_skipped is False
    assert [ar.agent for ar in result.agent_results] == ["bug_detection"]


@pytest.mark.asyncio
async def test_run_agent_review_skips_when_token_cap_exceeded() -> None:
    settings = Settings(
        review=ReviewSettings(
            detection_mode="balanced",
            max_tokens_per_pr=1000,
        )
    )
    agent = _StubAgent("bug_detection")
    result = await run_agent_review(
        _pr_payload("+" + ("a" * 10000)),
        settings=settings,
        agents=[agent],
    )

    assert result.budget_skipped is True
    assert result.budget_skip_reason is not None
    assert "max_tokens_per_pr" in result.budget_skip_reason
    assert result.agent_results == []
    assert result.ranked_findings == []


@pytest.mark.asyncio
async def test_run_review_skips_memory_persistence_when_budget_skipped(
    tmp_path,
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from cli.commands.review import run_review
    from configs.schema import MemorySettings, RepositorySettings

    pr = _pr_payload("+" + ("a" * 10000))
    pr.number = 42
    pr.head_sha = "deadbeef1234"
    pr.pull_request = SimpleNamespace(title="Huge PR", state="open")
    pr.commits = []
    pr.linked_issues = []

    handle = MagicMock()
    handle.full_name = "owner/repo"
    handle.owner = "owner"
    handle.repo = "repo"
    handle.get_file_text = AsyncMock(return_value=None)

    client = MagicMock()
    client.aclose = AsyncMock()
    monkeypatch.setattr("cli.commands.review.GitHubClient.from_settings", lambda *a, **kw: client)
    monkeypatch.setattr(
        "cli.commands.review.RepositoryHandle.from_full_name", lambda *a, **kw: handle
    )

    parser = MagicMock()
    parser.parse = AsyncMock(return_value=pr)
    monkeypatch.setattr("cli.commands.review.PullRequestParser", lambda *a, **kw: parser)

    memory_store = MagicMock()
    memory_store.load_pr_history.return_value = None

    settings = Settings(
        repository=RepositorySettings(target="owner/repo"),
        memory=MemorySettings(enabled=True, path=str(tmp_path / "memory.db")),
        review=ReviewSettings(detection_mode="balanced", max_tokens_per_pr=1000),
    )

    summary = await run_review(
        settings,
        number=42,
        dry_run=False,
        memory_store=memory_store,
        context_loader=AsyncMock(return_value=None),
    )

    assert summary["budget_skipped"] is True
    assert summary["publish_status"] == "budget_skipped"
    memory_store.record_review.assert_not_called()
