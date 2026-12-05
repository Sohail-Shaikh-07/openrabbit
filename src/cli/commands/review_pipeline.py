"""Local model review pipeline used by ``openrabbit review``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agents.base import BaseReviewAgent
from agents.coordinator import CoordinatorGraph
from agents.critic import (
    ConfidenceAssessment,
    CriticReport,
    SelfReflectionCritic,
    compute_confidence_assessment,
)
from agents.factory import build_review_agents
from agents.models import AgentResult, ReviewState
from configs.settings import Settings
from ranking.grounding import filter_grounded_findings
from ranking.ranker import CommentRanker, RankedFinding
from review_controls import ReviewControlResult, apply_review_controls


@dataclass(frozen=True)
class ReviewPipelineResult:
    """Structured result from the local agent review pipeline."""

    agent_results: list[AgentResult]
    ranked_findings: list[RankedFinding]
    dropped_findings_count: int = 0
    skipped_paths: list[dict[str, str]] | None = None
    critic_report: CriticReport | None = None
    confidence_score: ConfidenceAssessment | None = None

    @property
    def skipped_paths_count(self) -> int:
        return len(self.skipped_paths or [])

    @property
    def critic_dropped_count(self) -> int:
        if self.critic_report is None:
            return 0
        return len(self.critic_report.rejected_findings)


async def run_agent_review(
    pr_payload: Any,
    *,
    settings: Settings | None = None,
    agents: list[BaseReviewAgent] | None = None,
    retrieval_result: Any | None = None,
    pr_history: Any | None = None,
    quality_results: list[Any] | None = None,
    controls_result: ReviewControlResult | None = None,
    env: dict[str, str] | None = None,
    ranker: CommentRanker | None = None,
    critic: SelfReflectionCritic | None = None,
) -> ReviewPipelineResult:
    """Run configured review agents for *pr_payload*, verify via critic, and rank."""
    if agents is None:
        if settings is None:
            raise ValueError("settings are required when agents are not provided")
        agents = build_review_agents(settings, env=env)

    effective_payload = pr_payload
    skipped_paths: list[dict[str, str]] = []
    control_result = controls_result
    if control_result is None and settings is not None:
        control_result = apply_review_controls(pr_payload, settings.review)
    if control_result is not None:
        effective_payload = control_result.filtered_payload
        skipped_paths = [item.as_dict() for item in control_result.skipped_paths]

    state: ReviewState = {
        "pr_payload": effective_payload,
        "retrieval_result": retrieval_result,
        "pr_history": pr_history,
        "quality_results": quality_results or [],
        "agent_results": [],
        "error": None,
    }
    compiled = CoordinatorGraph(agents=agents, critic=critic).compile()
    result = await compiled.ainvoke(state)
    agent_results = list(result.get("agent_results") or [])
    critic_report = result.get("critic_report")
    if isinstance(critic_report, CriticReport):
        candidate_findings = critic_report.verified_findings
    else:
        critic_report = None
        candidate_findings = [
            finding for agent_result in agent_results for finding in agent_result.findings
        ]

    grounding = filter_grounded_findings(candidate_findings, effective_payload)
    grounded_result = AgentResult(
        agent="grounded",
        findings=grounding.kept,
        confidence=0.0,
        execution_time=0.0,
    )
    ranked = (ranker or CommentRanker()).rank([grounded_result])
    confidence = compute_confidence_assessment(
        [rf.finding for rf in ranked],
        pr_payload=effective_payload,
        quality_results=quality_results,
    )
    return ReviewPipelineResult(
        agent_results=agent_results,
        ranked_findings=ranked,
        dropped_findings_count=len(grounding.dropped),
        skipped_paths=skipped_paths,
        critic_report=critic_report,
        confidence_score=confidence,
    )
