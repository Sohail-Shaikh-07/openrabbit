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
from agents.factory import build_llm_client, build_review_agents
from agents.models import AgentResult, ReviewState
from cli.commands.detection_modes import estimate_pr_review_budget, resolve_detection_profile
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
    detection_mode: str = "balanced"
    budget_skipped: bool = False
    budget_skip_reason: str | None = None
    estimated_tokens: int = 0
    estimated_cost_usd: float = 0.0
    usage_telemetry: dict[str, Any] | None = None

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
    detection_mode: str | None = None,
) -> ReviewPipelineResult:
    """Run configured review agents for *pr_payload*, verify via critic, and rank."""
    effective_mode = detection_mode or (
        settings.review.detection_mode if settings is not None else "balanced"
    )
    profile = resolve_detection_profile(effective_mode)

    explicit_agents = agents is not None
    if agents is None:
        if settings is None:
            raise ValueError("settings are required when agents are not provided")
        agents = build_review_agents(settings, env=env)

    if profile.single_pass_only and not explicit_agents and len(agents) > 1:
        bug_agents = [agent for agent in agents if agent.name == "bug_detection"]
        agents = bug_agents[:1] if bug_agents else agents[:1]

    effective_payload = pr_payload
    skipped_paths: list[dict[str, str]] = []
    control_result = controls_result
    if control_result is None and settings is not None:
        control_result = apply_review_controls(pr_payload, settings.review)
    if control_result is not None:
        effective_payload = control_result.filtered_payload
        skipped_paths = [item.as_dict() for item in control_result.skipped_paths]

    budget = estimate_pr_review_budget(
        effective_payload,
        profile=profile,
        provider=(settings.model.provider if settings is not None else "ollama"),
        agent_count=len(agents),
        max_tokens_per_pr=(settings.review.max_tokens_per_pr if settings is not None else None),
        max_cost_per_pr_usd=(settings.review.max_cost_per_pr_usd if settings is not None else None),
    )
    if not budget.allowed:
        return ReviewPipelineResult(
            agent_results=[],
            ranked_findings=[],
            dropped_findings_count=0,
            skipped_paths=skipped_paths,
            critic_report=None,
            confidence_score=None,
            detection_mode=profile.mode,
            budget_skipped=True,
            budget_skip_reason=budget.exceeded_reason,
            estimated_tokens=budget.estimated_tokens,
            estimated_cost_usd=budget.estimated_cost_usd,
        )

    effective_critic = critic
    if effective_critic is None and profile.llm_critic and settings is not None:
        api_key = (
            settings.resolved_model_api_key(env=env)
            if settings.model.provider != "ollama"
            else None
        )
        effective_critic = SelfReflectionCritic(
            llm_client=build_llm_client(settings.model, api_key=api_key),
        )

    state: ReviewState = {
        "pr_payload": effective_payload,
        "retrieval_result": retrieval_result,
        "pr_history": pr_history,
        "quality_results": quality_results or [],
        "agent_results": [],
        "error": None,
    }
    compiled = CoordinatorGraph(
        agents=agents,
        critic=effective_critic,
        max_concurrency=profile.max_concurrency,
    ).compile()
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
        detection_mode=profile.mode,
        budget_skipped=False,
        budget_skip_reason=None,
        estimated_tokens=budget.estimated_tokens,
        estimated_cost_usd=budget.estimated_cost_usd,
        usage_telemetry=_collect_usage_telemetry(agents, effective_critic),
    )


def _collect_usage_telemetry(
    agents: list[BaseReviewAgent],
    critic: SelfReflectionCritic | None,
) -> dict[str, Any]:
    seen_clients: set[int] = set()
    records: list[Any] = []
    clients: list[Any] = [getattr(agent, "_client", None) for agent in agents]
    if critic is not None:
        clients.append(getattr(critic, "_llm_client", None))
    for client in clients:
        if client is None or id(client) in seen_clients:
            continue
        seen_clients.add(id(client))
        history = getattr(client, "usage_history", None)
        if isinstance(history, list):
            records.extend(history)
    if not records:
        return {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "latency_ms": 0.0,
        }
    return {
        "calls": len(records),
        "provider": getattr(records[0], "provider", ""),
        "model": getattr(records[0], "model", ""),
        "input_tokens": sum(int(getattr(r, "input_tokens", 0)) for r in records),
        "output_tokens": sum(int(getattr(r, "output_tokens", 0)) for r in records),
        "total_tokens": sum(int(getattr(r, "total_tokens", 0)) for r in records),
        "latency_ms": round(sum(float(getattr(r, "latency_ms", 0.0)) for r in records), 2),
    }
