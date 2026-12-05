"""Tests for the local model review pipeline."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from agents.base import BaseReviewAgent
from agents.models import AgentResult, Finding, ReviewState, Severity
from cli.commands.review_pipeline import run_agent_review
from configs.schema import ReviewSettings
from configs.settings import Settings
from github_.diff import DiffLine, Hunk
from review_controls import apply_review_controls


class StubAgent(BaseReviewAgent):
    name = "stub"

    async def run(self, state: ReviewState) -> AgentResult:
        return AgentResult(
            agent=self.name,
            findings=[
                Finding(
                    severity=Severity.high,
                    category="bug",
                    file="src/app.py",
                    line=12,
                    confidence=0.9,
                    title="Missing None guard",
                    reason="The value can be None.",
                    suggestion="Add a guard clause.",
                    fix="if value is None: return",
                )
            ],
            confidence=0.9,
            execution_time=0.01,
        )


class UngroundedStubAgent(BaseReviewAgent):
    name = "ungrounded_stub"

    async def run(self, state: ReviewState) -> AgentResult:
        return AgentResult(
            agent=self.name,
            findings=[
                Finding(
                    severity=Severity.high,
                    category="security",
                    file="src/search.py",
                    line=11,
                    confidence=0.9,
                    title="Unsafe raw SQL",
                    reason="User input reaches raw SQL.",
                    suggestion="Use parameterized queries.",
                    fix="",
                ),
                Finding(
                    severity=Severity.high,
                    category="tests",
                    file="tests/test_fake.py",
                    line=10,
                    confidence=0.9,
                    title="Missing unit test",
                    reason="The model invented this file.",
                    suggestion="Do not show this.",
                    fix="",
                ),
            ],
            confidence=0.9,
            execution_time=0.01,
        )


class CapturingAgent(BaseReviewAgent):
    name = "capturing"

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.payload: object | None = None

    async def run(self, state: ReviewState) -> AgentResult:
        self.payload = state["pr_payload"]
        self.paths = [file_.path for file_ in state["pr_payload"].files]
        return AgentResult(agent=self.name, findings=[], confidence=0.0, execution_time=0.01)


class CapturingQualityAgent(BaseReviewAgent):
    name = "capturing_quality"

    def __init__(self) -> None:
        self.quality_results: list[object] = []

    async def run(self, state: ReviewState) -> AgentResult:
        self.quality_results = list(state.get("quality_results") or [])
        return AgentResult(agent=self.name, findings=[], confidence=0.0, execution_time=0.01)


@pytest.mark.asyncio
async def test_run_agent_review_returns_ranked_findings() -> None:
    pr_payload = MagicMock()
    pr_payload.diff = "diff --git a/src/app.py b/src/app.py\n+value.name"

    result = await run_agent_review(pr_payload, agents=[StubAgent()])

    assert len(result.agent_results) == 1
    assert len(result.ranked_findings) == 1
    assert result.ranked_findings[0].finding.title == "Missing None guard"
    assert result.ranked_findings[0].score == pytest.approx(2.7)
    assert result.confidence_score is not None
    assert result.confidence_score.score == 2
    assert result.confidence_score.merge_risk == "high"


@pytest.mark.asyncio
async def test_run_agent_review_filters_ungrounded_findings_before_ranking() -> None:
    pr_payload = MagicMock()
    pr_payload.files = [
        MagicMock(
            path="src/search.py",
            hunks=[
                Hunk(
                    old_start=10,
                    old_lines=1,
                    new_start=10,
                    new_lines=2,
                    lines=[
                        DiffLine(kind="context", text="def search_tasks(q):"),
                        DiffLine(kind="addition", text="    return db.execute(q)"),
                    ],
                )
            ],
        )
    ]

    result = await run_agent_review(pr_payload, agents=[UngroundedStubAgent()])

    assert [rf.finding.title for rf in result.ranked_findings] == ["Unsafe raw SQL"]
    assert result.dropped_findings_count == 1


@pytest.mark.asyncio
async def test_run_agent_review_applies_review_controls_before_agents() -> None:
    pr_payload = MagicMock()
    pr_payload.files = [
        MagicMock(
            path="src/app.py",
            additions=1,
            deletions=0,
            changes=1,
            is_binary=False,
            hunks=[
                Hunk(
                    old_start=1,
                    old_lines=1,
                    new_start=1,
                    new_lines=1,
                    lines=[DiffLine(kind="addition", text="value = 1")],
                )
            ],
        ),
        MagicMock(
            path="docs/usage.md",
            additions=1,
            deletions=0,
            changes=1,
            is_binary=False,
            hunks=[
                Hunk(
                    old_start=1,
                    old_lines=1,
                    new_start=1,
                    new_lines=1,
                    lines=[DiffLine(kind="addition", text="docs")],
                )
            ],
        ),
    ]
    agent = CapturingAgent()
    settings = Settings(review=ReviewSettings(path_include=["src/**"]))

    result = await run_agent_review(pr_payload, settings=settings, agents=[agent])

    assert agent.paths == ["src/app.py"]
    assert result.skipped_paths_count == 1
    assert result.skipped_paths[0]["path"] == "docs/usage.md"
    assert result.skipped_paths[0]["reason"] == "path_not_included"


@pytest.mark.asyncio
async def test_run_agent_review_reuses_prepared_controls() -> None:
    pr_payload = MagicMock()
    pr_payload.files = [
        MagicMock(
            path="src/app.py",
            additions=1,
            deletions=0,
            changes=1,
            is_binary=False,
            hunks=[],
        ),
        MagicMock(
            path="docs/usage.md",
            additions=1,
            deletions=0,
            changes=1,
            is_binary=False,
            hunks=[],
        ),
    ]
    settings = Settings(review=ReviewSettings(path_include=["src/**"]))
    prepared = apply_review_controls(pr_payload, settings.review)
    agent = CapturingAgent()

    result = await run_agent_review(
        pr_payload,
        settings=settings,
        agents=[agent],
        controls_result=prepared,
    )

    assert agent.payload is prepared.filtered_payload
    assert result.skipped_paths == [item.as_dict() for item in prepared.skipped_paths]


@pytest.mark.asyncio
async def test_run_agent_review_passes_quality_results_to_agents() -> None:
    pr_payload = MagicMock(files=[])
    quality_results = [MagicMock(tool="ruff")]
    agent = CapturingQualityAgent()

    await run_agent_review(
        pr_payload,
        agents=[agent],
        quality_results=quality_results,
    )

    assert agent.quality_results == quality_results
