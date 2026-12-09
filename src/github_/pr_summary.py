"""PR Description HTML Summary Markers and auto-updating summary injection (OP-180).

Implements Macroscope- and CodeRabbit-style PR description summary injection:

* Primary invisible HTML template markers:
  ``<!-- OpenRabbit's pull request summary starts here -->``
  ``<!-- OpenRabbit's pull request summary ends here -->``
* Shorthand template markers also supported:
  ``<!-- openrabbit:summary:start -->`` ... ``<!-- openrabbit:summary:end -->``
* Behavior when ``post_in_description=True``:
  1. If the PR description is empty, injects the summary wrapped in the primary
     start/end HTML markers so later human additions outside the markers remain
     untouched on future ``synchronize`` pushes.
  2. If the PR description contains a valid ordered marker pair, replaces only
     the section between the markers while preserving all surrounding text.
  3. Otherwise (human-authored description without markers), falls back cleanly
     to OpenRabbit's single sticky PR comment (``<!-- openrabbit:pr-summary -->``).
* Skips redundant ``PATCH`` calls when the target body is already byte-identical.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from github_.models import PullRequest
from github_.repository import RepositoryHandle

PR_SUMMARY_START_MARKER = "<!-- OpenRabbit's pull request summary starts here -->"
PR_SUMMARY_END_MARKER = "<!-- OpenRabbit's pull request summary ends here -->"

PR_SUMMARY_SHORT_START_MARKER = "<!-- openrabbit:summary:start -->"
PR_SUMMARY_SHORT_END_MARKER = "<!-- openrabbit:summary:end -->"

PR_SUMMARY_COMMENT_MARKER = "<!-- openrabbit:pr-summary -->"

_MARKER_PAIRS: tuple[tuple[str, str], ...] = (
    (PR_SUMMARY_START_MARKER, PR_SUMMARY_END_MARKER),
    (PR_SUMMARY_SHORT_START_MARKER, PR_SUMMARY_SHORT_END_MARKER),
)


@dataclass(frozen=True)
class PRSummarySyncResult:
    """Outcome of synchronizing a PR summary into description or comment."""

    target: Literal["description", "comment", "skipped"]
    action: Literal["created", "updated", "unchanged", "skipped"]
    pr_number: int
    html_url: str = ""
    comment_id: int | None = None


def _find_marker_span(
    description: str | None,
) -> tuple[str, str, int, int] | None:
    """Return ``(start_marker, end_marker, start_idx, end_idx)`` if valid."""
    if not description:
        return None
    for start_marker, end_marker in _MARKER_PAIRS:
        start_idx = description.find(start_marker)
        if start_idx == -1:
            continue
        end_idx = description.find(end_marker, start_idx + len(start_marker))
        if end_idx != -1:
            return (start_marker, end_marker, start_idx, end_idx)
    return None


def has_summary_markers(description: str | None) -> bool:
    """Return ``True`` when ``description`` contains a valid ordered marker pair."""
    return _find_marker_span(description) is not None


def extract_summary_section(description: str | None) -> str | None:
    """Return the Markdown inside the summary markers, or ``None`` if absent."""
    span = _find_marker_span(description)
    if span is None or description is None:
        return None
    start_marker, _, start_idx, end_idx = span
    inner = description[start_idx + len(start_marker) : end_idx]
    return inner.strip()


def can_inject_into_description(description: str | None) -> bool:
    """Return ``True`` when ``description`` is empty or contains valid summary markers."""
    if description is None or not description.strip():
        return True
    return has_summary_markers(description)


def _clean_summary_for_description(summary_markdown: str) -> str:
    lines = [
        line
        for line in summary_markdown.strip().splitlines()
        if line.strip() != PR_SUMMARY_COMMENT_MARKER
    ]
    cleaned = "\n".join(lines).strip()
    all_markers = tuple(marker for pair in _MARKER_PAIRS for marker in pair)
    while any(marker in cleaned for marker in all_markers):
        for marker in all_markers:
            cleaned = cleaned.replace(marker, "")
    return cleaned.strip()


def _ensure_comment_marker(summary_markdown: str) -> str:
    stripped = summary_markdown.strip()
    if PR_SUMMARY_COMMENT_MARKER in stripped:
        return stripped + "\n"
    return f"{PR_SUMMARY_COMMENT_MARKER}\n{stripped}\n"


def inject_pr_description_summary(
    existing_description: str | None,
    summary_markdown: str,
) -> tuple[str, bool]:
    """Inject ``summary_markdown`` into ``existing_description`` when safe.

    Returns ``(new_description, injected)``. When ``injected`` is ``False``,
    ``existing_description`` had human content without markers and is returned
    unmodified.
    """
    cleaned = _clean_summary_for_description(summary_markdown)
    if existing_description is None or not existing_description.strip():
        wrapped = f"{PR_SUMMARY_START_MARKER}\n{cleaned}\n{PR_SUMMARY_END_MARKER}\n"
        return (wrapped, True)

    span = _find_marker_span(existing_description)
    if span is None:
        return (existing_description, False)

    start_marker, end_marker, start_idx, end_idx = span
    prefix = existing_description[:start_idx]
    suffix = existing_description[end_idx + len(end_marker) :]
    replacement = f"{start_marker}\n{cleaned}\n{end_marker}"
    return (f"{prefix}{replacement}{suffix}", True)


async def sync_pr_summary(
    handle: RepositoryHandle,
    *,
    pr_number: int,
    summary_markdown: str,
    auto_summarize: bool = True,
    post_in_description: bool = True,
    current_pr: PullRequest | None = None,
    skip_unchanged: bool = True,
) -> PRSummarySyncResult:
    """Publish or update a PR summary in the PR description or sticky comment."""
    if not auto_summarize:
        return PRSummarySyncResult(
            target="skipped",
            action="skipped",
            pr_number=pr_number,
        )

    if post_in_description:
        pr = current_pr or await handle.get_pull_request(pr_number)
        updated_body, can_inject = inject_pr_description_summary(pr.body, summary_markdown)
        if can_inject:
            had_markers = has_summary_markers(pr.body)
            if skip_unchanged and (pr.body or "") == updated_body:
                return PRSummarySyncResult(
                    target="description",
                    action="unchanged",
                    pr_number=pr_number,
                    html_url=pr.html_url or "",
                )
            updated_pr = await handle.update_pull_request(pr_number, body=updated_body)
            return PRSummarySyncResult(
                target="description",
                action="updated" if had_markers else "created",
                pr_number=pr_number,
                html_url=updated_pr.html_url or pr.html_url or "",
            )

    comment_body = _ensure_comment_marker(summary_markdown)
    comments = await handle.list_issue_comments(pr_number)
    existing = next(
        (c for c in reversed(comments) if PR_SUMMARY_COMMENT_MARKER in c.body),
        None,
    )
    if existing is None:
        created = await handle.create_issue_comment(pr_number, body=comment_body)
        return PRSummarySyncResult(
            target="comment",
            action="created",
            pr_number=pr_number,
            html_url=created.html_url,
            comment_id=created.id,
        )
    if skip_unchanged and existing.body.strip() == comment_body.strip():
        return PRSummarySyncResult(
            target="comment",
            action="unchanged",
            pr_number=pr_number,
            html_url=existing.html_url,
            comment_id=existing.id,
        )
    updated = await handle.update_issue_comment(existing.id, body=comment_body)
    return PRSummarySyncResult(
        target="comment",
        action="updated",
        pr_number=pr_number,
        html_url=updated.html_url,
        comment_id=updated.id,
    )
