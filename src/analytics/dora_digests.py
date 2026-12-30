"""DORA metrics, PR review velocity, and scheduled Slack/Discord digest engine (OP-205).

Provides:
- Official 4-key DORA metrics (Deployment Frequency, Lead Time for Changes,
  Change Failure Rate, and Mean Time to Restore / Failed Deployment Recovery Time)
  with ``elite`` / ``high`` / ``medium`` / ``low`` performance tiering.
- PR turnaround and AI review velocity metrics (time to first review, AI review
  latency, merge cycle time median & p90, review cycles, PR size distribution,
  findings resolution rate, and auto-approval rate).
- Scheduled cadence evaluator (``daily``, ``weekly``, ``biweekly``, ``monthly``),
  idempotent SQLite delivery ledger (``DigestDeliveryStore``), Slack Block Kit
  and Discord Embed builders, and SSRF-hardened ``DigestDeliveryService``.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import math
import re
import socket
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from analytics.executive_status import (
    MAX_REPORT_INTERVAL_DAYS,
    ExecutiveStatusReport,
    ReleaseRefRecord,
    classify_release_refs,
)

logger = logging.getLogger(__name__)

DoraPerformanceTier = Literal["elite", "high", "medium", "low", "insufficient_data"]
DeploymentSourceKind = Literal["events", "releases", "trunk_merges", "none"]
DigestChannel = Literal["slack", "discord"]
DigestCadenceKind = Literal["daily", "weekly", "biweekly", "monthly"]
PrSizeBucket = Literal["xs", "s", "m", "l", "xl"]

_MAX_INTERVAL_SECONDS = MAX_REPORT_INTERVAL_DAYS * 86_400
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_URL_TOKEN_REDACT_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_BOT_LOGINS: frozenset[str] = frozenset(
    {
        "dependabot",
        "dependabot[bot]",
        "dependabot-preview[bot]",
        "renovate",
        "renovate[bot]",
        "github-actions",
        "github-actions[bot]",
        "openrabbit",
        "openrabbit[bot]",
        "macroscope-app",
        "macroscope-app[bot]",
    }
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_bot(login: str) -> bool:
    lowered = login.strip().lower()
    if not lowered:
        return False
    return lowered in _BOT_LOGINS or lowered.endswith("[bot]")


def _clean_text(value: str, *, max_len: int = 200) -> str:
    cleaned = _CONTROL_RE.sub("", value or "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return f"{cleaned[: max_len - 3].rstrip()}..."
    return cleaned


def _escape_slack_mrkdwn(value: str, *, max_len: int = 200) -> str:
    """Escape ``&``, ``<``, ``>`` so untrusted strings cannot inject ``<!channel>`` or links."""
    cleaned = _clean_text(value, max_len=max_len)
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _percentile(values: Sequence[float], q: float) -> float | None:
    """Compute linear-interpolated quantile ``q`` in ``[0.0, 1.0]`` over sorted values."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    clamped_q = max(0.0, min(1.0, q))
    pos = clamped_q * (len(ordered) - 1)
    lower_idx = math.floor(pos)
    upper_idx = math.ceil(pos)
    if lower_idx == upper_idx:
        return round(ordered[lower_idx], 2)
    weight = pos - lower_idx
    interpolated = ordered[lower_idx] * (1.0 - weight) + ordered[upper_idx] * weight
    return round(interpolated, 2)


@dataclass(frozen=True)
class DeploymentEventInput:
    """One recorded deployment event."""

    deployment_id: str
    deployed_at: datetime
    environment: str = "production"
    sha: str | None = None
    release_ref: str | None = None
    succeeded: bool = True
    caused_incident: bool = False
    recovered_at: datetime | None = None


@dataclass(frozen=True)
class IncidentRecoveryInput:
    """One production incident or failed deployment recovery timeline."""

    incident_id: str
    started_at: datetime
    resolved_at: datetime | None = None
    failed_deployment_id: str | None = None
    resolving_pr_number: int | None = None
    summary: str = ""


@dataclass(frozen=True)
class PullRequestLifecycleInput:
    """Lifecycle timestamps, size, and AI review signals for one pull request."""

    number: int
    title: str
    author_login: str
    created_at: datetime
    first_commit_at: datetime | None = None
    first_review_at: datetime | None = None
    first_ai_review_at: datetime | None = None
    approved_at: datetime | None = None
    merged_at: datetime | None = None
    deployed_at: datetime | None = None
    closed_at: datetime | None = None
    merged: bool = False
    is_draft: bool = False
    base_ref: str = "main"
    review_cycles: int = 0
    additions: int = 0
    deletions: int = 0
    changed_files_count: int = 0
    ai_findings_total: int = 0
    ai_findings_fixed: int = 0
    auto_approved: bool = False
    is_hotfix_or_revert: bool = False
    reverts_pr_number: int | None = None


@dataclass(frozen=True)
class DoraMetricsReport:
    """Computed 4-key DORA scorecard and performance tiers for ``[period_start, period_end)``."""

    repository: str
    period_start: datetime
    period_end: datetime
    deployment_source: DeploymentSourceKind
    total_deployments: int
    successful_deployments: int
    failed_deployments: int
    deployments_per_day: float
    deployments_per_week: float
    deployment_frequency_tier: DoraPerformanceTier
    lead_time_changes_count: int
    lead_time_hours_median: float | None
    lead_time_hours_p90: float | None
    lead_time_tier: DoraPerformanceTier
    change_failure_rate_pct: float | None
    change_failure_rate_tier: DoraPerformanceTier
    resolved_incidents_count: int
    open_incidents_count: int
    mttr_hours_mean: float | None
    mttr_hours_median: float | None
    mttr_tier: DoraPerformanceTier
    overall_tier: DoraPerformanceTier

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "deployment_source": self.deployment_source,
            "total_deployments": self.total_deployments,
            "successful_deployments": self.successful_deployments,
            "failed_deployments": self.failed_deployments,
            "deployments_per_day": round(self.deployments_per_day, 3),
            "deployments_per_week": round(self.deployments_per_week, 2),
            "deployment_frequency_tier": self.deployment_frequency_tier,
            "lead_time_changes_count": self.lead_time_changes_count,
            "lead_time_hours_median": self.lead_time_hours_median,
            "lead_time_hours_p90": self.lead_time_hours_p90,
            "lead_time_tier": self.lead_time_tier,
            "change_failure_rate_pct": self.change_failure_rate_pct,
            "change_failure_rate_tier": self.change_failure_rate_tier,
            "resolved_incidents_count": self.resolved_incidents_count,
            "open_incidents_count": self.open_incidents_count,
            "mttr_hours_mean": self.mttr_hours_mean,
            "mttr_hours_median": self.mttr_hours_median,
            "mttr_tier": self.mttr_tier,
            "overall_tier": self.overall_tier,
        }


@dataclass(frozen=True)
class PullRequestVelocityMetrics:
    """PR turnaround, review latency, size distribution, and AI review effectiveness."""

    repository: str
    period_start: datetime
    period_end: datetime
    opened_prs: int
    merged_prs: int
    closed_unmerged_prs: int
    reviews_per_day: float
    time_to_first_review_hours_median: float | None
    time_to_first_review_hours_p90: float | None
    time_to_first_ai_review_minutes_median: float | None
    merge_turnaround_hours_median: float | None
    merge_turnaround_hours_p90: float | None
    average_review_cycles: float
    pr_size_distribution: dict[PrSizeBucket, int] = field(default_factory=dict)
    ai_findings_detected: int = 0
    ai_findings_fixed: int = 0
    ai_fix_resolution_rate_pct: float | None = None
    auto_approved_prs: int = 0
    auto_approval_rate_pct: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "opened_prs": self.opened_prs,
            "merged_prs": self.merged_prs,
            "closed_unmerged_prs": self.closed_unmerged_prs,
            "reviews_per_day": round(self.reviews_per_day, 2),
            "time_to_first_review_hours_median": self.time_to_first_review_hours_median,
            "time_to_first_review_hours_p90": self.time_to_first_review_hours_p90,
            "time_to_first_ai_review_minutes_median": self.time_to_first_ai_review_minutes_median,
            "merge_turnaround_hours_median": self.merge_turnaround_hours_median,
            "merge_turnaround_hours_p90": self.merge_turnaround_hours_p90,
            "average_review_cycles": round(self.average_review_cycles, 2),
            "pr_size_distribution": dict(self.pr_size_distribution),
            "ai_findings_detected": self.ai_findings_detected,
            "ai_findings_fixed": self.ai_findings_fixed,
            "ai_fix_resolution_rate_pct": self.ai_fix_resolution_rate_pct,
            "auto_approved_prs": self.auto_approved_prs,
            "auto_approval_rate_pct": self.auto_approval_rate_pct,
        }


@dataclass(frozen=True)
class DigestReport:
    """Combined engineering digest bundle rendered for Slack, Discord, or Markdown."""

    repository: str
    cadence: DigestCadenceKind
    period_key: str
    period_start: datetime
    period_end: datetime
    dora: DoraMetricsReport | None = None
    velocity: PullRequestVelocityMetrics | None = None
    executive_status: ExecutiveStatusReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "cadence": self.cadence,
            "period_key": self.period_key,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "dora": self.dora.to_dict() if self.dora is not None else None,
            "velocity": self.velocity.to_dict() if self.velocity is not None else None,
            "executive_status": (
                self.executive_status.to_dict() if self.executive_status is not None else None
            ),
        }


@dataclass(frozen=True)
class DigestDeliveryOutcome:
    """Result of publishing (or skipping) a scheduled digest to one channel."""

    channel: DigestChannel
    period_key: str
    delivered: bool
    skipped_duplicate: bool = False
    status_code: int | None = None
    error: str | None = None


def _validate_period(period_start: datetime, period_end: datetime) -> tuple[datetime, datetime]:
    start_utc = _ensure_utc(period_start)
    end_utc = _ensure_utc(period_end)
    if end_utc <= start_utc:
        raise ValueError("period_end must be strictly after period_start")
    if (end_utc - start_utc).total_seconds() > _MAX_INTERVAL_SECONDS:
        raise ValueError(f"Reporting interval cannot exceed {MAX_REPORT_INTERVAL_DAYS} days")
    return start_utc, end_utc


def _classify_deployment_frequency_tier(
    *,
    successful_deployments: int,
    period_days: float,
    has_any_activity: bool,
) -> DoraPerformanceTier:
    if successful_deployments <= 0:
        return "low" if has_any_activity else "insufficient_data"
    per_day = successful_deployments / max(period_days, 1e-6)
    per_week = per_day * 7.0
    if per_day >= 1.0:
        return "elite"
    if per_week >= 1.0:
        return "high"
    if per_day >= (1.0 / 30.0):
        return "medium"
    return "low"


def _classify_lead_time_tier(median_hours: float | None) -> DoraPerformanceTier:
    if median_hours is None:
        return "insufficient_data"
    if median_hours < 24.0:
        return "elite"
    if median_hours <= 168.0:
        return "high"
    if median_hours <= 720.0:
        return "medium"
    return "low"


def _classify_cfr_tier(cfr_pct: float | None) -> DoraPerformanceTier:
    if cfr_pct is None:
        return "insufficient_data"
    if cfr_pct <= 5.0:
        return "elite"
    if cfr_pct <= 15.0:
        return "high"
    if cfr_pct <= 30.0:
        return "medium"
    return "low"


def _classify_mttr_tier(median_hours: float | None) -> DoraPerformanceTier:
    if median_hours is None:
        return "insufficient_data"
    if median_hours < 1.0:
        return "elite"
    if median_hours < 24.0:
        return "high"
    if median_hours <= 168.0:
        return "medium"
    return "low"


def _compute_overall_dora_tier(tiers: Sequence[DoraPerformanceTier]) -> DoraPerformanceTier:
    score_map: dict[str, int] = {"elite": 4, "high": 3, "medium": 2, "low": 1}
    numeric = [score_map[t] for t in tiers if t in score_map]
    if not numeric:
        return "insufficient_data"
    avg = sum(numeric) / len(numeric)
    if avg >= 3.5:
        return "elite"
    if avg >= 2.5:
        return "high"
    if avg >= 1.5:
        return "medium"
    return "low"


def compute_dora_metrics(
    *,
    repository: str,
    period_start: datetime,
    period_end: datetime,
    deployments: Sequence[DeploymentEventInput] = (),
    release_refs: Sequence[ReleaseRefRecord] = (),
    release_ref_patterns: Sequence[str] | None = None,
    pull_requests: Sequence[PullRequestLifecycleInput] = (),
    incidents: Sequence[IncidentRecoveryInput] = (),
    fallback_to_trunk_merges: bool = True,
    default_branch: str = "main",
    exclude_bots: bool = True,
) -> DoraMetricsReport:
    """Compute the 4 DORA metrics and performance tiers for ``[period_start, period_end)``."""
    start_utc, end_utc = _validate_period(period_start, period_end)
    period_days = max((end_utc - start_utc).total_seconds() / 86_400.0, 1.0 / 24.0)
    clean_repo = _clean_text(repository.strip() or "unknown/repo", max_len=140)

    filtered_prs = [pr for pr in pull_requests if not (exclude_bots and _is_bot(pr.author_login))]
    merged_period_prs = [
        pr
        for pr in filtered_prs
        if pr.merged
        and pr.merged_at is not None
        and start_utc <= _ensure_utc(pr.merged_at) < end_utc
    ]
    trunk_merged_prs = [
        pr
        for pr in merged_period_prs
        if (pr.base_ref or default_branch).strip() == default_branch.strip()
    ]

    # 1. Resolve production deployments in window.
    explicit_prod: list[DeploymentEventInput] = []
    seen_dep_ids: set[str] = set()
    for dep in deployments:
        dep_id = dep.deployment_id.strip()
        if not dep_id or dep_id in seen_dep_ids:
            continue
        if dep.environment.strip().lower() not in {"prod", "production"}:
            continue
        dep_ts = _ensure_utc(dep.deployed_at)
        if not (start_utc <= dep_ts < end_utc):
            continue
        seen_dep_ids.add(dep_id)
        explicit_prod.append(
            DeploymentEventInput(
                deployment_id=dep_id,
                deployed_at=dep_ts,
                environment="production",
                sha=dep.sha,
                release_ref=dep.release_ref,
                succeeded=dep.succeeded,
                caused_incident=dep.caused_incident,
                recovered_at=_ensure_utc(dep.recovered_at) if dep.recovered_at else None,
            )
        )

    matched_releases = [
        rel
        for rel in classify_release_refs(release_refs, release_ref_patterns)
        if start_utc <= rel.released_at < end_utc
    ]

    source_kind: DeploymentSourceKind = "none"
    effective_deps: list[DeploymentEventInput] = []
    if deployments:
        source_kind = "events"
        effective_deps = sorted(explicit_prod, key=lambda d: d.deployed_at)
    elif matched_releases:
        source_kind = "releases"
        effective_deps = [
            DeploymentEventInput(
                deployment_id=f"rel:{rel.short_name}",
                deployed_at=rel.released_at,
                environment="production",
                sha=rel.target_sha,
                release_ref=rel.short_name,
                succeeded=True,
                caused_incident=False,
            )
            for rel in matched_releases
        ]
    elif fallback_to_trunk_merges and trunk_merged_prs:
        source_kind = "trunk_merges"
        reverted_targets = {
            pr.reverts_pr_number
            for pr in trunk_merged_prs
            if pr.is_hotfix_or_revert and pr.reverts_pr_number is not None
        }
        effective_deps = [
            DeploymentEventInput(
                deployment_id=f"pr:{pr.number}",
                deployed_at=_ensure_utc(pr.merged_at),  # type: ignore[arg-type]
                environment="production",
                succeeded=True,
                caused_incident=(pr.number in reverted_targets),
            )
            for pr in sorted(trunk_merged_prs, key=lambda p: _ensure_utc(p.merged_at))  # type: ignore[arg-type]
        ]

    total_deps = len(effective_deps)
    successful_deps = [d for d in effective_deps if d.succeeded]
    successful_count = len(successful_deps)
    deps_per_day = successful_count / period_days
    deps_per_week = deps_per_day * 7.0
    has_any_activity = bool(total_deps or merged_period_prs or incidents)

    dep_freq_tier = _classify_deployment_frequency_tier(
        successful_deployments=successful_count,
        period_days=period_days,
        has_any_activity=has_any_activity,
    )

    # 2. Lead Time for Changes (first_commit_at/created_at -> deployed_at/merged_at).
    lead_hours_samples: list[float] = []
    sorted_success_ts = sorted(d.deployed_at for d in successful_deps)
    for pr in merged_period_prs:
        merged_ts = _ensure_utc(pr.merged_at)  # type: ignore[arg-type]
        start_ts = _ensure_utc(pr.first_commit_at or pr.created_at)
        ship_ts: datetime | None = None
        if pr.deployed_at is not None:
            cand = _ensure_utc(pr.deployed_at)
            if start_utc <= cand < end_utc:
                ship_ts = cand
        elif source_kind in {"events", "releases"}:
            ship_ts = next((ts for ts in sorted_success_ts if ts >= merged_ts), None)
        else:
            ship_ts = merged_ts

        if ship_ts is not None:
            lead_hours_samples.append(max(0.0, (ship_ts - start_ts).total_seconds() / 3600.0))

    lead_median = _percentile(lead_hours_samples, 0.50)
    lead_p90 = _percentile(lead_hours_samples, 0.90)
    lead_tier = _classify_lead_time_tier(lead_median)

    # 3. Incidents, Change Failure Rate, and MTTR.
    dep_by_id = {d.deployment_id: d for d in effective_deps}
    dep_by_ref = {d.release_ref: d for d in effective_deps if d.release_ref}

    failed_dep_ids: set[str] = {
        d.deployment_id for d in effective_deps if (not d.succeeded or d.caused_incident)
    }
    unlinked_period_incidents = 0
    recovery_hours: list[float] = []
    open_incidents = 0
    covered_dep_recovery_ids: set[str] = set()
    seen_incident_ids: set[str] = set()

    for inc in incidents:
        inc_id = inc.incident_id.strip()
        if not inc_id or inc_id in seen_incident_ids:
            continue
        inc_start = _ensure_utc(inc.started_at)
        inc_end = _ensure_utc(inc.resolved_at) if inc.resolved_at is not None else None
        in_window = (start_utc <= inc_start < end_utc) or (
            inc_end is not None and start_utc <= inc_end < end_utc
        )
        if not in_window:
            continue
        seen_incident_ids.add(inc_id)

        linked_id: str | None = None
        if inc.failed_deployment_id:
            raw_ref = inc.failed_deployment_id.strip()
            if raw_ref in dep_by_id:
                linked_id = raw_ref
            elif raw_ref in dep_by_ref:
                linked_id = dep_by_ref[raw_ref].deployment_id
        if linked_id is not None:
            failed_dep_ids.add(linked_id)
            covered_dep_recovery_ids.add(linked_id)
        elif start_utc <= inc_start < end_utc:
            unlinked_period_incidents += 1

        if inc_end is None:
            open_incidents += 1
        elif inc_end >= inc_start:
            recovery_hours.append((inc_end - inc_start).total_seconds() / 3600.0)

    for dep in effective_deps:
        if dep.deployment_id in covered_dep_recovery_ids:
            continue
        if (
            (not dep.succeeded or dep.caused_incident)
            and dep.recovered_at is not None
            and dep.recovered_at >= dep.deployed_at
        ):
            recovery_hours.append((dep.recovered_at - dep.deployed_at).total_seconds() / 3600.0)
            covered_dep_recovery_ids.add(dep.deployment_id)

    # Also capture revert/hotfix recovery durations when explicit incident records were not logged.
    pr_by_num = {pr.number: pr for pr in filtered_prs}
    for pr in trunk_merged_prs:
        if not (pr.is_hotfix_or_revert and pr.reverts_pr_number is not None and pr.merged_at):
            continue
        dep_key = f"pr:{pr.reverts_pr_number}"
        if dep_key in covered_dep_recovery_ids:
            continue
        origin_pr = pr_by_num.get(pr.reverts_pr_number)
        if origin_pr is not None and origin_pr.merged_at is not None:
            t_fail = _ensure_utc(origin_pr.merged_at)
            t_fix = _ensure_utc(pr.merged_at)
            if t_fix >= t_fail:
                recovery_hours.append((t_fix - t_fail).total_seconds() / 3600.0)
                covered_dep_recovery_ids.add(dep_key)

    failed_count = min(total_deps, len(failed_dep_ids) + unlinked_period_incidents)
    cfr_pct = round((failed_count / total_deps) * 100.0, 2) if total_deps > 0 else None
    cfr_tier = _classify_cfr_tier(cfr_pct)

    mttr_mean = round(sum(recovery_hours) / len(recovery_hours), 2) if recovery_hours else None
    mttr_median = _percentile(recovery_hours, 0.50)
    mttr_tier = _classify_mttr_tier(mttr_median)

    overall_tier = _compute_overall_dora_tier((dep_freq_tier, lead_tier, cfr_tier, mttr_tier))

    return DoraMetricsReport(
        repository=clean_repo,
        period_start=start_utc,
        period_end=end_utc,
        deployment_source=source_kind,
        total_deployments=total_deps,
        successful_deployments=successful_count,
        failed_deployments=failed_count,
        deployments_per_day=round(deps_per_day, 4),
        deployments_per_week=round(deps_per_week, 2),
        deployment_frequency_tier=dep_freq_tier,
        lead_time_changes_count=len(lead_hours_samples),
        lead_time_hours_median=lead_median,
        lead_time_hours_p90=lead_p90,
        lead_time_tier=lead_tier,
        change_failure_rate_pct=cfr_pct,
        change_failure_rate_tier=cfr_tier,
        resolved_incidents_count=len(recovery_hours),
        open_incidents_count=open_incidents,
        mttr_hours_mean=mttr_mean,
        mttr_hours_median=mttr_median,
        mttr_tier=mttr_tier,
        overall_tier=overall_tier,
    )


def _classify_pr_size_bucket(total_lines: int) -> PrSizeBucket:
    if total_lines <= 50:
        return "xs"
    if total_lines <= 200:
        return "s"
    if total_lines <= 500:
        return "m"
    if total_lines <= 1000:
        return "l"
    return "xl"


def compute_pr_velocity_metrics(
    *,
    repository: str,
    period_start: datetime,
    period_end: datetime,
    pull_requests: Sequence[PullRequestLifecycleInput] = (),
    exclude_bots: bool = True,
    exclude_unmerged_drafts: bool = True,
) -> PullRequestVelocityMetrics:
    """Compute PR turnaround, review latency, size buckets, and AI review effectiveness."""
    start_utc, end_utc = _validate_period(period_start, period_end)
    period_days = max((end_utc - start_utc).total_seconds() / 86_400.0, 1.0 / 24.0)
    clean_repo = _clean_text(repository.strip() or "unknown/repo", max_len=140)

    size_dist: dict[PrSizeBucket, int] = {"xs": 0, "s": 0, "m": 0, "l": 0, "xl": 0}
    opened_count = 0
    merged_count = 0
    closed_unmerged_count = 0
    reviewed_in_period = 0

    first_review_hours: list[float] = []
    first_ai_minutes: list[float] = []
    merge_turnaround_hours: list[float] = []
    cycle_counts: list[int] = []

    findings_detected = 0
    findings_fixed = 0
    auto_approved_count = 0

    for pr in pull_requests:
        if exclude_bots and _is_bot(pr.author_login):
            continue
        if exclude_unmerged_drafts and pr.is_draft and not pr.merged:
            continue

        created_ts = _ensure_utc(pr.created_at)
        merged_ts = _ensure_utc(pr.merged_at) if (pr.merged and pr.merged_at) else None
        closed_ts = _ensure_utc(pr.closed_at) if pr.closed_at else None

        candidates_review: list[datetime] = []
        if pr.first_review_at is not None:
            candidates_review.append(_ensure_utc(pr.first_review_at))
        if pr.first_ai_review_at is not None:
            candidates_review.append(_ensure_utc(pr.first_ai_review_at))
        earliest_review = min(candidates_review) if candidates_review else None

        opened_in_window = start_utc <= created_ts < end_utc
        merged_in_window = merged_ts is not None and (start_utc <= merged_ts < end_utc)
        closed_in_window = (
            not pr.merged and closed_ts is not None and (start_utc <= closed_ts < end_utc)
        )
        reviewed_in_window = earliest_review is not None and (
            start_utc <= earliest_review < end_utc
        )

        if not (opened_in_window or merged_in_window or closed_in_window or reviewed_in_window):
            continue

        if opened_in_window:
            opened_count += 1
        if merged_in_window and merged_ts is not None:
            merged_count += 1
            merge_turnaround_hours.append(
                max(0.0, (merged_ts - created_ts).total_seconds() / 3600.0)
            )
            cycle_counts.append(max(0, int(pr.review_cycles)))
            if pr.auto_approved:
                auto_approved_count += 1
        if closed_in_window:
            closed_unmerged_count += 1
        if reviewed_in_window:
            reviewed_in_period += 1

        # Size and AI findings counted across active PRs touched in the window.
        total_churn = max(0, int(pr.additions)) + max(0, int(pr.deletions))
        size_dist[_classify_pr_size_bucket(total_churn)] += 1
        findings_detected += max(0, int(pr.ai_findings_total))
        findings_fixed += min(
            max(0, int(pr.ai_findings_total)),
            max(0, int(pr.ai_findings_fixed)),
        )

        if earliest_review is not None and (opened_in_window or reviewed_in_window):
            first_review_hours.append(
                max(0.0, (earliest_review - created_ts).total_seconds() / 3600.0)
            )
        if pr.first_ai_review_at is not None:
            ai_ts = _ensure_utc(pr.first_ai_review_at)
            if opened_in_window or (start_utc <= ai_ts < end_utc):
                first_ai_minutes.append(max(0.0, (ai_ts - created_ts).total_seconds() / 60.0))

    avg_cycles = (sum(cycle_counts) / len(cycle_counts)) if cycle_counts else 0.0
    fix_rate = (
        round((findings_fixed / findings_detected) * 100.0, 1) if findings_detected > 0 else None
    )
    auto_approve_rate = (
        round((auto_approved_count / merged_count) * 100.0, 1) if merged_count > 0 else None
    )

    return PullRequestVelocityMetrics(
        repository=clean_repo,
        period_start=start_utc,
        period_end=end_utc,
        opened_prs=opened_count,
        merged_prs=merged_count,
        closed_unmerged_prs=closed_unmerged_count,
        reviews_per_day=round(reviewed_in_period / period_days, 2),
        time_to_first_review_hours_median=_percentile(first_review_hours, 0.50),
        time_to_first_review_hours_p90=_percentile(first_review_hours, 0.90),
        time_to_first_ai_review_minutes_median=_percentile(first_ai_minutes, 0.50),
        merge_turnaround_hours_median=_percentile(merge_turnaround_hours, 0.50),
        merge_turnaround_hours_p90=_percentile(merge_turnaround_hours, 0.90),
        average_review_cycles=round(avg_cycles, 2),
        pr_size_distribution=size_dist,
        ai_findings_detected=findings_detected,
        ai_findings_fixed=findings_fixed,
        ai_fix_resolution_rate_pct=fix_rate,
        auto_approved_prs=auto_approved_count,
        auto_approval_rate_pct=auto_approve_rate,
    )


def compute_digest_schedule_window(
    now: datetime,
    *,
    cadence: DigestCadenceKind = "weekly",
    day_of_week: int = 0,
    hour_utc: int = 9,
) -> tuple[bool, str, datetime, datetime]:
    """Evaluate whether a scheduled digest is due at ``now`` and return ``(due, period_key, start, end)``.

    ``day_of_week`` uses ``0=Monday .. 6=Sunday`` (matching ``datetime.weekday()``).
    When ``due`` is True, ``[window_start, window_end)`` covers the completed
    reporting window ending at today's ``hour_utc:00:00 UTC`` cutoff.
    """
    if not (0 <= day_of_week <= 6):
        raise ValueError("day_of_week must be in 0..6")
    if not (0 <= hour_utc <= 23):
        raise ValueError("hour_utc must be in 0..23")

    now_utc = _ensure_utc(now)
    cutoff = now_utc.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
    past_hour = now_utc >= cutoff

    if cadence == "daily":
        period_key = f"daily-{cutoff.strftime('%Y-%m-%d')}"
        return (past_hour, period_key, cutoff - timedelta(days=1), cutoff)

    if cadence == "weekly":
        iso_year, iso_week, _ = cutoff.isocalendar()
        period_key = f"weekly-{iso_year}-W{iso_week:02d}"
        is_target_day = cutoff.weekday() == day_of_week
        return (is_target_day and past_hour, period_key, cutoff - timedelta(days=7), cutoff)

    if cadence == "biweekly":
        iso_year, iso_week, _ = cutoff.isocalendar()
        biweek_index = (iso_week - 1) // 2 + 1
        is_even_boundary = (iso_week % 2) == 1
        period_key = f"biweekly-{iso_year}-B{biweek_index:02d}"
        is_target_day = cutoff.weekday() == day_of_week and is_even_boundary
        return (is_target_day and past_hour, period_key, cutoff - timedelta(days=14), cutoff)

    if cadence == "monthly":
        # First occurrence of ``day_of_week`` in the month (days 1..7); reports exact previous calendar month.
        is_first_target_weekday = (cutoff.weekday() == day_of_week) and (1 <= cutoff.day <= 7)
        period_key = f"monthly-{cutoff.strftime('%Y-%m')}"
        prev_month_end = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        prev_month_anchor = (prev_month_end - timedelta(days=1)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        return (
            is_first_target_weekday and past_hour,
            period_key,
            prev_month_anchor,
            prev_month_end,
        )

    raise ValueError(f"Unsupported digest cadence: {cadence!r}")


def _fmt_opt(val: float | None, suffix: str = "") -> str:
    if val is None:
        return "n/a"
    return f"{val:.1f}{suffix}"


def build_slack_digest_payload(report: DigestReport) -> dict[str, Any]:
    """Build a Slack Block Kit JSON payload with ``mrkdwn`` injection protection."""
    repo_safe = _escape_slack_mrkdwn(report.repository, max_len=90)
    repo_plain = _clean_text(report.repository, max_len=90).replace("<", "[").replace(">", "]")
    header_text = _clean_text(
        f"OpenRabbit Engineering Digest: {repo_plain} ({report.period_key})",
        max_len=148,
    )
    fallback_mrkdwn = _escape_slack_mrkdwn(
        f"OpenRabbit Engineering Digest: {report.repository} ({report.period_key})",
        max_len=148,
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": header_text, "emoji": False},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"*Repository:* `{repo_safe}` | *Cadence:* `{report.cadence}` | "
                        f"*Window:* `{report.period_start.strftime('%Y-%m-%d %H:%M UTC')}` to "
                        f"`{report.period_end.strftime('%Y-%m-%d %H:%M UTC')}`"
                    ),
                }
            ],
        },
    ]

    if report.dora is not None:
        d = report.dora
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*DORA Scorecard* (Overall Tier: `{d.overall_tier.upper()}`)",
                },
                "fields": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*Deployment Frequency*\n"
                            f"`{d.deployments_per_week:.2f}/wk` ({d.successful_deployments} prod) "
                            f"[`{d.deployment_frequency_tier}`]"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*Lead Time for Changes*\n"
                            f"Median `{_fmt_opt(d.lead_time_hours_median, 'h')}` | "
                            f"P90 `{_fmt_opt(d.lead_time_hours_p90, 'h')}` [`{d.lead_time_tier}`]"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*Change Failure Rate*\n"
                            f"`{_fmt_opt(d.change_failure_rate_pct, '%')}` "
                            f"({d.failed_deployments}/{d.total_deployments}) "
                            f"[`{d.change_failure_rate_tier}`]"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*MTTR (Recovery Time)*\n"
                            f"Median `{_fmt_opt(d.mttr_hours_median, 'h')}` "
                            f"({d.resolved_incidents_count} resolved, {d.open_incidents_count} open) "
                            f"[`{d.mttr_tier}`]"
                        ),
                    },
                ],
            }
        )

    if report.velocity is not None:
        v = report.velocity
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*PR Turnaround & AI Review Velocity*"},
                "fields": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*PR Throughput*\nOpened `{v.opened_prs}` | "
                            f"Merged `{v.merged_prs}` | Velocity `{v.reviews_per_day:.2f}/day`"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*First Review / Merge Cycle*\n"
                            f"1st Review `{_fmt_opt(v.time_to_first_review_hours_median, 'h')}` | "
                            f"Merge `{_fmt_opt(v.merge_turnaround_hours_median, 'h')}`"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*AI Review Findings*\n"
                            f"Fixed `{v.ai_findings_fixed}/{v.ai_findings_detected}` "
                            f"(`{_fmt_opt(v.ai_fix_resolution_rate_pct, '%')}`)"
                        ),
                    },
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*Approvability*\n"
                            f"Auto-approved `{v.auto_approved_prs}/{v.merged_prs}` "
                            f"(`{_fmt_opt(v.auto_approval_rate_pct, '%')}`)"
                        ),
                    },
                ],
            }
        )

    if report.executive_status is not None and report.executive_status.enabled:
        es = report.executive_status
        safe_exec = _escape_slack_mrkdwn(es.executive_summary, max_len=1200)
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Executive Status Summary*\n{safe_exec}",
                },
            }
        )

    return {
        "text": fallback_mrkdwn,
        "blocks": blocks,
    }


def build_discord_digest_payload(report: DigestReport) -> dict[str, Any]:
    """Build a Discord Webhook Embed payload with ``allowed_mentions`` disabled."""
    tier_colors: dict[str, int] = {
        "elite": 0x10B981,
        "high": 0x3B82F6,
        "medium": 0xF59E0B,
        "low": 0xEF4444,
        "insufficient_data": 0x6B7280,
    }
    overall_tier = report.dora.overall_tier if report.dora is not None else "insufficient_data"
    color = tier_colors.get(overall_tier, 0x6B7280)

    title = _clean_text(
        f"OpenRabbit Digest: {report.repository} ({report.period_key})",
        max_len=240,
    )
    description = ""
    if report.executive_status is not None and report.executive_status.enabled:
        description = _clean_text(report.executive_status.executive_summary, max_len=2000)
    else:
        description = (
            f"Reporting window {report.period_start.strftime('%Y-%m-%d %H:%M UTC')} "
            f"to {report.period_end.strftime('%Y-%m-%d %H:%M UTC')}."
        )

    fields: list[dict[str, Any]] = []
    if report.dora is not None:
        d = report.dora
        fields.extend(
            [
                {
                    "name": "DORA Overall Tier",
                    "value": f"`{d.overall_tier.upper()}` (source: `{d.deployment_source}`)",
                    "inline": True,
                },
                {
                    "name": "Deployment Frequency",
                    "value": f"`{d.deployments_per_week:.2f}/wk` (`{d.deployment_frequency_tier}`)",
                    "inline": True,
                },
                {
                    "name": "Lead Time (Median / P90)",
                    "value": (
                        f"`{_fmt_opt(d.lead_time_hours_median, 'h')}` / "
                        f"`{_fmt_opt(d.lead_time_hours_p90, 'h')}` (`{d.lead_time_tier}`)"
                    ),
                    "inline": True,
                },
                {
                    "name": "Change Failure Rate",
                    "value": (
                        f"`{_fmt_opt(d.change_failure_rate_pct, '%')}` "
                        f"(`{d.change_failure_rate_tier}`)"
                    ),
                    "inline": True,
                },
                {
                    "name": "MTTR (Median)",
                    "value": (
                        f"`{_fmt_opt(d.mttr_hours_median, 'h')}` "
                        f"({d.resolved_incidents_count} resolved, `{d.mttr_tier}`)"
                    ),
                    "inline": True,
                },
            ]
        )

    if report.velocity is not None:
        v = report.velocity
        fields.extend(
            [
                {
                    "name": "PR Throughput",
                    "value": f"Opened `{v.opened_prs}` | Merged `{v.merged_prs}`",
                    "inline": True,
                },
                {
                    "name": "Review & Merge Latency",
                    "value": (
                        f"1st Review `{_fmt_opt(v.time_to_first_review_hours_median, 'h')}` | "
                        f"Merge `{_fmt_opt(v.merge_turnaround_hours_median, 'h')}`"
                    ),
                    "inline": True,
                },
                {
                    "name": "AI Findings & Approvability",
                    "value": (
                        f"Fixed `{v.ai_findings_fixed}/{v.ai_findings_detected}` | "
                        f"Auto-approved `{v.auto_approved_prs}`"
                    ),
                    "inline": True,
                },
            ]
        )

    return {
        "content": title,
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": title,
                "description": description,
                "color": color,
                "fields": fields[:25],
                "timestamp": report.period_end.isoformat(),
            }
        ],
    }


def _is_forbidden_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    check_addr: ipaddress.IPv4Address | ipaddress.IPv6Address = addr
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        check_addr = addr.ipv4_mapped
    return bool(
        check_addr.is_private
        or check_addr.is_loopback
        or check_addr.is_link_local
        or check_addr.is_multicast
        or check_addr.is_reserved
        or check_addr.is_unspecified
    )


def validate_digest_webhook_url(
    url: str,
    *,
    allow_private_hosts: bool = False,
    resolve_dns: bool = True,
) -> str:
    """Validate an incoming Slack/Discord webhook URL against SSRF and scheme rules."""
    stripped = (url or "").strip()
    if not stripped or any(ch in stripped for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError("Digest webhook URL must be a non-empty single-line URL")

    parsed = urlsplit(stripped)
    if parsed.scheme.lower() != "https":
        raise ValueError("Digest webhook URL must use https://")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Digest webhook URL cannot embed userinfo credentials")

    host = (parsed.hostname or "").strip().lower()
    if not host or "%" in host:
        raise ValueError("Digest webhook URL must include a valid hostname without zone specifiers")

    if not allow_private_hosts:
        if host == "localhost" or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
            raise ValueError("Digest webhook URL cannot target localhost or internal domains")

        try:
            literal_ip = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
            if re.fullmatch(r"[0-9.]+|0x[0-9a-f.]+", host):
                raise ValueError(
                    "Digest webhook URL cannot use non-canonical numeric IPv4 encodings"
                ) from None

        if literal_ip is not None:
            if _is_forbidden_ip(literal_ip):
                raise ValueError(
                    "Digest webhook URL cannot target private or loopback IP addresses"
                )
        elif resolve_dns:
            port = parsed.port or 443
            try:
                addr_infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
            except socket.gaierror as exc:
                raise ValueError("Digest webhook hostname failed DNS resolution") from exc
            if not addr_infos:
                raise ValueError("Digest webhook hostname returned no DNS addresses")
            for info in addr_infos:
                raw_ip = info[4][0]
                resolved_ip = ipaddress.ip_address(raw_ip)
                if _is_forbidden_ip(resolved_ip):
                    raise ValueError(
                        "Digest webhook hostname resolved to a private or loopback IP address"
                    )

    return stripped


def _sanitize_delivery_error(raw_error: str) -> str:
    """Redact any embedded webhook URLs (which carry bearer tokens) from error text."""
    redacted = _URL_TOKEN_REDACT_RE.sub("[REDACTED_WEBHOOK_URL]", raw_error or "")
    return _clean_text(redacted, max_len=240)


class DigestDeliveryStore:
    """SQLite ledger ensuring each scheduled digest period is delivered at most once."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS digest_deliveries (
                    repository TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    period_key TEXT NOT NULL,
                    delivered INTEGER NOT NULL,
                    status_code INTEGER,
                    error_summary TEXT,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (repository, channel, cadence, period_key)
                )
                """)

    def has_delivered(
        self,
        *,
        repository: str,
        channel: DigestChannel,
        cadence: DigestCadenceKind,
        period_key: str,
    ) -> bool:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT delivered FROM digest_deliveries
                WHERE repository = ? AND channel = ? AND cadence = ? AND period_key = ?
                """,
                (repository.strip(), channel, cadence, period_key.strip()),
            ).fetchone()
            return bool(row is not None and int(row["delivered"]) == 1)

    def record_outcome(
        self,
        *,
        repository: str,
        cadence: DigestCadenceKind,
        outcome: DigestDeliveryOutcome,
        recorded_at: datetime | None = None,
    ) -> None:
        ts = _ensure_utc(recorded_at or datetime.now(UTC)).isoformat()
        safe_err = _sanitize_delivery_error(outcome.error or "") if outcome.error else None
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO digest_deliveries (
                    repository, channel, cadence, period_key,
                    delivered, status_code, error_summary, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repository, channel, cadence, period_key) DO UPDATE SET
                    delivered = excluded.delivered,
                    status_code = excluded.status_code,
                    error_summary = excluded.error_summary,
                    recorded_at = excluded.recorded_at
                """,
                (
                    repository.strip(),
                    outcome.channel,
                    cadence,
                    outcome.period_key.strip(),
                    1 if outcome.delivered else 0,
                    outcome.status_code,
                    safe_err,
                    ts,
                ),
            )


class DigestDeliveryService:
    """Async Slack & Discord scheduled digest publisher with SSRF and idempotency guards."""

    def __init__(
        self,
        *,
        store: DigestDeliveryStore | None = None,
        http_client: httpx.AsyncClient | None = None,
        allow_private_hosts: bool = False,
        timeout_seconds: float = 15.0,
        resolve_dns: bool | None = None,
    ) -> None:
        self._store = store
        self._http_client = http_client
        self._allow_private_hosts = allow_private_hosts
        self._timeout_seconds = timeout_seconds
        self._resolve_dns = (http_client is None) if resolve_dns is None else resolve_dns

    async def publish_digest(
        self,
        report: DigestReport,
        *,
        slack_webhook_url: str | None = None,
        discord_webhook_url: str | None = None,
        force: bool = False,
    ) -> tuple[DigestDeliveryOutcome, ...]:
        """Publish ``report`` to configured Slack and/or Discord incoming webhooks."""
        targets: list[tuple[DigestChannel, str, Mapping[str, Any]]] = []
        if slack_webhook_url and slack_webhook_url.strip():
            targets.append(("slack", slack_webhook_url.strip(), build_slack_digest_payload(report)))
        if discord_webhook_url and discord_webhook_url.strip():
            targets.append(
                ("discord", discord_webhook_url.strip(), build_discord_digest_payload(report))
            )

        if not targets:
            return ()

        outcomes: list[DigestDeliveryOutcome] = []
        if self._http_client is not None:
            for channel, url, payload in targets:
                outcomes.append(
                    await self._deliver_one(
                        client=self._http_client,
                        report=report,
                        channel=channel,
                        raw_url=url,
                        payload=payload,
                        force=force,
                    )
                )
        else:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as owned_client:
                for channel, url, payload in targets:
                    outcomes.append(
                        await self._deliver_one(
                            client=owned_client,
                            report=report,
                            channel=channel,
                            raw_url=url,
                            payload=payload,
                            force=force,
                        )
                    )
        return tuple(outcomes)

    async def _deliver_one(
        self,
        *,
        client: httpx.AsyncClient,
        report: DigestReport,
        channel: DigestChannel,
        raw_url: str,
        payload: Mapping[str, Any],
        force: bool,
    ) -> DigestDeliveryOutcome:
        if (
            not force
            and self._store is not None
            and self._store.has_delivered(
                repository=report.repository,
                channel=channel,
                cadence=report.cadence,
                period_key=report.period_key,
            )
        ):
            return DigestDeliveryOutcome(
                channel=channel,
                period_key=report.period_key,
                delivered=False,
                skipped_duplicate=True,
            )

        try:
            validated_url = validate_digest_webhook_url(
                raw_url,
                allow_private_hosts=self._allow_private_hosts,
                resolve_dns=self._resolve_dns,
            )
        except ValueError as exc:
            outcome = DigestDeliveryOutcome(
                channel=channel,
                period_key=report.period_key,
                delivered=False,
                error=_sanitize_delivery_error(str(exc)),
            )
            if self._store is not None:
                self._store.record_outcome(
                    repository=report.repository,
                    cadence=report.cadence,
                    outcome=outcome,
                )
            return outcome

        try:
            response = await client.post(
                validated_url,
                json=dict(payload),
                follow_redirects=False,
            )
            status_code = response.status_code
            if 200 <= status_code < 300:
                outcome = DigestDeliveryOutcome(
                    channel=channel,
                    period_key=report.period_key,
                    delivered=True,
                    status_code=status_code,
                )
            elif 300 <= status_code < 400:
                outcome = DigestDeliveryOutcome(
                    channel=channel,
                    period_key=report.period_key,
                    delivered=False,
                    status_code=status_code,
                    error=f"Refused HTTP {status_code} redirect from digest webhook",
                )
            else:
                outcome = DigestDeliveryOutcome(
                    channel=channel,
                    period_key=report.period_key,
                    delivered=False,
                    status_code=status_code,
                    error=f"Webhook returned HTTP {status_code}",
                )
        except httpx.HTTPError as exc:
            outcome = DigestDeliveryOutcome(
                channel=channel,
                period_key=report.period_key,
                delivered=False,
                error=_sanitize_delivery_error(f"{type(exc).__name__}: {exc}"),
            )

        if self._store is not None:
            self._store.record_outcome(
                repository=report.repository,
                cadence=report.cadence,
                outcome=outcome,
            )
        return outcome
