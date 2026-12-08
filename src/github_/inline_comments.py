"""Next-gen inline PR review comment formatting and metadata (OP-182).

Produces Macroscope- and CodeRabbit-style inline review comments featuring:

1. **Severity Pill + File/Line Chip**: e.g. ``🟠 **High** `api/server.py:42` ``
2. **Concise Engineering Prose**: clear root cause and actionable fix guidance.
3. **Safe Committable GitHub ``suggestion`` Blocks**: emitted only when anchored
   to a single diff line with a single-line replacement or an explicit verified
   ``start_line..end_line`` span, preserving leading indentation byte-for-byte;
   otherwise falls back to a syntax-highlighted fenced code block so clicking
   "Commit suggestion" on GitHub can never corrupt surrounding code.
4. **Collapsible Agent Action Footer**:
   ``🚀 Reply "fix it for me" or copy this AI Prompt for your agent`` with a
   fence-safe, self-contained prompt ready for coding agents.
5. **Machine-Readable HTML Metadata** (``<!-- openrabbit-meta: {...} -->``):
   losslessly round-trips ``file``, ``line``, ``start_line``, ``severity``,
   ``category``, and ``title`` for downstream ``"fix it for me"`` replies
   (``OP-183``) and reaction learning (``OP-202``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from agents.models import Finding, Severity
from github_.models import ReviewComment

OPENRABBIT_META_PREFIX = "<!-- openrabbit-meta: "
OPENRABBIT_META_SUFFIX = " -->"

_META_RE = re.compile(r"<!--\s*openrabbit-meta:\s*(\{.*?\})\s*-->", re.DOTALL)

_SEVERITY_PILL: dict[Severity, str] = {
    Severity.critical: "🔴 **Critical**",
    Severity.high: "🟠 **High**",
    Severity.medium: "🟡 **Medium**",
    Severity.low: "🔵 **Low**",
}

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".sh": "bash",
    ".sql": "sql",
}


@dataclass(frozen=True)
class OpenRabbitCommentMeta:
    """Structured metadata embedded invisibly in an OpenRabbit inline comment."""

    kind: str
    severity: str
    category: str
    file: str
    line: int
    title: str
    start_line: int | None = None

    def to_comment_tag(self) -> str:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "severity": self.severity,
            "category": self.category,
            "file": self.file,
            "line": self.line,
            "title": self.title,
        }
        if self.start_line is not None:
            payload["start_line"] = self.start_line
        encoded = json.dumps(payload, separators=(",", ":")).replace("--", r"\u002d\u002d")
        return f"{OPENRABBIT_META_PREFIX}{encoded}{OPENRABBIT_META_SUFFIX}"


def extract_openrabbit_comment_meta(body: str | None) -> OpenRabbitCommentMeta | None:
    """Extract :class:`OpenRabbitCommentMeta` from a PR review comment body."""
    if not body:
        return None
    match = _META_RE.search(body)
    if match is None:
        return None
    try:
        raw = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    file_val = raw.get("file")
    line_val = raw.get("line")
    sev_val = raw.get("severity")
    cat_val = raw.get("category")
    title_val = raw.get("title")
    if (
        not isinstance(file_val, str)
        or not isinstance(sev_val, str)
        or not isinstance(cat_val, str)
        or not isinstance(title_val, str)
        or isinstance(line_val, bool)
        or not isinstance(line_val, int)
    ):
        return None
    raw_start = raw.get("start_line")
    start_line = (
        raw_start
        if isinstance(raw_start, int) and not isinstance(raw_start, bool) and raw_start >= 1
        else None
    )
    return OpenRabbitCommentMeta(
        kind=str(raw.get("kind") or "code_review"),
        severity=sev_val,
        category=cat_val,
        file=file_val,
        line=line_val,
        title=title_val,
        start_line=start_line,
    )


def normalize_repo_path(file_path: str) -> str:
    """Normalize a repository-relative path to clean POSIX form."""
    cleaned = file_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _compact_location_chip(file_path: str, line: int, start_line: int | None) -> str:
    normalized = normalize_repo_path(file_path)
    parts = [p for p in normalized.split("/") if p]
    short_path = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "file")
    safe_path = short_path.replace("`", "")
    if line >= 1:
        if start_line is not None and 1 <= start_line < line:
            return f"`{safe_path}:{start_line}-{line}`"
        return f"`{safe_path}:{line}`"
    return f"`{safe_path}`"


def _infer_fence_language(file_path: str) -> str:
    suffix = PurePosixPath(file_path.strip().replace("\\", "/")).suffix.lower()
    return _EXT_TO_LANG.get(suffix, "")


def _fence_for_content(content: str, *, minimum: int = 3) -> str:
    runs = [len(m.group(0)) for m in re.finditer(r"`+", content)]
    needed = max([minimum, *(r + 1 for r in runs)])
    return "`" * needed


def _trim_blank_outer_lines_preserving_indent(snippet: str) -> str:
    lines = snippet.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _is_safe_committable_suggestion(
    snippet: str,
    *,
    anchored_line: int | None,
    has_verified_span: bool,
) -> bool:
    if not has_verified_span or anchored_line is None or anchored_line < 1:
        return False
    if not snippet or "```" in snippet:
        return False
    raw_lines = snippet.split("\n")
    for ln in raw_lines:
        stripped = ln.lstrip()
        if stripped.startswith(("@@ ", "--- ", "+++ ")):
            return False
    return True


def build_agent_fix_prompt(
    finding: Finding,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    unanchored: bool = False,
) -> str:
    """Build a self-contained copy-pasteable AI prompt for fixing ``finding``."""
    normalized_path = normalize_repo_path(finding.file)
    target_end = 0 if unanchored else (end_line if end_line is not None else finding.line)
    if target_end >= 1:
        if start_line is not None and 1 <= start_line < target_end:
            loc = f"In file @{normalized_path} around lines {start_line}-{target_end}:"
        else:
            loc = f"In file @{normalized_path} around line {target_end}:"
    else:
        loc = f"In file @{normalized_path}:"

    parts = [
        loc,
        "",
        f"{finding.title.strip()}: {finding.reason.strip()}",
        "",
        f"Suggested fix: {finding.suggestion.strip()}",
    ]
    return "\n".join(parts)


def format_inline_review_comment(
    finding: Finding,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    unanchored: bool = False,
    committable: bool = True,
    verified_replacement: bool = False,
    include_agent_prompt: bool = True,
) -> ReviewComment:
    """Format ``finding`` into a GitHub :class:`ReviewComment` with rich UX."""
    normalized_file = normalize_repo_path(finding.file)
    if unanchored:
        target_line: int | None = None
    elif end_line is not None:
        target_line = end_line if end_line > 0 else None
    else:
        target_line = finding.line if finding.line > 0 else None

    explicit_span_verified = (
        not unanchored
        and start_line is not None
        and end_line is not None
        and 1 <= start_line <= end_line
    )
    effective_start = (
        start_line
        if (start_line is not None and target_line is not None and 1 <= start_line < target_line)
        else None
    )

    pill = _SEVERITY_PILL.get(finding.severity, "🟡 **Medium**")
    chip = _compact_location_chip(normalized_file, target_line or 0, effective_start)
    header = f"{pill} {chip} **{finding.title.strip()}**"

    sections: list[str] = [
        header,
        "",
        finding.reason.strip(),
    ]
    if finding.suggestion.strip():
        sections.extend(["", f"**Fix:** {finding.suggestion.strip()}"])

    cleaned_fix = _trim_blank_outer_lines_preserving_indent(finding.fix) if finding.fix else ""
    if cleaned_fix:
        if committable and _is_safe_committable_suggestion(
            cleaned_fix,
            anchored_line=target_line,
            has_verified_span=verified_replacement or explicit_span_verified,
        ):
            sections.extend(["", f"```suggestion\n{cleaned_fix}\n```"])
        else:
            lang = _infer_fence_language(normalized_file)
            fence = _fence_for_content(cleaned_fix)
            sections.extend(["", f"{fence}{lang}\n{cleaned_fix}\n{fence}"])

    if include_agent_prompt:
        prompt_text = build_agent_fix_prompt(
            finding,
            start_line=effective_start,
            end_line=target_line,
            unanchored=target_line is None,
        )
        prompt_fence = _fence_for_content(prompt_text)
        sections.extend(
            [
                "",
                "<details>",
                '<summary>🚀 Reply "<strong>fix it for me</strong>" or copy this '
                "<strong>AI Prompt</strong> for your agent:</summary>",
                "",
                f"{prompt_fence}text",
                prompt_text,
                prompt_fence,
                "</details>",
            ]
        )

    meta = OpenRabbitCommentMeta(
        kind="code_review",
        severity=finding.severity.name,
        category=finding.category,
        file=normalized_file,
        line=target_line or 0,
        title=finding.title.strip(),
        start_line=effective_start,
    )
    sections.append(meta.to_comment_tag())

    return ReviewComment(
        path=normalized_file,
        body="\n".join(sections),
        line=target_line,
        side="RIGHT" if target_line is not None else None,
        start_line=effective_start,
        start_side="RIGHT" if effective_start is not None else None,
    )
