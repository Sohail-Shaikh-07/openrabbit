"""Structured coding-agent handoff formatter for ``openrabbit review --agent`` (OP-222).

Transforms an OpenRabbit review summary (from ``--local``, ``--staged``,
``--branch``, or ``--pr``) into a deterministic, secret-redacted repair brief
and JSON contract designed for autonomous coding-agent generate -> review -> fix
loops (Claude Code, Cursor, Codex, Windsurf, Antigravity).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, TextIO

from agents.models import Finding, Severity
from cli.commands.output import render_json
from github_.inline_comments import build_agent_fix_prompt, normalize_repo_path
from security_engine.secrets import redact_secrets_in_text

AgentHandoffStatus = Literal["clean", "action_required", "budget_skipped"]

_RULE_ID_RE = re.compile(r"\[((?:SEC|SCA|IAC|HLTH)\d{3})\]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_FAILED_QUALITY_TOOL_STATUSES = frozenset({"failed", "timed_out", "error"})
_SEVERITY_ORDER: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}


class AgentGateMode(StrEnum):
    """Exit-code gating policy for CLI review and ``--agent`` handoff runs."""

    NONE = "none"
    QUALITY_GATE = "quality-gate"
    FINDINGS = "findings"


class AgentMinSeverity(StrEnum):
    """Minimum finding severity filter for ``--agent`` handoff tasks."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    def to_severity(self) -> Severity:
        return Severity[self.value]


@dataclass(frozen=True)
class AgentHandoffTask:
    """One concrete file/line repair task for a coding agent."""

    task_id: str
    file: str
    line: int
    severity: str
    category: str
    rule_id: str | None
    title: str
    reason: str
    suggestion: str
    confidence: float
    blocking: bool
    ai_prompt: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "file": self.file,
            "line": self.line,
            "severity": self.severity,
            "category": self.category,
            "rule_id": self.rule_id,
            "title": self.title,
            "reason": self.reason,
            "suggestion": self.suggestion,
            "confidence": round(self.confidence, 4),
            "blocking": self.blocking,
            "ai_prompt": self.ai_prompt,
        }


@dataclass(frozen=True)
class AgentToolFailure:
    """One failing local quality tool diagnostic included in the repair brief."""

    tool: str
    status: str
    file: str
    line: int
    code: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "status": self.status,
            "file": self.file,
            "line": self.line,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True)
class AgentHandoffReport:
    """Complete machine- and agent-consumable repair handoff payload."""

    schema_version: str
    status: AgentHandoffStatus
    should_continue_loop: bool
    target_kind: str
    repo: str
    pr_number: int
    branch: str
    base_ref: str
    head_sha: str
    verification_command: str
    overall_grade: str
    quality_gate_passed: bool
    quality_gate_status: str
    failed_gate_conditions: tuple[dict[str, Any], ...]
    confidence_display: str
    merge_risk: str
    total_tasks: int
    blocking_tasks: int
    severity_counts: dict[str, int]
    tasks: tuple[AgentHandoffTask, ...]
    tool_failures: tuple[AgentToolFailure, ...]
    combined_prompt: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "should_continue_loop": self.should_continue_loop,
            "target_kind": self.target_kind,
            "repo": self.repo,
            "pr_number": self.pr_number,
            "branch": self.branch,
            "base_ref": self.base_ref,
            "head_sha": self.head_sha,
            "verification_command": self.verification_command,
            "overall_grade": self.overall_grade,
            "quality_gate_passed": self.quality_gate_passed,
            "quality_gate_status": self.quality_gate_status,
            "failed_gate_conditions": list(self.failed_gate_conditions),
            "confidence_display": self.confidence_display,
            "merge_risk": self.merge_risk,
            "total_tasks": self.total_tasks,
            "blocking_tasks": self.blocking_tasks,
            "severity_counts": dict(self.severity_counts),
            "tasks": [task.as_dict() for task in self.tasks],
            "tool_failures": [failure.as_dict() for failure in self.tool_failures],
            "combined_prompt": self.combined_prompt,
        }


def _clean_single_line(value: object, *, fallback: str = "") -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    sanitized = _CONTROL_CHARS_RE.sub(" ", raw).strip()
    return redact_secrets_in_text(sanitized) if sanitized else fallback


def _clean_multiline(value: object) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""
    return redact_secrets_in_text(raw)


def _coerce_severity(raw: object) -> Severity:
    if isinstance(raw, Severity):
        return raw
    text = str(raw or "medium").strip().lower()
    if text in {"critical", "high", "medium", "low"}:
        return Severity[text]
    return Severity.medium


def _build_verification_command(
    *,
    target_kind: str,
    pr_number: int,
    base_ref: str,
    repo: str,
    fail_on: AgentGateMode,
    min_severity: AgentMinSeverity | None,
) -> str:
    tokens = ["openrabbit", "review"]
    if target_kind == "staged":
        tokens.append("--staged")
    elif target_kind == "branch":
        safe_base = _clean_single_line(base_ref, fallback="main")
        tokens.extend(["--branch", shlex.quote(safe_base)])
    elif target_kind == "pull_request":
        tokens.extend(["--pr", str(max(1, pr_number))])
        if repo and not repo.startswith("local/"):
            tokens.extend(["--repo", shlex.quote(_clean_single_line(repo))])
    else:
        tokens.append("--local")

    tokens.append("--agent")
    if min_severity is not None:
        tokens.extend(["--min-severity", min_severity.value])
    if fail_on is not AgentGateMode.NONE:
        tokens.extend(["--fail-on", fail_on.value])
    return " ".join(tokens)


def _extract_tool_failures(summary: Mapping[str, object]) -> tuple[AgentToolFailure, ...]:
    raw_gates = summary.get("quality_gates")
    if not isinstance(raw_gates, list):
        return ()

    failures: list[AgentToolFailure] = []
    for gate in raw_gates:
        if not isinstance(gate, Mapping):
            continue
        status = _clean_single_line(gate.get("status")).lower()
        if status not in _FAILED_QUALITY_TOOL_STATUSES:
            continue
        tool = _clean_single_line(gate.get("tool"), fallback="tool")
        raw_diags = gate.get("diagnostics")
        if isinstance(raw_diags, list) and raw_diags:
            for diag in raw_diags[:20]:
                if not isinstance(diag, Mapping):
                    continue
                raw_line = diag.get("line", 0)
                line_num = (
                    int(raw_line)
                    if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0
                    else 0
                )
                failures.append(
                    AgentToolFailure(
                        tool=tool,
                        status=status,
                        file=normalize_repo_path(_clean_single_line(diag.get("file"))),
                        line=line_num,
                        code=_clean_single_line(diag.get("code")),
                        message=_clean_single_line(
                            diag.get("message"),
                            fallback=_clean_single_line(gate.get("summary"), fallback="failed"),
                        ),
                    )
                )
        else:
            failures.append(
                AgentToolFailure(
                    tool=tool,
                    status=status,
                    file="",
                    line=0,
                    code="",
                    message=_clean_single_line(gate.get("summary"), fallback=f"{tool} {status}"),
                )
            )
    return tuple(failures)


def _compose_combined_prompt(
    *,
    status: AgentHandoffStatus,
    target_kind: str,
    repo: str,
    pr_number: int,
    branch: str,
    base_ref: str,
    overall_grade: str,
    quality_gate_status: str,
    confidence_display: str,
    merge_risk: str,
    failed_conditions: tuple[dict[str, Any], ...],
    tasks: tuple[AgentHandoffTask, ...],
    tool_failures: tuple[AgentToolFailure, ...],
    verification_command: str,
    budget_skip_reason: str | None,
) -> str:
    target_desc = (
        f"PR #{pr_number} on {repo}"
        if target_kind == "pull_request"
        else f"{target_kind} changes on {repo}"
        + (f" (branch {branch}, base {base_ref})" if branch else "")
    )
    lines: list[str] = [
        f"# OpenRabbit Agent Handoff ({status.upper()})",
        f"Target: {target_desc}",
        (
            f"Quality Gate: Grade {overall_grade} ({quality_gate_status}) | "
            f"Confidence: {confidence_display} (risk: {merge_risk})"
        ),
    ]

    if status == "budget_skipped":
        lines.append("")
        reason_text = _clean_single_line(
            budget_skip_reason,
            fallback="Review skipped because per-PR token or cost guardrail was exceeded.",
        )
        lines.append(f"Budget guardrail: {reason_text}")
        return "\n".join(lines)

    if status == "clean":
        lines.append("")
        lines.append(
            "No actionable review findings or failing quality gates remain. Ready to ship."
        )
        return "\n".join(lines)

    lines.append("")
    lines.append(
        "Resolve the items below with minimal, targeted code edits. "
        "Do not introduce unrelated refactors or suppress security checks."
    )

    if failed_conditions:
        lines.append("")
        lines.append("## Failed Quality Gate Conditions")
        for cond in failed_conditions:
            metric = _clean_single_line(cond.get("metric"), fallback="condition")
            actual = _clean_single_line(cond.get("actual"))
            msg = _clean_single_line(cond.get("message"))
            lines.append(f"- `{metric}` (actual `{actual}`): {msg}")

    if tasks:
        lines.append("")
        lines.append(f"## Review Repair Tasks ({len(tasks)})")
        for task in tasks:
            loc = f"{task.file}:{task.line}" if task.line >= 1 else task.file
            blocking_tag = " [BLOCKING]" if task.blocking else ""
            rule_tag = f" [{task.rule_id}]" if task.rule_id else ""
            lines.append("")
            lines.append(
                f"### {task.task_id}: [{task.severity.upper()}]{blocking_tag}{rule_tag} "
                f"{task.title} (`{loc}`)"
            )
            lines.append(f"- Category: `{task.category}`")
            lines.append(f"- Problem: {task.reason}")
            lines.append(f"- Fix: {task.suggestion}")

    if tool_failures:
        lines.append("")
        lines.append(f"## Failing Local Quality Tools ({len(tool_failures)})")
        for item in tool_failures:
            loc_prefix = (
                f"`{item.file}:{item.line}` "
                if item.file and item.line >= 1
                else (f"`{item.file}` " if item.file else "")
            )
            code_tag = f"[{item.code}] " if item.code else ""
            lines.append(f"- **{item.tool}** ({item.status}): {loc_prefix}{code_tag}{item.message}")

    lines.append("")
    lines.append("## Verification Loop")
    lines.append("After applying all fixes, re-run:")
    lines.append("```bash")
    lines.append(verification_command)
    lines.append("```")
    return "\n".join(lines)


def build_agent_handoff_report(
    summary: Mapping[str, object],
    *,
    min_severity: AgentMinSeverity | Severity | str | None = None,
    fail_on: AgentGateMode | str = AgentGateMode.NONE,
) -> AgentHandoffReport:
    """Build a secret-redacted :class:`AgentHandoffReport` from a review summary dict."""
    resolved_fail_on = (
        fail_on if isinstance(fail_on, AgentGateMode) else AgentGateMode(str(fail_on).lower())
    )
    resolved_min_enum: AgentMinSeverity | None
    if min_severity is None:
        resolved_min_enum = None
        min_sev_threshold = Severity.low
    elif isinstance(min_severity, AgentMinSeverity):
        resolved_min_enum = min_severity
        min_sev_threshold = min_severity.to_severity()
    elif isinstance(min_severity, Severity):
        resolved_min_enum = AgentMinSeverity(min_severity.name)
        min_sev_threshold = min_severity
    else:
        resolved_min_enum = AgentMinSeverity(str(min_severity).strip().lower())
        min_sev_threshold = resolved_min_enum.to_severity()

    is_local = bool(summary.get("local_review"))
    target_kind = (
        _clean_single_line(summary.get("target_kind"), fallback="local")
        if is_local
        else "pull_request"
    )
    repo = _clean_single_line(summary.get("repo"), fallback="local/workspace")
    raw_pr = summary.get("number", 0)
    pr_number = int(raw_pr) if isinstance(raw_pr, int) and not isinstance(raw_pr, bool) else 0
    branch = _clean_single_line(summary.get("branch"))
    base_ref = _clean_single_line(summary.get("base_ref"))
    head_sha = _clean_single_line(summary.get("head_sha"))

    raw_gate = summary.get("quality_gate_evaluation")
    gate_map = raw_gate if isinstance(raw_gate, Mapping) else {}
    overall_grade = _clean_single_line(gate_map.get("overall_grade"), fallback="A")
    quality_gate_passed = bool(gate_map.get("passed", True))
    quality_gate_status = _clean_single_line(gate_map.get("status"), fallback="passed")
    raw_conditions = gate_map.get("conditions")
    failed_conditions: list[dict[str, Any]] = []
    if isinstance(raw_conditions, list):
        for cond in raw_conditions:
            if isinstance(cond, Mapping) and not bool(cond.get("passed", True)):
                failed_conditions.append(
                    {
                        "metric": _clean_single_line(cond.get("metric")),
                        "expected": _clean_single_line(cond.get("expected")),
                        "actual": _clean_single_line(cond.get("actual")),
                        "message": _clean_single_line(cond.get("message")),
                    }
                )

    raw_conf = summary.get("confidence_score")
    conf_map = raw_conf if isinstance(raw_conf, Mapping) else {}
    confidence_display = _clean_single_line(conf_map.get("display"), fallback="5/5")
    merge_risk = _clean_single_line(conf_map.get("merge_risk"), fallback="minimal")

    raw_findings = summary.get("findings")
    finding_rows = raw_findings if isinstance(raw_findings, list) else []

    candidate_items: list[tuple[Severity, str, int, Finding, str | None]] = []
    for row in finding_rows:
        if not isinstance(row, Mapping):
            continue
        sev = _coerce_severity(row.get("severity"))
        if sev < min_sev_threshold:
            continue
        file_path = normalize_repo_path(_clean_single_line(row.get("file"), fallback="unknown"))
        raw_line = row.get("line", 0)
        line_num = (
            int(raw_line)
            if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line >= 0
            else 0
        )
        category = _clean_single_line(row.get("category"), fallback="bug").lower()
        title = _clean_single_line(row.get("title"), fallback="Review finding")
        reason = _clean_multiline(row.get("reason")) or title
        suggestion = _clean_multiline(row.get("suggestion")) or "Update the affected code."
        raw_conf_val = row.get("confidence", 0.8)
        conf_val = (
            float(raw_conf_val)
            if isinstance(raw_conf_val, int | float) and not isinstance(raw_conf_val, bool)
            else 0.8
        )
        rule_match = _RULE_ID_RE.search(title)
        rule_id = rule_match.group(1) if rule_match is not None else None
        finding_obj = Finding(
            file=file_path,
            line=line_num,
            severity=sev,
            category=category,
            title=title,
            reason=reason,
            suggestion=suggestion,
            confidence=max(0.0, min(1.0, conf_val)),
        )
        candidate_items.append((sev, file_path, line_num, finding_obj, rule_id))

    candidate_items.sort(key=lambda entry: (-int(entry[0]), entry[1], entry[2], entry[3].title))

    severity_counts: dict[str, int] = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    tasks: list[AgentHandoffTask] = []
    for idx, (sev, file_path, line_num, finding_obj, rule_id) in enumerate(
        candidate_items, start=1
    ):
        sev_name = sev.name
        severity_counts[sev_name] = severity_counts.get(sev_name, 0) + 1
        is_blocking = (
            sev >= Severity.high
            or (rule_id is not None and rule_id.startswith("SEC"))
            or (
                not quality_gate_passed
                and quality_gate_status == "failed"
                and sev >= Severity.medium
            )
        )
        prompt_text = redact_secrets_in_text(
            build_agent_fix_prompt(finding_obj, unanchored=(line_num < 1))
        )
        tasks.append(
            AgentHandoffTask(
                task_id=f"OR-FIX-{idx:03d}",
                file=file_path,
                line=line_num,
                severity=sev_name,
                category=finding_obj.category,
                rule_id=rule_id,
                title=finding_obj.title,
                reason=finding_obj.reason,
                suggestion=finding_obj.suggestion,
                confidence=finding_obj.confidence,
                blocking=is_blocking,
                ai_prompt=prompt_text,
            )
        )

    tool_failures = _extract_tool_failures(summary)
    budget_skipped = bool(summary.get("budget_skipped", False))
    raw_budget_reason = summary.get("budget_skip_reason")
    budget_skip_reason = str(raw_budget_reason) if isinstance(raw_budget_reason, str) else None

    blocking_gate_failed = not quality_gate_passed and quality_gate_status == "failed"
    if budget_skipped:
        status: AgentHandoffStatus = "budget_skipped"
    elif tasks or tool_failures or blocking_gate_failed:
        status = "action_required"
    else:
        status = "clean"

    verification_command = _build_verification_command(
        target_kind=target_kind,
        pr_number=pr_number,
        base_ref=base_ref,
        repo=repo,
        fail_on=resolved_fail_on,
        min_severity=resolved_min_enum,
    )
    tasks_tuple = tuple(tasks)
    failed_cond_tuple = tuple(failed_conditions)
    combined_prompt = _compose_combined_prompt(
        status=status,
        target_kind=target_kind,
        repo=repo,
        pr_number=pr_number,
        branch=branch,
        base_ref=base_ref,
        overall_grade=overall_grade,
        quality_gate_status=quality_gate_status,
        confidence_display=confidence_display,
        merge_risk=merge_risk,
        failed_conditions=failed_cond_tuple,
        tasks=tasks_tuple,
        tool_failures=tool_failures,
        verification_command=verification_command,
        budget_skip_reason=budget_skip_reason,
    )
    blocking_count = sum(1 for item in tasks_tuple if item.blocking)
    return AgentHandoffReport(
        schema_version="1.0",
        status=status,
        should_continue_loop=(status == "action_required"),
        target_kind=target_kind,
        repo=repo,
        pr_number=pr_number,
        branch=branch,
        base_ref=base_ref,
        head_sha=head_sha,
        verification_command=verification_command,
        overall_grade=overall_grade,
        quality_gate_passed=quality_gate_passed,
        quality_gate_status=quality_gate_status,
        failed_gate_conditions=failed_cond_tuple,
        confidence_display=confidence_display,
        merge_risk=merge_risk,
        total_tasks=len(tasks_tuple),
        blocking_tasks=blocking_count,
        severity_counts=severity_counts,
        tasks=tasks_tuple,
        tool_failures=tool_failures,
        combined_prompt=combined_prompt,
    )


def should_fail_agent_gate(
    report: AgentHandoffReport,
    *,
    fail_on: AgentGateMode | str,
) -> bool:
    """Return ``True`` when the CLI should exit with ``FINDINGS_DETECTED`` (4)."""
    resolved = (
        fail_on if isinstance(fail_on, AgentGateMode) else AgentGateMode(str(fail_on).lower())
    )
    if resolved is AgentGateMode.NONE:
        return False
    if resolved is AgentGateMode.QUALITY_GATE:
        return (not report.quality_gate_passed and report.quality_gate_status == "failed") or bool(
            report.tool_failures
        )
    return report.status == "action_required"


def render_agent_handoff_prompt(report: AgentHandoffReport, out: TextIO) -> None:
    """Write the plain/Markdown coding-agent repair brief without ANSI color codes."""
    print(report.combined_prompt, file=out)


def render_agent_handoff_json(report: AgentHandoffReport, out: TextIO) -> None:
    """Write the structured JSON coding-agent handoff report."""
    render_json(report.as_dict(), out)


__all__ = [
    "AgentGateMode",
    "AgentHandoffReport",
    "AgentHandoffStatus",
    "AgentHandoffTask",
    "AgentMinSeverity",
    "AgentToolFailure",
    "build_agent_handoff_report",
    "render_agent_handoff_json",
    "render_agent_handoff_prompt",
    "should_fail_agent_gate",
]
