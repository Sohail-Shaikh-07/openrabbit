"""Multi-agent review system (Phase 4).

Agents are organized as small, single-responsibility modules orchestrated via
LangGraph. The coordinator fans out work to specialized review agents in
parallel and merges their findings before ranking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agents.architecture import ArchitectureAgent
from agents.base import BaseReviewAgent
from agents.bugs import BugDetectionAgent
from agents.coordinator import CoordinatorGraph
from agents.critic import (
    ConfidenceAssessment,
    CriticRejectedFinding,
    CriticReport,
    SelfReflectionCritic,
    compute_confidence_assessment,
)
from agents.factory import (
    MissingModelAPIKeyError,
    MissingModelBaseURLError,
    UnsupportedModelProviderError,
    build_llm_client,
    build_review_agents,
)
from agents.llm import LLMClient, OllamaClient, OpenAIClient, OpenAICompatibleClient
from agents.models import AgentResult, Finding, ReviewState, Severity
from agents.performance import PerformanceAgent
from agents.security import SecurityAgent
from agents.test_coverage import TestCoverageAgent

if TYPE_CHECKING:
    from agents.finishing_touches import (
        FailingCIDiagnosticSummary,
        FinishingTouchesAgent,
        FinishingTouchKind,
        UndocumentedPythonSymbol,
        build_finishing_touches_agent,
        collect_failing_ci_diagnostics,
        discover_missing_python_docstrings,
        infer_target_test_path,
        insert_python_docstrings,
        is_recognized_test_path,
    )
    from agents.fix_agent import (
        CIReadinessEvaluation,
        GeneratedFilePatch,
        RefCIReadiness,
        SandboxedFixAgent,
        SandboxVerificationReport,
        apply_line_range_replacement,
        build_sandboxed_fix_handler,
        evaluate_ref_ci_readiness,
        relocate_line_span_if_shifted,
        validate_safe_fix_rel_path,
        verify_files_in_sandbox,
    )

_FIX_AGENT_EXPORTS = frozenset(
    {
        "CIReadinessEvaluation",
        "GeneratedFilePatch",
        "RefCIReadiness",
        "SandboxVerificationReport",
        "SandboxedFixAgent",
        "apply_line_range_replacement",
        "build_sandboxed_fix_handler",
        "evaluate_ref_ci_readiness",
        "relocate_line_span_if_shifted",
        "validate_safe_fix_rel_path",
        "verify_files_in_sandbox",
    }
)


_FINISHING_TOUCHES_EXPORTS = frozenset(
    {
        "FailingCIDiagnosticSummary",
        "FinishingTouchKind",
        "FinishingTouchesAgent",
        "UndocumentedPythonSymbol",
        "build_finishing_touches_agent",
        "collect_failing_ci_diagnostics",
        "discover_missing_python_docstrings",
        "infer_target_test_path",
        "insert_python_docstrings",
        "is_recognized_test_path",
    }
)


def __getattr__(name: str) -> Any:
    if name in _FIX_AGENT_EXPORTS:
        from agents import fix_agent

        return getattr(fix_agent, name)
    if name in _FINISHING_TOUCHES_EXPORTS:
        from agents import finishing_touches

        return getattr(finishing_touches, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AgentResult",
    "ArchitectureAgent",
    "BaseReviewAgent",
    "BugDetectionAgent",
    "CIReadinessEvaluation",
    "ConfidenceAssessment",
    "CoordinatorGraph",
    "CriticRejectedFinding",
    "CriticReport",
    "FailingCIDiagnosticSummary",
    "Finding",
    "FinishingTouchKind",
    "FinishingTouchesAgent",
    "GeneratedFilePatch",
    "LLMClient",
    "MissingModelAPIKeyError",
    "MissingModelBaseURLError",
    "OllamaClient",
    "OpenAIClient",
    "OpenAICompatibleClient",
    "PerformanceAgent",
    "RefCIReadiness",
    "ReviewState",
    "SandboxVerificationReport",
    "SandboxedFixAgent",
    "SecurityAgent",
    "SelfReflectionCritic",
    "Severity",
    "TestCoverageAgent",
    "UndocumentedPythonSymbol",
    "UnsupportedModelProviderError",
    "apply_line_range_replacement",
    "build_finishing_touches_agent",
    "build_llm_client",
    "build_review_agents",
    "build_sandboxed_fix_handler",
    "collect_failing_ci_diagnostics",
    "compute_confidence_assessment",
    "discover_missing_python_docstrings",
    "evaluate_ref_ci_readiness",
    "infer_target_test_path",
    "insert_python_docstrings",
    "is_recognized_test_path",
    "relocate_line_span_if_shifted",
    "validate_safe_fix_rel_path",
    "verify_files_in_sandbox",
]
