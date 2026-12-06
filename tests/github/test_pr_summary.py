"""Unit and integration tests for PR Description HTML Summary Markers (OP-180)."""

from __future__ import annotations

import json

import httpx
import pytest

from cli.commands.pr_summary import sync_formatted_pr_summary
from configs import ReviewSettings
from github_ import (
    PR_SUMMARY_COMMENT_MARKER,
    PR_SUMMARY_END_MARKER,
    PR_SUMMARY_SHORT_END_MARKER,
    PR_SUMMARY_SHORT_START_MARKER,
    PR_SUMMARY_START_MARKER,
    GitHubClient,
    RepositoryHandle,
    can_inject_into_description,
    extract_summary_section,
    has_summary_markers,
    inject_pr_description_summary,
    sync_pr_summary,
)


def _pr_payload(body: str | None) -> dict[str, object]:
    return {
        "number": 42,
        "title": "Add token cache",
        "state": "open",
        "draft": False,
        "user": {"login": "alice", "id": 1},
        "head": {"ref": "feat/cache", "sha": "a" * 40, "label": "alice:feat/cache"},
        "base": {"ref": "main", "sha": "b" * 40, "label": "o:main"},
        "created_at": "2026-08-01T00:00:00Z",
        "updated_at": "2026-08-01T01:00:00Z",
        "html_url": "https://github.com/o/r/pull/42",
        "labels": [],
        "body": body,
        "merged": False,
    }


def test_review_settings_summary_defaults() -> None:
    rs = ReviewSettings()
    assert rs.auto_summarize_prs is True
    assert rs.post_summary_in_pr_description is True


def test_inject_into_empty_and_marked_descriptions() -> None:
    # Empty description wraps in primary markers so later human edits stay safe.
    injected_empty, ok = inject_pr_description_summary(None, "## Summary\n\nFast path.")
    assert ok is True
    assert has_summary_markers(injected_empty) is True
    assert extract_summary_section(injected_empty) == "## Summary\n\nFast path."

    # Human edits above and below markers are preserved byte-for-byte on update.
    human_edited = f"Context from author.\n\n{injected_empty}\nCloses #99\n"
    updated, ok2 = inject_pr_description_summary(human_edited, "## Summary\n\nUpdated v2.")
    assert ok2 is True
    assert updated.startswith("Context from author.\n\n")
    assert updated.endswith("\nCloses #99\n")
    assert extract_summary_section(updated) == "## Summary\n\nUpdated v2."

    # Shorthand PR template markers are also supported.
    template = (
        "## Author Notes\nKeep small.\n\n"
        f"{PR_SUMMARY_SHORT_START_MARKER}\n{PR_SUMMARY_SHORT_END_MARKER}\n"
    )
    short_updated, ok3 = inject_pr_description_summary(template, "Short marker summary")
    assert ok3 is True
    assert extract_summary_section(short_updated) == "Short marker summary"


def test_human_description_without_or_malformed_markers_is_never_overwritten() -> None:
    plain_human = "This PR migrates the billing ledger. Do not overwrite me."
    assert can_inject_into_description(plain_human) is False
    unchanged, ok = inject_pr_description_summary(plain_human, "New summary")
    assert ok is False
    assert unchanged == plain_human

    # Reversed markers are rejected cleanly.
    reversed_markers = f"{PR_SUMMARY_END_MARKER}\ntext\n{PR_SUMMARY_START_MARKER}"
    assert has_summary_markers(reversed_markers) is False
    unchanged_rev, ok_rev = inject_pr_description_summary(reversed_markers, "New summary")
    assert ok_rev is False
    assert unchanged_rev == reversed_markers


@pytest.mark.asyncio
async def test_sync_pr_summary_description_lifecycle_and_unchanged_skip() -> None:
    state: dict[str, str | None] = {"body": ""}
    patch_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls
        if request.method == "GET" and request.url.path == "/repos/o/r/pulls/42":
            return httpx.Response(200, json=_pr_payload(state["body"]))
        if request.method == "PATCH" and request.url.path == "/repos/o/r/pulls/42":
            patch_calls += 1
            payload = json.loads(request.content.decode("utf-8"))
            state["body"] = payload["body"]
            return httpx.Response(200, json=_pr_payload(state["body"]))
        return httpx.Response(404)

    async with GitHubClient(token="ghs_tok", transport=httpx.MockTransport(handler)) as client:
        repo = RepositoryHandle("o", "r", client)

        # 1. Empty description -> injects markers ("created").
        r1 = await sync_pr_summary(repo, pr_number=42, summary_markdown="## Summary v1")
        assert r1.target == "description"
        assert r1.action == "created"
        assert patch_calls == 1
        assert state["body"] is not None
        assert PR_SUMMARY_START_MARKER in state["body"]

        # 2. Re-syncing identical summary -> skips PATCH ("unchanged").
        r2 = await sync_pr_summary(repo, pr_number=42, summary_markdown="## Summary v1")
        assert r2.target == "description"
        assert r2.action == "unchanged"
        assert patch_calls == 1

        # 3. Author adds text around markers, synchronize push updates summary -> "updated".
        state["body"] = f"Author intro\n\n{state['body']}\nCloses #12"
        r3 = await sync_pr_summary(repo, pr_number=42, summary_markdown="## Summary v2")
        assert r3.target == "description"
        assert r3.action == "updated"
        assert patch_calls == 2
        assert state["body"] is not None
        assert state["body"].startswith("Author intro")
        assert state["body"].endswith("Closes #12")
        assert "## Summary v2" in state["body"]


@pytest.mark.asyncio
async def test_sync_pr_summary_falls_back_to_sticky_comment_when_no_markers() -> None:
    comments: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/o/r/pulls/42":
            return httpx.Response(200, json=_pr_payload("Human PR description without markers"))
        if request.method == "GET" and request.url.path == "/repos/o/r/issues/42/comments":
            return httpx.Response(200, json=comments)
        if request.method == "POST" and request.url.path == "/repos/o/r/issues/42/comments":
            body = json.loads(request.content.decode("utf-8"))["body"]
            item = {
                "id": 301,
                "user": {"login": "openrabbit[bot]", "id": 7},
                "body": body,
                "html_url": "https://github.com/o/r/pull/42#issuecomment-301",
                "created_at": "2026-08-01T00:00:00Z",
                "updated_at": "2026-08-01T00:00:00Z",
            }
            comments.append(item)
            return httpx.Response(201, json=item)
        return httpx.Response(404)

    async with GitHubClient(token="ghs_tok", transport=httpx.MockTransport(handler)) as client:
        repo = RepositoryHandle("o", "r", client)
        res = await sync_formatted_pr_summary(
            repo,
            pr_number=42,
            summary={
                "state": "open",
                "head_sha": "abcdef12",
                "files_changed": 2,
                "description": {"summary": "Refactored cache TTL."},
            },
            post_in_description=True,
        )
        assert res.target == "comment"
        assert res.action == "created"
        assert res.comment_id == 301
        assert PR_SUMMARY_COMMENT_MARKER in str(comments[0]["body"])

        skipped = await sync_pr_summary(
            repo,
            pr_number=42,
            summary_markdown="ignored",
            auto_summarize=False,
        )
        assert skipped.target == "skipped"
        assert skipped.action == "skipped"
