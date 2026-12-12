"""GitHub review publisher for OpenRabbit.

Posts inline review comments (with Macroscope/CodeRabbit severity pills,
committable ``suggestion`` blocks, and ``AI Prompt`` footers) and a summary
review body to a pull request using the GitHub REST API. Supports either a
legacy token string or an injected :class:`GitHubClient` (e.g. authenticated
as a GitHub App installation).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from collections.abc import Set as AbstractSet

from configs.schema import MinCommentSeverity
from github_.client import GitHubClient
from github_.inline_comments import format_inline_review_comment, normalize_repo_path
from github_.models import ReviewComment
from ranking.ranker import RankedFinding
from review_controls.eligibility import filter_by_min_comment_severity

logger = logging.getLogger(__name__)

_SEVERITY_EMOJI = {
    "low": "🔵",
    "medium": "🟡",
    "high": "🟠",
    "critical": "🔴",
}

_SUMMARY_HEADER = "## OpenRabbit Review\n\n"
_NO_FINDINGS_BODY = "## OpenRabbit Review\n\nNo significant issues found. Looks good! ✅"


class GitHubPublisher:
    """Posts ranked findings as inline PR comments via the GitHub REST API."""

    def __init__(
        self,
        token: str = "",
        owner: str = "",
        repo: str = "",
        *,
        client: GitHubClient | None = None,
    ) -> None:
        if not token and client is None:
            raise ValueError("GitHubPublisher requires either a token or a GitHubClient")
        self._token = token
        self._owner = owner
        self._repo = repo
        self._client = client

    async def publish(
        self,
        *,
        pr_number: int,
        ranked: list[RankedFinding],
        head_sha: str,
        valid_diff_lines: Mapping[str, AbstractSet[int]] | None = None,
        replacement_spans: Mapping[tuple[str, int], tuple[int, int]] | None = None,
        committable_suggestions: bool = True,
        min_comment_severity: MinCommentSeverity = "off",
    ) -> None:
        """Post a GitHub pull request review from *ranked* findings."""
        eligible_ranked = filter_by_min_comment_severity(ranked, min_comment_severity)
        if not eligible_ranked:
            logger.info("No findings above severity threshold to publish for PR #%d", pr_number)
            return

        comments: list[ReviewComment] = []
        unanchored: list[RankedFinding] = []
        for rf in eligible_ranked:
            if valid_diff_lines is not None and not _is_line_in_diff(
                rf.finding.file, rf.finding.line, valid_diff_lines
            ):
                unanchored.append(rf)
            else:
                span = (
                    replacement_spans.get((normalize_repo_path(rf.finding.file), rf.finding.line))
                    if replacement_spans is not None
                    else None
                )
                comments.append(
                    _to_review_comment(
                        rf,
                        span=span,
                        committable=committable_suggestions,
                    )
                )

        body = _build_summary(eligible_ranked, unanchored=unanchored)

        if self._client is not None:
            review = await self._client.create_review(
                self._owner,
                self._repo,
                pr_number,
                body=body,
                event="COMMENT",
                comments=comments or None,
                commit_id=head_sha,
            )
        else:
            async with GitHubClient(token=self._token) as client:
                review = await client.create_review(
                    self._owner,
                    self._repo,
                    pr_number,
                    body=body,
                    event="COMMENT",
                    comments=comments or None,
                    commit_id=head_sha,
                )
        logger.info(
            "Posted review %d for PR #%d (%d comments)",
            review.id,
            pr_number,
            len(comments),
        )


def _is_line_in_diff(
    file_path: str,
    line: int,
    valid_diff_lines: Mapping[str, AbstractSet[int]],
) -> bool:
    if line <= 0:
        return False
    allowed = valid_diff_lines.get(normalize_repo_path(file_path))
    return allowed is not None and line in allowed


def _to_review_comment(
    rf: RankedFinding,
    *,
    span: tuple[int, int] | None = None,
    committable: bool = True,
) -> ReviewComment:
    return format_inline_review_comment(
        rf.finding,
        start_line=span[0] if span is not None else None,
        end_line=span[1] if span is not None else None,
        committable=committable,
    )


def _build_summary(
    ranked: list[RankedFinding],
    *,
    unanchored: list[RankedFinding] | None = None,
) -> str:
    count = len(ranked)
    lines = [
        _SUMMARY_HEADER,
        f"Found **{count}** issue{'s' if count != 1 else ''} across the PR.\n\n",
        "| Severity | File | Line | Title |\n",
        "|---|---|---|---|\n",
    ]
    for rf in ranked:
        f = rf.finding
        emoji = _SEVERITY_EMOJI.get(f.severity.name, "⚠️")
        lines.append(f"| {emoji} {f.severity.name.upper()} | `{f.file}` | {f.line} | {f.title} |\n")
    if unanchored:
        lines.append("\n### File-Level / Outside-Diff Findings\n\n")
        for rf in unanchored:
            rendered = format_inline_review_comment(
                rf.finding,
                committable=False,
            )
            lines.append(f"{rendered.body}\n\n---\n\n")
    return "".join(lines)
