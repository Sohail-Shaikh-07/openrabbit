"""GitHub Check Runs publisher for Correctness, Security/Quality, and Approvability (OP-179).

Publishes structured GitHub Check Runs inspired by Macroscope, CodeRabbit,
CodeAnt AI, and SonarQube ALM Check Run decoration:

* ``OpenRabbit - Correctness``: bug, architecture, performance, test, and style
  findings with inline annotations and PR confidence score summary.
* ``OpenRabbit - Security & Quality Gate``: security findings combined with
  deterministic local quality-gate tool results (SonarQube / CodeAnt style).
* ``OpenRabbit - Approvability``: low-risk auto-approval eligibility verdict
  with Preview Mode support (never blocks human merges when ineligible).
* Custom Check Run Agents: per-agent check runs with configurable ``failure``
  or ``neutral`` conclusions.

Handles GitHub's strict REST API constraints automatically:
* Batches >50 annotations across sequential ``PATCH /check-runs/{id}`` calls.
* Bounds ``title`` (<=255 chars) and ``summary``/``text`` (<=65,535 chars).
* Normalizes file-level findings (``line <= 0``) to ``start_line=1, end_line=1``.
* Degrades gracefully without failing reviews on ``403`` when running in
  legacy PAT mode (unless ``strict=True``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from agents.critic import ConfidenceAssessment
from agents.models import Finding, Severity
from cli.logging import get_logger
from github_.client import GitHubAPIError, GitHubClient
from github_.inline_replies import safe_inline_repo_path
from github_.models import (
    CheckAnnotationLevel,
    CheckRun,
    CheckRunAction,
    CheckRunAnnotation,
    CheckRunConclusion,
    CheckRunOutput,
)
from quality.models import ToolDiagnostic, ToolRunResult, ToolStatus
from ranking.ranker import RankedFinding

if TYPE_CHECKING:
    from security_engine.quality_gates import ComplianceReport, QualityGateEvaluation

_log = get_logger(__name__)

CHECK_NAME_CORRECTNESS = "OpenRabbit - Correctness"
CHECK_NAME_SECURITY_QUALITY = "OpenRabbit - Security & Quality Gate"
CHECK_NAME_APPROVABILITY = "OpenRabbit - Approvability"

ACTION_ID_GENERATE_TESTS = "generate_tests"
ACTION_ID_GENERATE_DOCSTRINGS = "generate_docstrings"
ACTION_ID_FIX_CI = "fix_ci"

MAX_ANNOTATIONS_PER_BATCH = 50
MAX_TITLE_CHARS = 250
MAX_OUTPUT_CHARS = 65_000

_FAILED_TOOL_STATUSES = frozenset({ToolStatus.failed, ToolStatus.timed_out, ToolStatus.error})


@dataclass(frozen=True)
class CheckRunSpec:
    """Complete specification for one completed GitHub Check Run."""

    name: str
    conclusion: CheckRunConclusion
    title: str
    summary: str
    text: str | None = None
    annotations: tuple[CheckRunAnnotation, ...] = ()
    actions: tuple[CheckRunAction, ...] = ()
    external_id: str | None = None
    details_url: str | None = None


def build_finishing_touch_actions(*, include_fix_ci: bool = True) -> tuple[CheckRunAction, ...]:
    """Return GitHub Check Run action buttons for Finishing Touches workflows (OP-195)."""
    actions = [
        CheckRunAction(
            label="Generate Tests",
            description="Open a Fix PR with unit tests",
            identifier=ACTION_ID_GENERATE_TESTS,
        ),
        CheckRunAction(
            label="Add Docstrings",
            description="Open a Fix PR with docstrings",
            identifier=ACTION_ID_GENERATE_DOCSTRINGS,
        ),
    ]
    if include_fix_ci:
        actions.append(
            CheckRunAction(
                label="Fix CI Failure",
                description="Diagnose and fix failing checks",
                identifier=ACTION_ID_FIX_CI,
            )
        )
    return tuple(actions)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    suffix = "... (truncated)"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)] + suffix


def _unwrap_findings(items: Sequence[Finding | RankedFinding]) -> list[Finding]:
    return [item.finding if isinstance(item, RankedFinding) else item for item in items]


def _severity_to_annotation_level(severity: Severity) -> CheckAnnotationLevel:
    if severity >= Severity.high:
        return "failure"
    if severity == Severity.medium:
        return "warning"
    return "notice"


def _diagnostic_level(raw_severity: str) -> CheckAnnotationLevel:
    normalized = raw_severity.strip().lower()
    if normalized in {"error", "critical", "high", "fatal"}:
        return "failure"
    if normalized in {"warning", "warn", "medium"}:
        return "warning"
    return "notice"


def finding_to_annotation(finding: Finding) -> CheckRunAnnotation | None:
    """Convert a review :class:`Finding` into a GitHub :class:`CheckRunAnnotation`."""
    path = safe_inline_repo_path(finding.file)
    if path is None:
        return None
    line = finding.line if finding.line >= 1 else 1
    title = _truncate(f"[{finding.severity.name.upper()}] {finding.title}", MAX_TITLE_CHARS)
    message_body = f"{finding.reason.strip()}\n\nSuggestion: {finding.suggestion.strip()}"
    raw_details = _truncate(finding.fix.strip(), MAX_OUTPUT_CHARS) if finding.fix.strip() else None
    return CheckRunAnnotation(
        path=path,
        start_line=line,
        end_line=line,
        annotation_level=_severity_to_annotation_level(finding.severity),
        title=title,
        message=_truncate(message_body, MAX_OUTPUT_CHARS),
        raw_details=raw_details,
    )


def diagnostic_to_annotation(
    tool: str,
    diagnostic: ToolDiagnostic,
) -> CheckRunAnnotation | None:
    """Convert a quality-gate :class:`ToolDiagnostic` into a :class:`CheckRunAnnotation`."""
    path = safe_inline_repo_path(diagnostic.file)
    if path is None:
        return None
    line = diagnostic.line if diagnostic.line >= 1 else 1
    code_suffix = f" ({diagnostic.code})" if diagnostic.code.strip() else ""
    title = _truncate(f"[{tool}]{code_suffix} {diagnostic.severity.upper()}", MAX_TITLE_CHARS)
    column = diagnostic.column if diagnostic.column >= 1 else None
    return CheckRunAnnotation(
        path=path,
        start_line=line,
        end_line=line,
        start_column=column,
        end_column=column,
        annotation_level=_diagnostic_level(diagnostic.severity),
        title=title,
        message=_truncate(diagnostic.message.strip() or f"{tool} diagnostic", MAX_OUTPUT_CHARS),
    )


def _format_findings_markdown_table(findings: Sequence[Finding]) -> str:
    if not findings:
        return ""
    rows = [
        "| Severity | Category | Location | Finding |",
        "|---|---|---|---|",
    ]
    for f in findings[:100]:
        loc = f"`{f.file}:{f.line}`" if f.line > 0 else f"`{f.file}`"
        safe_title = f.title.replace("|", "\\|").replace("\n", " ").strip()
        rows.append(f"| **{f.severity.name.upper()}** | `{f.category}` | {loc} | {safe_title} |")
    if len(findings) > 100:
        rows.append(f"\n*...and {len(findings) - 100} additional findings.*")
    return "\n".join(rows)


def build_correctness_check_spec(
    findings: Sequence[Finding | RankedFinding],
    *,
    confidence: ConfidenceAssessment | None = None,
    blocking_severity: Severity | None = Severity.high,
    include_security: bool = False,
    check_name: str = CHECK_NAME_CORRECTNESS,
    external_id: str | None = None,
) -> CheckRunSpec:
    """Build the ``OpenRabbit - Correctness`` Check Run specification."""
    all_findings = _unwrap_findings(findings)
    scoped = [
        f for f in all_findings if include_security or f.category.strip().lower() != "security"
    ]
    annotations = tuple(
        ann for ann in (finding_to_annotation(f) for f in scoped) if ann is not None
    )

    if not scoped:
        conclusion: CheckRunConclusion = "success"
        title = "No correctness issues detected"
    elif blocking_severity is not None and any(f.severity >= blocking_severity for f in scoped):
        conclusion = "failure"
        blocking_cnt = sum(1 for f in scoped if f.severity >= blocking_severity)
        title = (
            f"{blocking_cnt} blocking issue{'s' if blocking_cnt != 1 else ''} "
            f"({len(scoped)} total)"
        )
    else:
        conclusion = "neutral"
        title = f"{len(scoped)} non-blocking finding{'s' if len(scoped) != 1 else ''}"

    summary_parts: list[str] = ["### OpenRabbit Correctness Summary"]
    if confidence is not None:
        summary_parts.append(
            f"- **Merge Confidence**: `{confidence.score}/{confidence.max_score}` "
            f"(`{confidence.merge_risk}` risk) - {confidence.rationale}"
        )
    if not scoped:
        summary_parts.append("- **Findings**: 0 correctness issues found in changed code.")
    else:
        counts = {
            sev.name: sum(1 for f in scoped if f.severity == sev)
            for sev in (Severity.critical, Severity.high, Severity.medium, Severity.low)
        }
        breakdown = ", ".join(f"{k}: {v}" for k, v in counts.items() if v > 0)
        summary_parts.append(f"- **Findings**: **{len(scoped)}** ({breakdown})")
        summary_parts.append("")
        summary_parts.append(_format_findings_markdown_table(scoped))

    return CheckRunSpec(
        name=check_name,
        conclusion=conclusion,
        title=_truncate(title, MAX_TITLE_CHARS),
        summary=_truncate("\n".join(summary_parts), MAX_OUTPUT_CHARS),
        annotations=annotations,
        external_id=external_id,
    )


def build_security_quality_check_spec(
    findings: Sequence[Finding | RankedFinding],
    quality_results: Sequence[ToolRunResult] = (),
    *,
    blocking_severity: Severity | None = Severity.high,
    quality_gate: QualityGateEvaluation | None = None,
    compliance_report: ComplianceReport | None = None,
    check_name: str = CHECK_NAME_SECURITY_QUALITY,
    external_id: str | None = None,
) -> CheckRunSpec:
    """Build the ``OpenRabbit - Security & Quality Gate`` Check Run specification."""
    sec_findings = [
        f for f in _unwrap_findings(findings) if f.category.strip().lower() == "security"
    ]
    failed_tools = [r for r in quality_results if r.status in _FAILED_TOOL_STATUSES]
    unavailable_tools = [r for r in quality_results if r.status == ToolStatus.unavailable]

    has_blocking_sec = blocking_severity is not None and any(
        f.severity >= blocking_severity for f in sec_findings
    )

    if quality_gate is not None:
        untracked_tool_fail = bool(failed_tools) and quality_gate.policy.require_tools_pass
        if not quality_gate.policy.enabled:
            conclusion: CheckRunConclusion = "neutral"
            title = f"Quality Gate disabled (Overall Grade {quality_gate.overall_grade.letter})"
        elif not quality_gate.passed or has_blocking_sec or untracked_tool_fail:
            conclusion = "failure" if quality_gate.policy.blocking else "neutral"
            failed_metrics = [c.metric for c in quality_gate.failed_conditions[:3]]
            if not failed_metrics:
                if has_blocking_sec:
                    failed_metrics.append("security_findings")
                if untracked_tool_fail:
                    failed_metrics.append("quality_tools")
            mode_suffix = "" if quality_gate.policy.blocking else " (Advisory)"
            title = (
                f"Quality gate failed{mode_suffix} "
                f"(Grade {quality_gate.overall_grade.letter}): {', '.join(failed_metrics)}"
            )
        else:
            conclusion = "success"
            title = f"Security & Quality Gate passed (Grade {quality_gate.overall_grade.letter})"
    else:
        if has_blocking_sec or failed_tools:
            conclusion = "failure"
            reasons: list[str] = []
            if has_blocking_sec:
                reasons.append(f"{len(sec_findings)} security finding(s)")
            if failed_tools:
                reasons.append(f"{len(failed_tools)} failed quality gate(s)")
            title = "Quality gate failed: " + ", ".join(reasons)
        elif sec_findings or unavailable_tools:
            conclusion = "neutral"
            title = (
                f"{len(sec_findings)} advisory security finding(s), "
                f"{len(unavailable_tools)} unavailable tool(s)"
            )
        else:
            conclusion = "success"
            title = "Security & Quality Gate passed"

    annotations_list: list[CheckRunAnnotation] = []
    seen_ann_keys: set[tuple[str, int, str | None]] = set()

    def _append_ann(ann_obj: CheckRunAnnotation | None) -> None:
        if ann_obj is None:
            return
        ann_key = (ann_obj.path, ann_obj.start_line, ann_obj.title)
        if ann_key in seen_ann_keys:
            return
        seen_ann_keys.add(ann_key)
        annotations_list.append(ann_obj)

    for f in sec_findings:
        _append_ann(finding_to_annotation(f))
    if quality_gate is not None:
        for gf in quality_gate.findings:
            _append_ann(finding_to_annotation(gf))
    for run in quality_results:
        for diag in run.diagnostics:
            _append_ann(diagnostic_to_annotation(run.tool, diag))

    summary_lines: list[str] = []
    if quality_gate is not None:
        summary_lines.append(quality_gate.to_markdown())
        if compliance_report is not None and compliance_report is not quality_gate.compliance:
            summary_lines.append("")
            summary_lines.append(compliance_report.to_markdown())
        summary_lines.append("")
    else:
        summary_lines.append("### Security & Quality Gate")

    summary_lines.append(f"- **Security Findings**: {len(sec_findings)}")
    if quality_results:
        summary_lines.append(f"- **Quality Tools Executed**: {len(quality_results)}")
        summary_lines.append("")
        summary_lines.append("| Tool | Status | Diagnostics | Duration |")
        summary_lines.append("|---|---|---|---|")
        for run in quality_results:
            summary_lines.append(
                f"| `{run.tool}` | **{run.status.value.upper()}** | "
                f"{len(run.diagnostics)} | {run.duration_ms:.0f} ms |"
            )
    if sec_findings:
        summary_lines.append("")
        summary_lines.append(_format_findings_markdown_table(sec_findings))
    if quality_gate is None and compliance_report is not None:
        summary_lines.append("")
        summary_lines.append(compliance_report.to_markdown())

    return CheckRunSpec(
        name=check_name,
        conclusion=conclusion,
        title=_truncate(title, MAX_TITLE_CHARS),
        summary=_truncate("\n".join(summary_lines), MAX_OUTPUT_CHARS),
        annotations=tuple(annotations_list),
        external_id=external_id,
    )


def build_approvability_check_spec(
    *,
    eligible: bool,
    preview_mode: bool = False,
    reasons: Sequence[str] = (),
    confidence: ConfidenceAssessment | None = None,
    unresolved_threads: int = 0,
    check_name: str = CHECK_NAME_APPROVABILITY,
    external_id: str | None = None,
) -> CheckRunSpec:
    """Build the ``OpenRabbit - Approvability`` Check Run specification."""
    would_approve = eligible and unresolved_threads <= 0
    if preview_mode:
        conclusion: CheckRunConclusion = "neutral"
        title = (
            "Would auto-approve (Preview Mode)"
            if would_approve
            else "Would require human review (Preview Mode)"
        )
    elif would_approve:
        conclusion = "success"
        title = "Eligible for low-risk auto-approval"
    else:
        conclusion = "neutral"
        title = "Human review required"

    lines = ["### OpenRabbit Approvability Evaluation"]
    lines.append(f"- **Mode**: `{'preview' if preview_mode else 'active'}`")
    lines.append(f"- **Verdict**: **{'Approve' if would_approve else 'Hold for human review'}**")
    if unresolved_threads > 0:
        lines.append(f"- **Unresolved Review Threads**: `{unresolved_threads}`")
    if confidence is not None:
        lines.append(
            f"- **Confidence Score**: `{confidence.score}/{confidence.max_score}` "
            f"(`{confidence.merge_risk}` risk)"
        )
    if reasons:
        lines.append("")
        lines.append("#### Policy Checks")
        for reason in reasons:
            lines.append(f"- {reason}")

    return CheckRunSpec(
        name=check_name,
        conclusion=conclusion,
        title=_truncate(title, MAX_TITLE_CHARS),
        summary=_truncate("\n".join(lines), MAX_OUTPUT_CHARS),
        external_id=external_id,
    )


def build_custom_agent_check_spec(
    agent_title: str,
    findings: Sequence[Finding | RankedFinding],
    *,
    conclusion_on_findings: Literal["failure", "neutral"] = "failure",
    external_id: str | None = None,
) -> CheckRunSpec:
    """Build a Check Run specification for a repository-defined Check Run Agent."""
    clean_title = agent_title.strip() or "Custom Check"
    check_name = (
        clean_title if clean_title.startswith("OpenRabbit -") else f"OpenRabbit - {clean_title}"
    )
    unwrapped = _unwrap_findings(findings)
    annotations = tuple(
        ann for ann in (finding_to_annotation(f) for f in unwrapped) if ann is not None
    )
    if not unwrapped:
        conclusion: CheckRunConclusion = "success"
        out_title = f"{clean_title}: passed"
        summary = f"### {clean_title}\n\nNo issues reported."
    else:
        conclusion = conclusion_on_findings
        out_title = f"{clean_title}: {len(unwrapped)} finding(s)"
        summary = f"### {clean_title}\n\n{_format_findings_markdown_table(unwrapped)}"

    return CheckRunSpec(
        name=check_name,
        conclusion=conclusion,
        title=_truncate(out_title, MAX_TITLE_CHARS),
        summary=_truncate(summary, MAX_OUTPUT_CHARS),
        annotations=annotations,
        external_id=external_id,
    )


class GitHubCheckRunPublisher:
    """Publishes in-progress and completed Check Runs with 50-annotation batching."""

    def __init__(
        self,
        client: GitHubClient,
        owner: str,
        repo: str,
        *,
        strict: bool = False,
    ) -> None:
        self._client = client
        self._owner = owner
        self._repo = repo
        self._strict = strict

    async def start_check_run(
        self,
        *,
        name: str,
        head_sha: str,
        summary: str = "OpenRabbit analysis is running...",
        external_id: str | None = None,
        details_url: str | None = None,
    ) -> CheckRun | None:
        """Create an ``in_progress`` Check Run on ``head_sha``."""
        started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        output = CheckRunOutput(
            title="Analysis in progress",
            summary=_truncate(summary, MAX_OUTPUT_CHARS),
        )
        try:
            return await self._client.create_check_run(
                self._owner,
                self._repo,
                name=name,
                head_sha=head_sha,
                status="in_progress",
                started_at=started_at,
                external_id=external_id,
                details_url=details_url,
                output=output,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 403 and not self._strict:
                _log.warning(
                    "github.check_runs_unavailable",
                    owner=self._owner,
                    repo=self._repo,
                    check_name=name,
                    status_code=exc.status_code,
                )
                return None
            raise

    async def complete_check_run(
        self,
        *,
        head_sha: str,
        spec: CheckRunSpec,
        check_run_id: int | None = None,
    ) -> CheckRun | None:
        """Complete an existing Check Run or create a finished one, batching annotations."""
        completed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        safe_title = _truncate(spec.title, MAX_TITLE_CHARS)
        safe_summary = _truncate(spec.summary, MAX_OUTPUT_CHARS)
        safe_text = _truncate(spec.text, MAX_OUTPUT_CHARS) if spec.text else None

        batches = [
            list(spec.annotations[i : i + MAX_ANNOTATIONS_PER_BATCH])
            for i in range(0, len(spec.annotations), MAX_ANNOTATIONS_PER_BATCH)
        ]
        first_annotations = batches[0] if batches else []
        first_output = CheckRunOutput(
            title=safe_title,
            summary=safe_summary,
            text=safe_text,
            annotations=first_annotations,
        )
        actions_list = list(spec.actions) if spec.actions else None

        try:
            if check_run_id is not None:
                run = await self._client.update_check_run(
                    self._owner,
                    self._repo,
                    check_run_id,
                    name=spec.name,
                    status="completed",
                    conclusion=spec.conclusion,
                    completed_at=completed_at,
                    external_id=spec.external_id,
                    details_url=spec.details_url,
                    output=first_output,
                    actions=actions_list,
                )
            else:
                run = await self._client.create_check_run(
                    self._owner,
                    self._repo,
                    name=spec.name,
                    head_sha=head_sha,
                    status="completed",
                    conclusion=spec.conclusion,
                    completed_at=completed_at,
                    external_id=spec.external_id,
                    details_url=spec.details_url,
                    output=first_output,
                    actions=actions_list,
                )

            for extra_batch in batches[1:]:
                run = await self._client.update_check_run(
                    self._owner,
                    self._repo,
                    run.id,
                    output=CheckRunOutput(
                        title=safe_title,
                        summary=safe_summary,
                        text=safe_text,
                        annotations=extra_batch,
                    ),
                )
            return run
        except GitHubAPIError as exc:
            if exc.status_code == 403 and not self._strict:
                _log.warning(
                    "github.check_runs_unavailable",
                    owner=self._owner,
                    repo=self._repo,
                    check_name=spec.name,
                    status_code=exc.status_code,
                )
                return None
            raise

    async def publish_suite(
        self,
        *,
        head_sha: str,
        specs: Sequence[CheckRunSpec],
    ) -> list[CheckRun]:
        """Publish a sequence of Check Run specs and return all created CheckRuns."""
        published: list[CheckRun] = []
        for spec in specs:
            run = await self.complete_check_run(head_sha=head_sha, spec=spec)
            if run is not None:
                published.append(run)
        return published
