"""Unit and integration tests for Emoji Reaction & Thread-Reply Adaptive Learning (OP-202)."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agents.critic import SelfReflectionCritic
from agents.models import AgentResult, Finding, ReviewState, Severity
from github_.client import GitHubClient
from github_.inline_comments import OpenRabbitCommentMeta
from github_.models import CommentReaction, PullRequestReviewComment, User
from memory.reaction_learning import (
    AdaptiveFeedbackStore,
    AdaptiveLearningConfig,
    classify_reaction_content,
    classify_thread_reply_feedback,
    is_eligible_feedback_author,
)
from memory.store import SQLitePullRequestMemory


def _make_meta(
    *,
    category: str = "architecture",
    severity: str = "medium",
    file: str = "src/service.py",
    line: int = 24,
    title: str = "Function Cognitive Complexity Too High [HLTH002]",
) -> OpenRabbitCommentMeta:
    return OpenRabbitCommentMeta(
        kind="code_review",
        severity=severity,
        category=category,
        file=file,
        line=line,
        title=title,
    )


def _make_finding(
    *,
    category: str = "architecture",
    severity: Severity = Severity.medium,
    file: str = "src/service.py",
    line: int = 24,
    confidence: float = 0.80,
    title: str = "Function Cognitive Complexity Too High [HLTH002]",
    reason: str = "Cognitive complexity is 19, above 15.",
) -> Finding:
    return Finding(
        severity=severity,
        category=category,
        file=file,
        line=line,
        confidence=confidence,
        title=title,
        reason=reason,
        suggestion="Extract helper functions.",
        fix="",
    )


def test_reaction_and_thread_reply_sentiment_classification() -> None:
    assert classify_reaction_content("+1") == 1
    assert classify_reaction_content("rocket") == 1
    assert classify_reaction_content("-1") == -1
    assert classify_reaction_content("confused") == -1
    assert classify_reaction_content("eyes") is None

    assert classify_thread_reply_feedback("False positive, this is intended behavior.") == -1
    assert classify_thread_reply_feedback("This warning is not helpful here.") == -1
    assert classify_thread_reply_feedback("Good catch! Fixed in a1b2c3d4.") == 1
    assert classify_thread_reply_feedback("This is NOT a false positive, great catch.") == 1

    # Quoted text and HTML details footers must not self-trigger
    quoted = "> False positive\n\nCan you explain why this happens?"
    assert classify_thread_reply_feedback(quoted) is None
    assert classify_thread_reply_feedback("/openrabbit explain") is None

    assert is_eligible_feedback_author("alice") is True
    assert is_eligible_feedback_author("dependabot[bot]") is False
    assert is_eligible_feedback_author("openrabbit") is False
    assert is_eligible_feedback_author("helper-bot", user_type="Bot") is False


def test_vote_flip_idempotency_auto_suppression_and_reaction_sync(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    memory = SQLitePullRequestMemory(db_path)
    store = AdaptiveFeedbackStore(
        db_path,
        config=AdaptiveLearningConfig(
            auto_suppress_min_downvotes=3,
            auto_suppress_min_net_negative=2,
        ),
    )
    repo = "acme/api"
    meta = _make_meta()

    # Bot vote is ignored
    bot_out = store.record_reaction(
        repo=repo,
        pr_number=10,
        comment_id=101,
        comment_meta=meta,
        author_login="macroscopeapp[bot]",
        content="-1",
        memory=memory,
    )
    assert bot_out.recorded_events == ()

    # Alice votes +1 then flips to -1 on comment 101 -> only 1 downvote counted for Alice
    store.record_reaction(
        repo=repo,
        pr_number=10,
        comment_id=101,
        comment_meta=meta,
        author_login="alice",
        content="+1",
        memory=memory,
    )
    flip_out = store.record_reaction(
        repo=repo,
        pr_number=10,
        comment_id=101,
        comment_meta=meta,
        author_login="alice",
        content="-1",
        memory=memory,
    )
    assert flip_out.pattern_stats is not None
    assert flip_out.pattern_stats.upvotes == 0
    assert flip_out.pattern_stats.downvotes == 1
    assert flip_out.promoted_learning is None

    # Bob replies "false positive" on comment 102, Carol reacts -1 on comment 103 -> 3 distinct downvoters!
    store.record_thread_reply(
        repo=repo,
        pr_number=11,
        root_comment_id=102,
        root_meta=meta,
        author_login="bob",
        reply_body="False positive on this parser.",
        memory=memory,
    )
    promo_out = store.record_reaction(
        repo=repo,
        pr_number=12,
        comment_id=103,
        comment_meta=meta,
        author_login="carol",
        content="-1",
        memory=memory,
        source_url="https://github.com/acme/api/pull/12#discussion_r103",
    )
    assert promo_out.pattern_stats is not None
    assert promo_out.pattern_stats.auto_suppressed is True
    assert promo_out.promoted_learning is not None
    assert promo_out.promoted_learning.instruction == "Do not flag [hlth002]"

    # Repeat downvote does not create duplicate learning rows
    dup_out = store.record_reaction(
        repo=repo,
        pr_number=12,
        comment_id=103,
        comment_meta=meta,
        author_login="dave",
        content="-1",
        memory=memory,
    )
    assert dup_out.promoted_learning is None
    assert len(memory.list_learnings(repo)) == 1

    # sync_comment_reactions removes deleted reactions cleanly
    now = datetime.now(UTC)
    comment_101 = PullRequestReviewComment(
        id=101,
        user=User(login="openrabbit[bot]", id=1),
        body=f"High complexity\n{meta.to_comment_tag()}",
        path="src/service.py",
        line=24,
        html_url="https://github.com/acme/api/pull/10#discussion_r101",
        created_at=now,
        updated_at=now,
    )
    # Empty reactions list on GitHub clears Alice's reaction on comment 101
    sync_out = store.sync_comment_reactions(
        repo=repo,
        pr_number=10,
        comment=comment_101,
        reactions=[],
        memory=memory,
    )
    assert sync_out.recorded_events == ()
    assert sync_out.pattern_stats is not None
    assert sync_out.pattern_stats.downvotes == 3  # bob, carol, dave remain


@pytest.mark.asyncio
async def test_protected_security_rules_never_auto_suppress_or_downweight_in_critic(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sec_memory.db"
    memory = SQLitePullRequestMemory(db_path)
    store = AdaptiveFeedbackStore(db_path)
    repo = "acme/api"

    sec_meta = _make_meta(
        category="security",
        severity="critical",
        title="GitHub Personal Access Token [SEC001]",
    )
    for idx, user in enumerate(("alice", "bob", "carol", "dave"), start=1):
        out = store.record_reaction(
            repo=repo,
            pr_number=20,
            comment_id=200 + idx,
            comment_meta=sec_meta,
            author_login=user,
            content="-1",
            memory=memory,
        )
        assert out.promoted_learning is None

    # Even if an admin manually added "Do not flag [sec001]", SelfReflectionCritic must retain SEC001!
    memory.add_learning(repo=repo, instruction="Do not flag [sec001]")
    sec_finding = _make_finding(
        category="security",
        severity=Severity.critical,
        confidence=0.95,
        title="GitHub Personal Access Token [SEC001]",
        reason="Detected hardcoded GitHub token.",
    )

    # Also test positive boost + auto-suppressed noisy non-security rule in the same Critic pass
    good_meta = _make_meta(
        category="bug",
        severity="high",
        title="Unchecked None return from lookup",
    )
    for idx, user in enumerate(("alice", "bob", "carol"), start=1):
        store.record_reaction(
            repo=repo,
            pr_number=21,
            comment_id=300 + idx,
            comment_meta=good_meta,
            author_login=user,
            content="+1",
        )
    good_finding = _make_finding(
        category="bug",
        severity=Severity.high,
        file="src/users.py",
        line=44,
        confidence=0.80,
        title="Unchecked None return from lookup",
        reason="lookup_user() can return None before attribute access.",
    )

    noisy_meta = _make_meta(
        category="style",
        severity="low",
        title="Prefer shorter variable name",
    )
    for idx, user in enumerate(("alice", "bob", "carol"), start=1):
        store.record_reaction(
            repo=repo,
            pr_number=22,
            comment_id=400 + idx,
            comment_meta=noisy_meta,
            author_login=user,
            content="-1",
        )
    noisy_finding = _make_finding(
        category="style",
        severity=Severity.low,
        file="src/style.py",
        line=5,
        confidence=0.70,
        title="Prefer shorter variable name",
        reason="Variable name is slightly verbose.",
    )

    pr_history = SimpleNamespace(
        repo=repo,
        learnings=memory.list_learnings(repo),
    )
    critic = SelfReflectionCritic(feedback_store=store)
    state: ReviewState = {
        "pr_history": pr_history,  # type: ignore[typeddict-item]
        "agent_results": [
            AgentResult(
                agent="security",
                findings=[sec_finding, good_finding, noisy_finding],
                confidence=0.8,
                execution_time=0.1,
            )
        ],
    }
    report = await critic.verify(state)
    verified_titles = {f.title: f for f in report.verified_findings}

    # Protected SEC001 kept at >= 0.95 confidence; good_finding boosted > 0.80; noisy_finding suppressed!
    assert "GitHub Personal Access Token [SEC001]" in verified_titles
    assert verified_titles["GitHub Personal Access Token [SEC001]"].confidence >= 0.95
    assert "Unchecked None return from lookup" in verified_titles
    assert verified_titles["Unchecked None return from lookup"].confidence > 0.80
    assert "Prefer shorter variable name" not in verified_titles
    assert any(r.reason == "suppressed_by_adaptive_feedback" for r in report.rejected_findings)


@pytest.mark.asyncio
async def test_github_client_lists_review_and_issue_comment_reactions() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/api/pulls/comments/55/reactions":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9001,
                        "content": "+1",
                        "created_at": "2026-12-29T12:00:00Z",
                        "user": {"id": 7, "login": "alice"},
                    }
                ],
            )
        if request.url.path == "/repos/acme/api/issues/comments/77/reactions":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9002,
                        "content": "-1",
                        "created_at": "2026-12-29T12:01:00Z",
                        "user": {"id": 8, "login": "bob"},
                    }
                ],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with GitHubClient(token="test-token", transport=transport) as client:
        pr_reactions = await client.list_pull_review_comment_reactions("acme", "api", 55)
        issue_reactions = await client.list_issue_comment_reactions("acme", "api", 77)

    assert len(pr_reactions) == 1
    assert isinstance(pr_reactions[0], CommentReaction)
    assert pr_reactions[0].content == "+1"
    assert pr_reactions[0].user is not None and pr_reactions[0].user.login == "alice"

    assert len(issue_reactions) == 1
    assert issue_reactions[0].content == "-1"
    with pytest.raises(ValueError, match="positive integer"):
        await client.list_pull_review_comment_reactions("acme", "api", 0)


@pytest.mark.parametrize("mod_name", ["agents", "memory", "github_"])
def test_fresh_process_imports_have_no_circular_dependencies(mod_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {mod_name}"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
