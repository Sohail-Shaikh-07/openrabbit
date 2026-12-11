"""Tests for Approvability Preview Mode, GitHub APPROVE, and thread auto-rerun (OP-188)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agents.models import Finding, Severity
from api.dispatch import ReviewThreadWebhookEvent, WebhookEventDispatcher
from cli.commands.start import build_workspace_approvability_thread_handler
from configs import ApprovabilitySettings, RepositorySettings, Settings
from github_ import (
    CHECK_NAME_APPROVABILITY,
    CheckRun,
    GitHubAPIError,
    GitHubClient,
    PullRequest,
    PullRequestFile,
    PullRequestPayload,
    PullRequestReview,
    PullRequestReviewThread,
    RepositoryHandle,
    Review,
    ReviewThreadCommentSummary,
    parse_patch,
)
from github_.pr import ParsedFile
from quality.models import ToolRunResult, ToolStatus
from review_controls.approvability import parse_approvability_markdown
from review_controls.approvability_runner import (
    ApprovabilityCoordinator,
    FileApprovabilityStateStore,
)


def _pr(number: int = 55, sha: str = "a" * 40) -> PullRequest:
    return PullRequest.model_validate(
        {
            "number": number,
            "title": "Update docs guide",
            "state": "open",
            "draft": False,
            "user": {"login": "alice", "id": 1},
            "head": {"ref": "docs/guide", "sha": sha, "label": "alice:docs/guide"},
            "base": {"ref": "main", "sha": "b" * 40, "label": "o:main"},
            "created_at": "2026-12-11T00:00:00Z",
            "updated_at": "2026-12-11T00:00:00Z",
            "labels": [],
        }
    )


def _docs_payload(number: int = 55, sha: str = "a" * 40) -> PullRequestPayload:
    patch = "@@ -1,1 +1,2 @@\n # Guide\n+Clarify webhook port.\n"
    raw = PullRequestFile(
        filename="docs/guide.md",
        status="modified",
        additions=1,
        deletions=0,
        changes=1,
        patch=patch,
    )
    return PullRequestPayload(
        pull_request=_pr(number, sha),
        files=[ParsedFile(file=raw, hunks=parse_patch(patch))],
        commits=[],
        linked_issues=[],
    )


@pytest.mark.asyncio
async def test_graphql_list_pull_review_threads_pagination_enterprise_url_and_errors() -> None:
    seen_urls: list[str] = []

    def _ghes_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        body = json.loads(request.content.decode("utf-8"))
        cursor = body["variables"]["cursor"]
        if cursor == "ERR":
            return httpx.Response(200, json={"errors": [{"message": "Rate limited"}]})
        if cursor is None:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": True, "endCursor": "CUR1"},
                                    "nodes": [
                                        {
                                            "id": "PRRT_1",
                                            "isResolved": False,
                                            "isOutdated": False,
                                            "path": "docs/guide.md",
                                            "line": 2,
                                            "comments": {
                                                "nodes": [
                                                    {
                                                        "databaseId": 101,
                                                        "body": "Fix wording",
                                                        "author": {"login": "openrabbit[bot]"},
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                }
                            }
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "id": "PRRT_2",
                                        "isResolved": True,
                                        "isOutdated": True,
                                        "path": "docs/guide.md",
                                        "line": 5,
                                        "comments": {"nodes": []},
                                    }
                                ],
                            }
                        }
                    }
                }
            },
        )

    async with GitHubClient(
        "tok",
        base_url="https://github.example.com/api/v3",
        transport=httpx.MockTransport(_ghes_handler),
    ) as client:
        threads = await client.list_pull_review_threads("o", "r", 55)
        with pytest.raises(GitHubAPIError, match="exceeded pagination limit"):
            await client.list_pull_review_threads("o", "r", 55, max_pages=1)

    assert len(seen_urls) == 3
    assert all(url == "https://github.example.com/api/graphql" for url in seen_urls)
    assert len(threads) == 2
    assert threads[0].node_id == "PRRT_1"
    assert threads[0].is_resolved is False
    assert threads[0].comments[0].author_login == "openrabbit[bot]"
    assert threads[1].is_resolved is True


@pytest.mark.asyncio
async def test_preview_mode_vs_active_approve_dedup_422_and_fail_closed_graphql(
    tmp_path: Path,
) -> None:
    store = FileApprovabilityStateStore(tmp_path / "approvability_state.json")
    coordinator = ApprovabilityCoordinator(
        settings=ApprovabilitySettings(invocation="always"),
        state_store=store,
    )

    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"
    handle.owner = "o"
    handle.repo = "r"
    handle.client = AsyncMock(spec=GitHubClient)
    handle.client.create_check_run.return_value = CheckRun.model_validate(
        {
            "id": 300,
            "name": CHECK_NAME_APPROVABILITY,
            "head_sha": "a" * 40,
            "status": "completed",
            "conclusion": "neutral",
        }
    )

    # 1. Fail-closed when GraphQL `list_pull_review_threads` errors and `unresolved_threads=None`.
    handle.list_pull_review_threads.side_effect = GitHubAPIError(502, "GraphQL unavailable")
    active_policy = parse_approvability_markdown(
        "---\npreview: false\nalwaysApprove: ['docs/**']\n---\n"
    )
    fail_closed_res = await coordinator.evaluate_and_publish(
        _docs_payload(),
        handle=handle,
        policy=active_policy,
        unresolved_threads=None,
    )
    assert fail_closed_res.decision.verdict == "needs_human_approval"
    assert fail_closed_res.approval_status == "not_eligible"
    handle.create_review.assert_not_called()

    # 2. Preview Mode records `preview_only` and NEVER calls `create_review`.
    preview_policy = parse_approvability_markdown(
        "---\npreview: true\nalwaysApprove: ['docs/**']\n---\n"
    )
    prev_res = await coordinator.evaluate_and_publish(
        _docs_payload(),
        handle=handle,
        policy=preview_policy,
        unresolved_threads=0,
    )
    assert prev_res.decision.verdict == "would_approve"
    assert prev_res.approval_status == "preview_only"
    handle.create_review.assert_not_called()

    # 3. Active mode submits `APPROVE` pinned to `commit_id=head_sha`, then deduplicates on repeat.
    handle.list_pull_reviews.return_value = []
    handle.create_review.return_value = Review.model_validate(
        {
            "id": 901,
            "body": "Approved",
            "state": "APPROVED",
            "html_url": "https://github.com/o/r/pull/55#pullrequestreview-901",
        }
    )
    act_res = await coordinator.evaluate_and_publish(
        _docs_payload(),
        handle=handle,
        policy=active_policy,
        unresolved_threads=0,
    )
    assert act_res.decision.verdict == "approve"
    assert act_res.approval_status == "approved"
    handle.create_review.assert_awaited_once()
    assert handle.create_review.await_args.kwargs["event"] == "APPROVE"
    assert handle.create_review.await_args.kwargs["commit_id"] == "a" * 40

    # Existing active bot approval on same SHA -> `already_approved`
    handle.list_pull_reviews.return_value = [
        PullRequestReview.model_validate(
            {
                "id": 901,
                "user": {"login": "openrabbit[bot]", "id": 5},
                "state": "APPROVED",
                "commit_id": "a" * 40,
                "html_url": "https://github.com/o/r/pull/55#pullrequestreview-901",
            }
        )
    ]
    dup_res = await coordinator.evaluate_and_publish(
        _docs_payload(),
        handle=handle,
        policy=active_policy,
        unresolved_threads=0,
    )
    assert dup_res.approval_status == "already_approved"
    assert handle.create_review.await_count == 1

    # 4. Self-approval `422` in PAT mode handled gracefully (`rejected_by_github`).
    handle.list_pull_reviews.return_value = []
    handle.create_review.side_effect = GitHubAPIError(422, "Can not approve your own pull request")
    pat_res = await coordinator.evaluate_and_publish(
        _docs_payload(),
        handle=handle,
        policy=active_policy,
        unresolved_threads=0,
    )
    assert pat_res.approval_status == "rejected_by_github"

    persisted = store.load()
    assert len(persisted.ledger) == 5
    assert "o/r#55" in persisted.snapshots


@pytest.mark.asyncio
async def test_thread_resolution_would_approve_fast_path_sticky_blockers_and_webhook_dispatch(
    tmp_path: Path,
) -> None:
    (tmp_path / ".openrabbit").mkdir()
    # Notice `autoRerun: false`! Macroscope parity: if the PR was already `eligible_once_threads_resolved`
    # + `custom_guidelines_verified` ("Would Approve" once comments resolved), resolving the final
    # thread STILL approves automatically!
    (tmp_path / ".openrabbit" / "approvability.md").write_text(
        "---\nmode: permissive\npreview: false\nautoRerun: false\nalwaysApprove: ['docs/**']\n---\n",
        encoding="utf-8",
    )

    settings = Settings(
        repository=RepositorySettings(target="o/r"),
        approvability=ApprovabilitySettings(invocation="automatic_with_file", auto_rerun=False),
    )
    store = FileApprovabilityStateStore(tmp_path / ".openrabbit" / "approvability_state.json")
    coordinator = ApprovabilityCoordinator(
        workspace_root=tmp_path,
        settings=settings.approvability,
        state_store=store,
    )

    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"
    handle.owner = "o"
    handle.repo = "r"
    handle.client = AsyncMock(spec=GitHubClient)
    handle.client.create_check_run.return_value = CheckRun.model_validate(
        {
            "id": 400,
            "name": CHECK_NAME_APPROVABILITY,
            "head_sha": "a" * 40,
            "status": "completed",
            "conclusion": "success",
        }
    )
    handle.client.list_check_runs_for_ref.return_value = []
    handle.get_pull_request.return_value = _pr(55, "a" * 40)
    handle.list_pull_files.return_value = [f.file for f in _docs_payload(55, "a" * 40).files]
    handle.list_pull_reviews.return_value = []
    handle.create_review.return_value = Review.model_validate(
        {
            "id": 950,
            "body": "Approved",
            "state": "APPROVED",
            "html_url": "https://github.com/o/r/pull/55#pullrequestreview-950",
        }
    )

    # Initial review has 2 unresolved threads (and 1 Medium inline finding).
    initial = await coordinator.evaluate_and_publish(
        _docs_payload(55, "a" * 40),
        handle=handle,
        findings=[
            Finding(
                severity=Severity.medium,
                category="bug",
                file="docs/guide.md",
                line=2,
                title="Clarify port",
                reason="Port mismatch",
                suggestion="Use 8080",
                confidence=0.9,
            )
        ],
        unresolved_threads=2,
    )
    assert initial.decision.verdict == "needs_human_approval"
    assert initial.decision.eligible_once_threads_resolved is True
    handle.create_review.assert_not_called()

    # 1. Resolve thread PRRT_1 while PRRT_2 is still open -> `threads_remaining`, no approval yet.
    handle.list_pull_review_threads.return_value = [
        PullRequestReviewThread(
            node_id="PRRT_1",
            is_resolved=True,
            comments=[ReviewThreadCommentSummary(id=1, author_login="openrabbit[bot]")],
        ),
        PullRequestReviewThread(
            node_id="PRRT_2",
            is_resolved=False,
            comments=[ReviewThreadCommentSummary(id=2, author_login="bob")],
        ),
    ]
    step1 = await coordinator.handle_review_thread_event(
        ReviewThreadWebhookEvent(
            action="resolved",
            repository="o/r",
            pr_number=55,
            thread_node_id="PRRT_1",
        ),
        handle=handle,
    )
    assert step1.action == "threads_remaining"
    assert step1.unresolved_threads == 1
    handle.create_review.assert_not_called()

    # 2. Resolve final thread PRRT_2 via WebhookEventDispatcher (even with GraphQL lag where
    # PRRT_2 still returns `is_resolved=False`) -> approves immediately!
    thread_hook = build_workspace_approvability_thread_handler(
        settings,
        handle=handle,
        workspace=tmp_path,
        coordinator=coordinator,
    )
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=handle,
        handler=AsyncMock(),
        on_review_thread_event=thread_hook,
    )
    plan = dispatcher.prepare(
        "pull_request_review_thread",
        {
            "repository": {"full_name": "o/r"},
            "action": "resolved",
            "pull_request": {"number": 55, "base": {"repo": {"full_name": "o/r"}}},
            "thread": {"node_id": "PRRT_2", "comments": [{"id": 2}]},
            "sender": {"login": "alice"},
        },
    )
    assert plan.request is not None
    await dispatcher.dispatch(plan.request)
    handle.create_review.assert_awaited_once()
    assert store.load().snapshots["o/r#55"].verdict == "approve"

    # 3. Sticky non-thread blocker test: if PR #56 had a failed pytest quality gate + 1 thread,
    # resolving the thread even with `autoRerun: true` MUST NOT erase the failed quality gate!
    (tmp_path / ".openrabbit" / "approvability.md").write_text(
        "---\nmode: permissive\npreview: false\nautoRerun: true\nalwaysApprove: ['docs/**']\n---\n",
        encoding="utf-8",
    )
    handle.get_pull_request.return_value = _pr(56, "c" * 40)
    handle.list_pull_files.return_value = [f.file for f in _docs_payload(56, "c" * 40).files]
    await coordinator.evaluate_and_publish(
        _docs_payload(56, "c" * 40),
        handle=handle,
        unresolved_threads=1,
        quality_results=[
            ToolRunResult(
                tool="pytest",
                command=["pytest"],
                status=ToolStatus.failed,
                exit_code=1,
                duration_ms=50,
                diagnostics=[],
                summary="1 failed",
            )
        ],
    )
    handle.list_pull_review_threads.return_value = [
        PullRequestReviewThread(node_id="PRRT_9", is_resolved=True)
    ]
    sticky_res = await coordinator.handle_review_thread_event(
        ReviewThreadWebhookEvent(
            action="resolved",
            repository="o/r",
            pr_number=56,
            thread_node_id="PRRT_9",
        ),
        handle=handle,
    )
    assert sticky_res.action == "evaluated"
    assert sticky_res.execution is not None
    assert sticky_res.execution.decision.verdict == "needs_human_approval"
    assert any("pytest" in r for r in sticky_res.execution.decision.blocking_reasons)

    # 4. Thread resolved on an unreviewed head SHA (`same_sha_snapshot is None`) fails closed
    # instead of approving without a full review snapshot!
    handle.get_pull_request.return_value = _pr(57, "d" * 40)
    handle.list_pull_files.return_value = [f.file for f in _docs_payload(57, "d" * 40).files]
    unreviewed_res = await coordinator.handle_review_thread_event(
        ReviewThreadWebhookEvent(
            action="resolved",
            repository="o/r",
            pr_number=57,
            thread_node_id="PRRT_9",
        ),
        handle=handle,
    )
    assert unreviewed_res.action == "evaluated"
    assert unreviewed_res.execution is not None
    assert unreviewed_res.execution.decision.verdict == "needs_human_approval"
    assert unreviewed_res.execution.approval_status == "not_eligible"
    assert any(
        "No verified review snapshot exists" in r
        for r in unreviewed_res.execution.decision.blocking_reasons
    )
