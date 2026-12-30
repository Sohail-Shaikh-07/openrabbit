"""OpenRabbit Executive Status, Release Ref Pattern, and Engineering Analytics engine."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from analytics.executive_status import (
        COMMIT_FOCUS_CATEGORIES,
        DEFAULT_RELEASE_REF_PATTERNS,
        MAX_REPORT_INTERVAL_DAYS,
        ActivityCommitInput,
        ActivityPullRequestInput,
        CommitSummaryItem,
        ContributorStatistics,
        EffortMode,
        ExecutiveStatusReport,
        FocusBreakdown,
        FocusCategory,
        PeriodComparison,
        ReleaseRefKind,
        ReleaseRefRecord,
        ReleaseWindowSummary,
        SupportsAsyncGenerate,
        WorkstreamArea,
        build_executive_status_report,
        classify_commit_focus,
        classify_release_refs,
        estimate_commit_person_minutes,
        infer_workstream_areas,
        matches_release_ref,
        normalize_git_ref,
        partition_by_release_windows,
        refine_executive_report_with_llm,
        render_executive_status_markdown,
        summarize_commits,
    )

__all__ = [
    "COMMIT_FOCUS_CATEGORIES",
    "DEFAULT_RELEASE_REF_PATTERNS",
    "MAX_REPORT_INTERVAL_DAYS",
    "ActivityCommitInput",
    "ActivityPullRequestInput",
    "CommitSummaryItem",
    "ContributorStatistics",
    "EffortMode",
    "ExecutiveStatusReport",
    "FocusBreakdown",
    "FocusCategory",
    "PeriodComparison",
    "ReleaseRefKind",
    "ReleaseRefRecord",
    "ReleaseWindowSummary",
    "SupportsAsyncGenerate",
    "WorkstreamArea",
    "build_executive_status_report",
    "classify_commit_focus",
    "classify_release_refs",
    "estimate_commit_person_minutes",
    "infer_workstream_areas",
    "matches_release_ref",
    "normalize_git_ref",
    "partition_by_release_windows",
    "refine_executive_report_with_llm",
    "render_executive_status_markdown",
    "summarize_commits",
]

_EXECUTIVE_STATUS_EXPORTS = frozenset(__all__)


def __getattr__(name: str) -> Any:
    if name in _EXECUTIVE_STATUS_EXPORTS:
        module = importlib.import_module("analytics.executive_status")
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(__all__))
