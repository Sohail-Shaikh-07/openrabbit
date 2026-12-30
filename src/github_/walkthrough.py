"""Walkthrough v2: Mermaid sequence diagrams, effort score, and ticket compliance (OP-181).

Upgrades OpenRabbit PR summaries with next-gen review ergonomics inspired by
CodeRabbit, Qodo Merge, Greptile, and Macroscope:

1. **Review Effort Score (1-5)**: estimates reviewer cognitive load and time
   from diff volume, hunk count, subsystem spread, and sensitive-path changes.
2. **Ticket / Linked Issue Compliance**: extracts requirements and code tokens
   from linked GitHub issues and verifies diff/file coverage (`compliant`,
   `partial`, `unverified`, or `no_ticket`).
3. **Mermaid Sequence Diagram**: synthesizes a GitHub-safe `sequenceDiagram`
   across architectural layers touched by the PR (skipping docs-only PRs).
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from agents.critic import ConfidenceAssessment
from github_.pr import LinkedIssue, ParsedFile, PullRequestPayload

if TYPE_CHECKING:
    from github_.stacks import StackContext

TicketStatus = Literal["compliant", "partial", "unverified", "no_ticket"]
RequirementStatus = Literal["met", "partial", "unverified"]

_SENSITIVE_MARKERS: tuple[str, ...] = (
    "auth",
    "security",
    "crypto",
    "secret",
    "token",
    "webhook",
    "permission",
    "migration",
    "alembic",
    ".github/workflows",
)

_DOC_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".rst", ".txt", ".adoc", ".png", ".jpg", ".jpeg", ".svg", ".gif"}
)

_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")
_BACKTICK_RE = re.compile(r"`([^`\n]{2,80})`")
_WORD_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{2,}")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "add",
        "added",
        "adding",
        "all",
        "and",
        "are",
        "build",
        "can",
        "for",
        "from",
        "implement",
        "into",
        "make",
        "must",
        "need",
        "needs",
        "new",
        "not",
        "should",
        "support",
        "that",
        "the",
        "this",
        "update",
        "use",
        "when",
        "with",
    }
)

_LAYER_ORDER: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("CLI", "CLI / Entrypoint", ("src/cli/", "cli/", "cmd/", "bin/")),
    ("API", "HTTP / Webhook API", ("src/api/", "api/", "routes/", "controllers/", "server/")),
    (
        "Controls",
        "Config & Controls",
        ("src/configs/", "configs/", "src/review_controls/", "src/quality/"),
    ),
    ("Agents", "Review Agents & Critic", ("src/agents/", "agents/", "src/ranking/")),
    ("RAG", "RAG & Code Graph", ("src/rag/", "rag/", "src/knowledge/")),
    ("Storage", "Persistence & Memory", ("src/storage/", "src/memory/", "migrations/", "db/")),
    ("GitHub", "GitHub Integration", ("src/github_/", "github_/", "integrations/")),
)


@dataclass(frozen=True)
class ReviewEffortEstimate:
    """1-5 PR review effort rating and estimated review duration."""

    score: int
    max_score: int
    label: str
    estimated_minutes: str
    changed_lines: int
    code_files: int
    subsystems: int
    sensitive_files: int
    rationale: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "max_score": self.max_score,
            "display": f"{self.score}/{self.max_score}",
            "label": self.label,
            "estimated_minutes": self.estimated_minutes,
            "changed_lines": self.changed_lines,
            "code_files": self.code_files,
            "subsystems": self.subsystems,
            "sensitive_files": self.sensitive_files,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class TicketRequirementCheck:
    """Verification status of one requirement extracted from a linked issue."""

    requirement: str
    status: RequirementStatus
    matched_evidence: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "requirement": self.requirement,
            "status": self.status,
            "matched_evidence": list(self.matched_evidence),
        }


@dataclass(frozen=True)
class TicketComplianceItem:
    """Compliance evaluation for one linked GitHub issue."""

    issue_ref: str
    title: str
    url: str
    status: Literal["compliant", "partial", "unverified"]
    requirements: tuple[TicketRequirementCheck, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "issue_ref": self.issue_ref,
            "title": self.title,
            "url": self.url,
            "status": self.status,
            "requirements": [r.as_dict() for r in self.requirements],
        }


@dataclass(frozen=True)
class TicketComplianceReport:
    """Aggregated ticket compliance across all linked issues on a PR."""

    overall_status: TicketStatus
    items: tuple[TicketComplianceItem, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True)
class FileChangeRow:
    """Compact file row for the collapsible Walkthrough v2 changes table."""

    path: str
    status: str
    additions: int
    deletions: int
    notes: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "status": self.status,
            "additions": self.additions,
            "deletions": self.deletions,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class WalkthroughV2:
    """Complete Walkthrough v2 payload for a pull request."""

    effort: ReviewEffortEstimate
    ticket_compliance: TicketComplianceReport
    file_rows: tuple[FileChangeRow, ...]
    total_files: int = 0
    mermaid_diagram: str | None = None
    confidence: ConfidenceAssessment | None = None
    stack_context: StackContext | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "effort": self.effort.as_dict(),
            "ticket_compliance": self.ticket_compliance.as_dict(),
            "file_rows": [r.as_dict() for r in self.file_rows],
            "total_files": self.total_files or len(self.file_rows),
            "mermaid_diagram": self.mermaid_diagram,
            "confidence": self.confidence.as_dict() if self.confidence else None,
            "stack_context": self.stack_context.as_dict() if self.stack_context else None,
        }


def _is_code_file(path: str) -> bool:
    normalized = path.strip().replace("\\", "/").lower()
    suffix = PurePosixPath(normalized).suffix
    return suffix not in _DOC_EXTENSIONS


def _is_test_file(path: str) -> bool:
    normalized = path.strip().replace("\\", "/").lower()
    name = PurePosixPath(normalized).name
    return (
        normalized.startswith("tests/")
        or "/tests/" in normalized
        or "/test/" in normalized
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".spec.ts", ".test.js", ".spec.js"))
    )


def _subsystem_key(path: str) -> str:
    parts = [p for p in path.strip().replace("\\", "/").split("/") if p]
    if not parts:
        return "root"
    if parts[0] == "src" and len(parts) >= 2:
        return f"src/{parts[1]}"
    return parts[0]


def estimate_review_effort(payload: PullRequestPayload) -> ReviewEffortEstimate:
    """Compute a deterministic 1-5 review effort score for ``payload``."""
    active_files = [
        f for f in payload.files if not f.is_binary or (f.file.additions + f.file.deletions) > 0
    ]
    changed_lines = sum(f.file.additions + f.file.deletions for f in payload.files)
    code_files = [f for f in active_files if _is_code_file(f.path) and not _is_test_file(f.path)]
    subsystems = len({_subsystem_key(f.path) for f in active_files}) if active_files else 0
    sensitive_files = sum(
        1
        for f in active_files
        if any(m in f.path.lower().replace("\\", "/") for m in _SENSITIVE_MARKERS)
    )
    hunks = sum(len(f.hunks) for f in active_files)

    if changed_lines <= 35 and len(active_files) <= 2 and sensitive_files == 0:
        score = 1
    elif changed_lines <= 140 and len(active_files) <= 5 and sensitive_files <= 1:
        score = 2
    elif changed_lines <= 400 and len(active_files) <= 12 and subsystems <= 4:
        score = 3
    elif changed_lines <= 950 and len(active_files) <= 25:
        score = 4
    else:
        score = 5

    if sensitive_files >= 2 and score < 4:
        score += 1
    if hunks >= 30 and score < 5:
        score += 1

    bands: dict[int, tuple[str, str]] = {
        1: ("Trivial", "2-5 min"),
        2: ("Light", "5-10 min"),
        3: ("Moderate", "10-20 min"),
        4: ("Substantial", "20-40 min"),
        5: ("Deep", "40+ min"),
    }
    label, minutes = bands[score]
    parts = [
        f"{changed_lines} changed line(s) across {len(active_files)} file(s)",
        f"{subsystems} subsystem(s)",
    ]
    if sensitive_files:
        parts.append(f"{sensitive_files} security/config-sensitive file(s)")
    return ReviewEffortEstimate(
        score=score,
        max_score=5,
        label=label,
        estimated_minutes=minutes,
        changed_lines=changed_lines,
        code_files=len(code_files),
        subsystems=subsystems,
        sensitive_files=sensitive_files,
        rationale=", ".join(parts) + ".",
    )


def _extract_issue_requirements(issue: LinkedIssue) -> list[str]:
    bullets: list[str] = []
    for raw_line in (issue.body_preview or "").splitlines():
        match = _BULLET_RE.match(raw_line)
        if match:
            item = match.group(1).strip()
            if len(item) >= 4:
                bullets.append(item[:160])
    if bullets:
        return bullets[:8]
    title = issue.title.strip()
    return [title[:160]] if title else []


def _collect_pr_evidence_corpus(
    payload: PullRequestPayload,
    walkthrough_notes: Mapping[str, str],
) -> tuple[set[str], list[str]]:
    tokens: set[str] = set()
    paths = [f.path.replace("\\", "/") for f in payload.files if f.status != "removed"]
    for p in paths:
        tokens.add(p.lower())
        tokens.add(PurePosixPath(p).name.lower())
        tokens.add(PurePosixPath(p).stem.lower())
        for w in _WORD_RE.findall(p.lower()):
            tokens.add(w)

    for pf in payload.files:
        for hunk in pf.hunks:
            for dline in hunk.lines:
                if dline.kind == "addition":
                    for w in _WORD_RE.findall(dline.text.lower()):
                        tokens.add(w)

    for commit in payload.commits:
        for w in _WORD_RE.findall(commit.commit.message.lower()):
            tokens.add(w)

    for note in walkthrough_notes.values():
        for w in _WORD_RE.findall(note.lower()):
            tokens.add(w)

    return tokens, paths


def _verify_requirement(
    requirement: str,
    corpus_tokens: set[str],
    changed_paths: Sequence[str],
) -> TicketRequirementCheck:
    matched_code_spans: list[str] = []
    code_spans = list(
        dict.fromkeys(m.strip() for m in _BACKTICK_RE.findall(requirement) if m.strip())
    )
    for span in code_spans:
        lower_span = span.lower().strip("/")
        if any(lower_span in p.lower() for p in changed_paths):
            matched_code_spans.append(span)
            continue
        span_words = [w.lower() for w in _WORD_RE.findall(span)]
        if span_words and all(w in corpus_tokens for w in span_words):
            matched_code_spans.append(span)

    keywords = [
        w.lower()
        for w in _WORD_RE.findall(requirement)
        if w.lower() not in _STOPWORDS and len(w) >= 4
    ]
    keyword_hits = [w for w in dict.fromkeys(keywords) if w in corpus_tokens]

    matched: list[str] = list(matched_code_spans)
    for hit in keyword_hits:
        if hit not in matched and len(matched) < 4:
            matched.append(hit)

    if code_spans:
        if len(matched_code_spans) >= len(code_spans):
            status: RequirementStatus = "met"
        elif matched_code_spans or keyword_hits:
            status = "partial"
        else:
            status = "unverified"
    elif keywords:
        ratio = len(keyword_hits) / len(set(keywords))
        if ratio >= 0.5:
            status = "met"
        elif keyword_hits:
            status = "partial"
        else:
            status = "unverified"
    else:
        status = "unverified"

    return TicketRequirementCheck(
        requirement=requirement,
        status=status,
        matched_evidence=tuple(matched[:4]),
    )


def evaluate_ticket_compliance(
    payload: PullRequestPayload,
    *,
    walkthrough_notes: Mapping[str, str] | None = None,
) -> TicketComplianceReport:
    """Verify PR changes against linked GitHub issue requirements."""
    if not payload.linked_issues:
        return TicketComplianceReport(overall_status="no_ticket")

    notes = walkthrough_notes or {}
    corpus_tokens, changed_paths = _collect_pr_evidence_corpus(payload, notes)
    items: list[TicketComplianceItem] = []

    for issue in payload.linked_issues:
        reqs = _extract_issue_requirements(issue)
        checks = tuple(_verify_requirement(r, corpus_tokens, changed_paths) for r in reqs)
        met_count = sum(1 for c in checks if c.status == "met")
        partial_count = sum(1 for c in checks if c.status == "partial")
        if checks and met_count == len(checks):
            item_status: Literal["compliant", "partial", "unverified"] = "compliant"
        elif (
            checks
            and len(checks) >= 4
            and (met_count / len(checks)) >= 0.75
            and (met_count + partial_count == len(checks))
        ):
            item_status = "compliant"
        elif met_count > 0 or partial_count > 0:
            item_status = "partial"
        else:
            item_status = "unverified"
        items.append(
            TicketComplianceItem(
                issue_ref=f"#{issue.number}",
                title=issue.title,
                url=issue.url,
                status=item_status,
                requirements=checks,
            )
        )

    if all(i.status == "compliant" for i in items):
        overall: TicketStatus = "compliant"
    elif any(i.status in {"compliant", "partial"} for i in items):
        overall = "partial"
    else:
        overall = "unverified"
    return TicketComplianceReport(overall_status=overall, items=tuple(items))


def _sanitize_mermaid_text(value: str, *, max_len: int = 48) -> str:
    cleaned = re.sub(r"[<>\"'`#;%{}\[\]\r\n|]+", " ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned or "component"


def _classify_layer(path: str) -> tuple[str, str]:
    normalized = path.strip().replace("\\", "/").lstrip("/")
    lower = normalized.lower()
    for alias_key, label, prefixes in _LAYER_ORDER:
        if any(lower.startswith(pref) for pref in prefixes):
            return (alias_key, label)
    parts = [p for p in normalized.split("/") if p]
    if len(parts) >= 2 and parts[0] == "src":
        mod = PurePosixPath(parts[1]).stem
        safe = re.sub(r"[^A-Za-z0-9]", "", mod.title()) or "Module"
        return (f"Mod{safe[:16]}", f"src/{parts[1]}")
    if parts:
        top = PurePosixPath(parts[0]).stem
        safe = re.sub(r"[^A-Za-z0-9]", "", top.title()) or "App"
        return (f"Comp{safe[:16]}", parts[0])
    return ("Core", "Repository Core")


def generate_mermaid_sequence_diagram(
    payload: PullRequestPayload,
    *,
    walkthrough_notes: Mapping[str, str] | None = None,
) -> str | None:
    """Generate a GitHub-renderable ``sequenceDiagram`` for code PRs, or ``None``."""
    code_files = [
        f
        for f in payload.files
        if not f.is_binary and _is_code_file(f.path) and not _is_test_file(f.path)
    ]
    if not code_files:
        return None

    notes = walkthrough_notes or {}
    grouped: dict[str, tuple[str, list[ParsedFile]]] = {}
    for pf in code_files:
        key, label = _classify_layer(pf.path)
        if key not in grouped:
            grouped[key] = (label, [pf])
        else:
            grouped[key][1].append(pf)

    ordered_keys: list[str] = []
    known_order = [entry[0] for entry in _LAYER_ORDER]
    for k in known_order:
        if k in grouped:
            ordered_keys.append(k)
    for k in grouped:
        if k not in ordered_keys:
            ordered_keys.append(k)
    ordered_keys = ordered_keys[:6]

    lines = ["sequenceDiagram"]
    lines.append('    participant Caller as "Developer / Caller"')
    alias_map: dict[str, str] = {}
    for idx, key in enumerate(ordered_keys):
        alias = f"L{idx}"
        alias_map[key] = alias
        label = _sanitize_mermaid_text(grouped[key][0], max_len=36)
        lines.append(f'    participant {alias} as "{label}"')

    first_key = ordered_keys[0]
    first_files = grouped[first_key][1]
    first_note = (
        notes.get(first_files[0].path) or f"Update {PurePosixPath(first_files[0].path).name}"
    )
    lines.append(
        f"    Caller->>{alias_map[first_key]}: {_sanitize_mermaid_text(first_note, max_len=44)}"
    )

    for prev_key, next_key in itertools.pairwise(ordered_keys):
        target_files = grouped[next_key][1]
        primary_file = target_files[0].path
        action_text = notes.get(primary_file) or (
            f"Invoke {PurePosixPath(primary_file).name} ({len(target_files)} file(s))"
        )
        lines.append(
            f"    {alias_map[prev_key]}->>{alias_map[next_key]}: "
            f"{_sanitize_mermaid_text(action_text, max_len=44)}"
        )

    last_alias = alias_map[ordered_keys[-1]]
    lines.append(f"    {last_alias}-->>Caller: Validated result")
    return "\n".join(lines)


def build_walkthrough_v2(
    payload: PullRequestPayload,
    *,
    walkthrough_entries: Sequence[Mapping[str, Any]] = (),
    confidence: ConfidenceAssessment | None = None,
    stack_context: StackContext | None = None,
) -> WalkthroughV2:
    """Build a complete :class:`WalkthroughV2` from parsed PR data and model notes."""
    notes_by_file: dict[str, str] = {}
    for entry in walkthrough_entries:
        raw_file = str(entry.get("file") or "").strip()
        raw_notes = str(entry.get("notes") or "").strip()
        if raw_file and raw_notes:
            notes_by_file[raw_file] = raw_notes

    file_rows: list[FileChangeRow] = []
    for pf in payload.files[:40]:
        if pf.path in notes_by_file:
            note = notes_by_file[pf.path]
        elif pf.is_binary and (pf.file.additions + pf.file.deletions) > 0:
            note = "Large file change (patch omitted)"
        elif pf.is_binary:
            note = "Binary file change"
        else:
            note = f"{pf.status.capitalize()} ({len(pf.hunks)} hunk(s))"
        file_rows.append(
            FileChangeRow(
                path=pf.path,
                status=pf.status,
                additions=pf.file.additions,
                deletions=pf.file.deletions,
                notes=note,
            )
        )

    effort = estimate_review_effort(payload)
    compliance = evaluate_ticket_compliance(payload, walkthrough_notes=notes_by_file)
    diagram = generate_mermaid_sequence_diagram(payload, walkthrough_notes=notes_by_file)
    return WalkthroughV2(
        effort=effort,
        ticket_compliance=compliance,
        file_rows=tuple(file_rows),
        total_files=len(payload.files),
        mermaid_diagram=diagram,
        confidence=confidence,
        stack_context=stack_context,
    )


def render_walkthrough_v2_sections(walkthrough_v2: Mapping[str, Any]) -> list[str]:
    """Render Markdown lines for Walkthrough v2 metadata, files, diagram, and tickets."""
    lines: list[str] = []

    effort = walkthrough_v2.get("effort")
    confidence = walkthrough_v2.get("confidence")
    badges: list[str] = []
    if isinstance(effort, Mapping):
        score = effort.get("score", 1)
        max_score = effort.get("max_score", 5)
        label = effort.get("label", "Moderate")
        mins = effort.get("estimated_minutes", "10-20 min")
        badges.append(f"**Review Effort**: `{score}/{max_score}` ({label}, ~{mins})")
    if isinstance(confidence, Mapping):
        c_score = confidence.get("score", 5)
        c_max = confidence.get("max_score", 5)
        c_risk = confidence.get("merge_risk", "low")
        badges.append(f"**Merge Confidence**: `{c_score}/{c_max}` (`{c_risk}` risk)")
    if badges:
        lines.extend(["", " | ".join(badges)])

    stack_ctx = walkthrough_v2.get("stack_context")
    if isinstance(stack_ctx, Mapping) and bool(stack_ctx.get("is_stacked")):
        stack_md = stack_ctx.get("markdown")
        if isinstance(stack_md, str) and stack_md.strip():
            lines.extend(["", stack_md.strip()])

    file_rows = walkthrough_v2.get("file_rows")
    if isinstance(file_rows, list) and file_rows:
        raw_total = walkthrough_v2.get("total_files")
        total_files = (
            raw_total
            if isinstance(raw_total, int)
            and not isinstance(raw_total, bool)
            and raw_total >= len(file_rows)
            else len(file_rows)
        )
        shown_rows = [row for row in file_rows[:30] if isinstance(row, Mapping)]
        lines.extend(
            [
                "",
                f"<details><summary><strong>Changes by File ({total_files})</strong></summary>",
                "",
                "| File | Status | +/- | Walkthrough |",
                "|---|---|---|---|",
            ]
        )
        for row in shown_rows:
            path = (
                str(row.get("path") or "")
                .replace("|", "\\|")
                .replace("`", "")
                .replace("\n", " ")
                .replace("\r", " ")
            )
            status = str(row.get("status") or "modified").replace("|", "\\|").replace("\n", " ")
            adds = int(row.get("additions") or 0)
            dels = int(row.get("deletions") or 0)
            notes = (
                str(row.get("notes") or "")
                .replace("|", "\\|")
                .replace("\n", " ")
                .replace("\r", " ")
            )
            lines.append(f"| `{path}` | {status} | `+{adds}/-{dels}` | {notes} |")
        if total_files > len(shown_rows):
            omitted = total_files - len(shown_rows)
            lines.extend(["", f"*...and {omitted} additional changed file(s) omitted.*"])
        lines.extend(["", "</details>"])

    diagram = walkthrough_v2.get("mermaid_diagram")
    if isinstance(diagram, str) and diagram.strip():
        lines.extend(
            [
                "",
                "### Sequence Diagram",
                "",
                "```mermaid",
                diagram.strip(),
                "```",
            ]
        )

    compliance = walkthrough_v2.get("ticket_compliance")
    if isinstance(compliance, Mapping):
        overall = str(compliance.get("overall_status") or "no_ticket")
        items = compliance.get("items")
        if overall != "no_ticket" and isinstance(items, list) and items:
            status_labels = {
                "compliant": "Compliant",
                "partial": "Partially Verified",
                "unverified": "Needs Verification",
            }
            lines.extend(
                [
                    "",
                    "### Ticket Compliance",
                    "",
                    "| Ticket | Title | Status | Verified Evidence |",
                    "|---|---|---|---|",
                ]
            )
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                ref = str(item.get("issue_ref") or "").replace("|", "\\|").replace("\n", " ")
                url = str(item.get("url") or "").strip()
                title = (
                    str(item.get("title") or "")
                    .replace("|", "\\|")
                    .replace("\n", " ")
                    .replace("\r", " ")
                )
                st = str(item.get("status") or "unverified")
                safe_url = (
                    url
                    if url.startswith(("https://", "http://"))
                    and not any(ch in url for ch in (" ", ")", "(", "\n", "\r"))
                    else ""
                )
                link = f"[{ref}]({safe_url})" if safe_url else ref
                reqs = item.get("requirements")
                ev_tokens: list[str] = []
                if isinstance(reqs, list):
                    for req in reqs:
                        if isinstance(req, Mapping):
                            for ev in req.get("matched_evidence") or []:
                                cleaned_ev = (
                                    str(ev)
                                    .replace("`", "")
                                    .replace("|", "\\|")
                                    .replace("\n", " ")
                                    .strip()
                                )
                                if (
                                    cleaned_ev
                                    and cleaned_ev not in ev_tokens
                                    and len(ev_tokens) < 4
                                ):
                                    ev_tokens.append(cleaned_ev)
                ev_display = ", ".join(f"`{t}`" for t in ev_tokens) if ev_tokens else "-"
                lines.append(
                    f"| {link} | {title} | **{status_labels.get(st, st)}** | {ev_display} |"
                )

    return lines
