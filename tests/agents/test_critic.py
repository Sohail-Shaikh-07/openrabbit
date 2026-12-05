"""Unit tests for SelfReflectionCritic and ConfidenceAssessment (OP-168)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.critic import (
    SelfReflectionCritic,
    compute_confidence_assessment,
)
from agents.llm import LLMClient
from agents.models import AgentResult, Finding, ReviewState, Severity


def _finding(
    *,
    severity: Severity = Severity.high,
    category: str = "security",
    file: str = "src/auth.py",
    line: int = 20,
    confidence: float = 0.85,
    title: str = "SQL Injection Vulnerability",
    reason: str = "User input interpolated directly into SQL query.",
    suggestion: str = "Use bound parameters.",
) -> Finding:
    return Finding(
        severity=severity,
        category=category,
        file=file,
        line=line,
        confidence=confidence,
        title=title,
        reason=reason,
        suggestion=suggestion,
    )


@pytest.mark.asyncio
async def test_critic_corroborates_cross_agent_duplicate_and_prefers_domain_authority() -> None:
    sec_finding = _finding(
        severity=Severity.critical,
        category="security",
        line=12,
        confidence=0.88,
        title="SQL Injection Vulnerability",
    )
    bug_finding = _finding(
        severity=Severity.critical,
        category="bug",
        line=12,
        confidence=0.90,
        title="Raw SQL injection defect",
    )
    state: ReviewState = {
        "agent_results": [
            AgentResult(
                agent="bug_detection", findings=[bug_finding], confidence=0.9, execution_time=0.1
            ),
            AgentResult(
                agent="security", findings=[sec_finding], confidence=0.88, execution_time=0.1
            ),
        ]
    }

    report = await SelfReflectionCritic().verify(state)

    assert len(report.verified_findings) == 1
    verified = report.verified_findings[0]
    assert verified.category == "security"
    assert verified.confidence == pytest.approx(0.93)
    assert report.corroborated_count == 1
    assert len(report.rejected_findings) == 1
    assert report.rejected_findings[0].reason == "corroborated_duplicate"


@pytest.mark.asyncio
async def test_critic_preserves_distinct_defects_on_nearby_lines() -> None:
    first_sql = _finding(
        severity=Severity.high,
        category="security",
        file="src/users.py",
        line=10,
        title="SQL injection in user lookup",
        reason="email parameter is interpolated into SELECT query.",
    )
    second_sql = _finding(
        severity=Severity.high,
        category="security",
        file="src/users.py",
        line=14,
        title="SQL injection in audit insert",
        reason="actor_ip is interpolated into INSERT audit_log query.",
    )
    state: ReviewState = {
        "agent_results": [
            AgentResult(
                agent="security",
                findings=[first_sql, second_sql],
                confidence=0.9,
                execution_time=0.1,
            )
        ]
    }

    report = await SelfReflectionCritic().verify(state)

    assert len(report.verified_findings) == 2
    assert report.rejected_findings == []


@pytest.mark.asyncio
async def test_critic_drops_empty_speculative_and_learning_suppressed_findings() -> None:
    empty = _finding(title="   ", reason="")
    speculative = _finding(
        severity=Severity.low,
        category="style",
        confidence=0.55,
        title="Naming tweak",
        reason="This might possibly be cleaner as a personal preference.",
    )
    suppressed = _finding(
        severity=Severity.medium,
        category="architecture",
        confidence=0.85,
        title="Explicit loop in domain layer",
        reason="Domain service uses an explicit loop instead of list comprehension.",
    )
    valid = _finding(
        severity=Severity.high,
        category="bug",
        file="src/orders.py",
        line=44,
        confidence=0.91,
        title="Unchecked None return from get_order",
        reason="order.total raises AttributeError when get_order returns None.",
    )

    history = SimpleNamespace(
        learnings=[SimpleNamespace(instruction="Do not flag explicit loop in domain layer.")]
    )
    state: ReviewState = {
        "pr_history": history,
        "agent_results": [
            AgentResult(
                agent="mixed",
                findings=[empty, speculative, suppressed, valid],
                confidence=0.7,
                execution_time=0.1,
            )
        ],
    }

    report = await SelfReflectionCritic().verify(state)

    assert [item.title for item in report.verified_findings] == [
        "Unchecked None return from get_order"
    ]
    assert report.as_dict()["rejected_reasons"] == {
        "empty_evidence": 1,
        "speculative_low_confidence": 1,
        "suppressed_by_learning": 1,
    }


@pytest.mark.asyncio
async def test_critic_optional_llm_verdicts_filter_and_recalibrate_confidence() -> None:
    client = AsyncMock(spec=LLMClient)
    client.generate.return_value = (
        "```json\n"
        '{"verdicts": ['
        '{"id": 0, "keep": true, "confidence": 0.96, "reason": "Confirmed sink"},'
        '{"id": 1, "keep": false, "confidence": 0.2, "reason": "Guarded upstream"}'
        "]}\n```"
    )
    kept_candidate = _finding(file="src/a.py", line=5, title="Confirmed SQL sink")
    hallucinated = _finding(
        severity=Severity.medium,
        category="bug",
        file="src/b.py",
        line=18,
        title="Hallucinated null dereference",
        reason="Assumed missing guard.",
    )
    state: ReviewState = {
        "agent_results": [
            AgentResult(
                agent="security",
                findings=[kept_candidate, hallucinated],
                confidence=0.85,
                execution_time=0.1,
            )
        ]
    }

    report = await SelfReflectionCritic(llm_client=client).verify(state)

    assert report.model_critic_used is True
    assert len(report.verified_findings) == 1
    assert report.verified_findings[0].title == "Confirmed SQL sink"
    assert report.verified_findings[0].confidence == pytest.approx(0.96)
    assert any(r.reason == "model_critic_rejected" for r in report.rejected_findings)


@pytest.mark.asyncio
async def test_critic_fails_open_when_optional_llm_errors() -> None:
    client = AsyncMock(spec=LLMClient)
    client.generate.side_effect = RuntimeError("provider timeout")
    candidate = _finding(file="src/a.py", line=5, title="Real bug")
    state: ReviewState = {
        "agent_results": [
            AgentResult(
                agent="bug_detection", findings=[candidate], confidence=0.85, execution_time=0.1
            )
        ]
    }

    report = await SelfReflectionCritic(llm_client=client).verify(state)

    assert report.model_critic_used is False
    assert len(report.verified_findings) == 1


def test_confidence_assessment_scales_from_five_to_zero_with_blast_radius() -> None:
    clean = compute_confidence_assessment([])
    assert clean.score == 5
    assert clean.merge_risk == "minimal"

    gated = compute_confidence_assessment(
        [],
        quality_results=[SimpleNamespace(tool="mypy", status="failed")],
    )
    assert gated.score == 3
    assert gated.merge_risk == "medium"
    assert gated.failed_quality_gates == ("mypy",)

    medium = compute_confidence_assessment(
        [_finding(severity=Severity.medium, file="src/utils.py", title="Edge case")]
    )
    assert medium.score == 3

    high = compute_confidence_assessment(
        [_finding(severity=Severity.high, file="src/orders.py", title="Broken pagination")]
    )
    assert high.score == 2
    assert high.merge_risk == "high"

    critical_non_sensitive = compute_confidence_assessment(
        [_finding(severity=Severity.critical, file="src/render.py", title="Crash on empty list")]
    )
    assert critical_non_sensitive.score == 1
    assert critical_non_sensitive.merge_risk == "critical"

    critical_sensitive = compute_confidence_assessment(
        [_finding(severity=Severity.critical, file="src/auth/login.py", title="Auth bypass")]
    )
    assert critical_sensitive.score == 0
    assert critical_sensitive.merge_risk == "critical"
    assert "src/auth/login.py" in critical_sensitive.sensitive_paths_touched
