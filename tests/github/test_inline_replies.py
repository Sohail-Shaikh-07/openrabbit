"""Tests for inline PR review reply triggers and thread dispatch (OP-183)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agents.models import Finding, Severity
from api.dispatch import ReviewCommentWebhookEvent, WebhookEventDispatcher
from cli.commands.start import build_workspace_inline_reply_handler
from configs import RepositorySettings, Settings
from configs.schema import MemorySettings
from github_ import (
    CommandState,
    FileCommandStateStore,
    GitHubClient,
    InlineFixOutcome,
    InlineFixRequest,
    InlineReplyProcessor,
    PullRequestReviewComment,
    RepositoryHandle,
    build_contextual_thread_question,
    extract_committable_suggestion,
    format_inline_review_comment,
    has_inline_fix_trigger,
    parse_inline_reply_trigger,
    safe_inline_repo_path,
    strip_non_trigger_content,
)
from memory.store import SQLitePullRequestMemory


def _sample_finding() -> Finding:
    return Finding(
        severity=Severity.high,
        category="security",
        file="src/db/queries.py",
        line=42,
        title="SQL string interpolation",
        reason="Interpolating user_id directly into SQL risks injection.",
        suggestion="Use a parameterized placeholder.",
        confidence=0.92,
        fix="    cursor.execute('SELECT * FROM users WHERE id = ?', (user_id,))",
    )


def _review_comment_json(
    comment_id: int,
    *,
    login: str = "openrabbit[bot]",
    body: str = "Review comment",
    path: str = "src/db/queries.py",
    line: int | None = 42,
    start_line: int | None = None,
    in_reply_to_id: int | None = None,
) -> dict[str, object]:
    return {
        "id": comment_id,
        "user": {"login": login, "id": 10},
        "body": body,
        "path": path,
        "line": line,
        "start_line": start_line,
        "in_reply_to_id": in_reply_to_id,
        "commit_id": "a" * 40,
        "html_url": f"https://github.com/o/r/pull/12#discussion_r{comment_id}",
        "created_at": "2026-12-08T08:00:00Z",
        "updated_at": "2026-12-08T08:00:00Z",
    }


@pytest.mark.parametrize(
    "body",
    [
        "fix it for me",
        "Please fix it for me on this branch",
        "fix this for me!",
        "fix it",
        "please fix this.",
        "Can you fix it?",
        "Could you please fix this?",
        "/openrabbit fix",
        "@openrabbit fix",
        "@openrabbit[bot] fix using pathlib.Path",
        "@openrabbit-code-reviewer[bot] fix it for me",
    ],
)
def test_has_inline_fix_trigger_matches_valid_requests(body: str) -> None:
    assert has_inline_fix_trigger(body) is True
    trigger = parse_inline_reply_trigger(body)
    assert trigger is not None
    assert trigger.kind == "fix_it"


@pytest.mark.parametrize(
    "body",
    [
        "I'll fix it in the next commit.",
        "I\u2019ll fix it in the next commit.",
        "I will fix this tomorrow.",
        "We'll fix it before release.",
        "Already fixed it locally.",
        "I have fixed this.",
        "Don't fix it for me, this is intentional.",
        "Don\u2019t fix it for me, this is intentional.",
        "Please do not fix this.",
        "We won't fix it in v2.1.",
        "We won\u2019t fix it in v2.1.",
        "You shouldn't fix this path.",
        '> 🚀 Reply "fix it for me" or copy this AI Prompt\n\nLooks intentional to me.',
        '<details><summary>Reply "fix it for me"</summary>prompt</details>\nAck, thanks!',
        "```text\nfix it for me\n```\nNot needed here.",
        "<!-- fix it for me -->\nLGTM",
    ],
)
def test_has_inline_fix_trigger_rejects_negations_self_statements_and_quotes(
    body: str,
) -> None:
    assert has_inline_fix_trigger(body) is False
    assert parse_inline_reply_trigger(body) is None


def test_strip_non_trigger_content_handles_nested_fences_and_details() -> None:
    formatted = format_inline_review_comment(_sample_finding(), verified_replacement=True)
    quoted = "\n".join(f"> {line}" for line in formatted.body.splitlines())
    reply = (
        f"{quoted}\n\n````markdown\n```suggestion\nfix it for me\n```\n````\n\n@openrabbit explain"
    )

    cleaned = strip_non_trigger_content(reply)
    assert cleaned == "@openrabbit explain"
    trigger = parse_inline_reply_trigger(reply)
    assert trigger is not None
    assert trigger.kind == "thread_question"
    assert trigger.explicit_mention is True


def test_parse_inline_reply_trigger_variants() -> None:
    fix_with_note = parse_inline_reply_trigger("@openrabbit[bot] fix use asyncpg parameter $1")
    assert fix_with_note is not None
    assert fix_with_note.kind == "fix_it"
    assert fix_with_note.explicit_mention is True
    assert fix_with_note.instruction == "use asyncpg parameter $1"

    ask_cmd = parse_inline_reply_trigger("/openrabbit ask could user_id be None here?")
    assert ask_cmd is not None
    assert ask_cmd.kind == "thread_question"
    assert ask_cmd.question == "could user_id be None here?"

    freeform_q = parse_inline_reply_trigger("@openrabbit is sqlite3 cursor thread-safe here?")
    assert freeform_q is not None
    assert freeform_q.kind == "thread_question"
    assert freeform_q.question == "is sqlite3 cursor thread-safe here?"

    learn_cmd = parse_inline_reply_trigger(
        "@openrabbit learn Always use parameterized SQL queries."
    )
    assert learn_cmd is not None
    assert learn_cmd.kind == "learn"
    assert learn_cmd.instruction == "Always use parameterized SQL queries."

    pr_cmd = parse_inline_reply_trigger("/openrabbit full review")
    assert pr_cmd is not None
    assert pr_cmd.kind == "pr_command"
    assert pr_cmd.pr_command is not None
    assert pr_cmd.pr_command.kind == "full_review"

    assert parse_inline_reply_trigger("@openrabbit") is None

    multiline_fix = parse_inline_reply_trigger(
        "@openrabbit fix\n- use parameterized SQL\n- preserve return type"
    )
    assert multiline_fix is not None
    assert multiline_fix.kind == "fix_it"
    assert "use parameterized SQL" in multiline_fix.instruction
    assert "preserve return type" in multiline_fix.instruction

    multiline_learn = parse_inline_reply_trigger(
        "/openrabbit learn\nAlways pass timeout=30 to httpx clients."
    )
    assert multiline_learn is not None
    assert multiline_learn.kind == "learn"
    assert multiline_learn.instruction == "Always pass timeout=30 to httpx clients."

    implicit_with_constraint = parse_inline_reply_trigger(
        "Please fix it for me using a parameterized query"
    )
    assert implicit_with_constraint is not None
    assert implicit_with_constraint.kind == "fix_it"
    assert implicit_with_constraint.explicit_mention is False
    assert (
        implicit_with_constraint.instruction == "Please fix it for me using a parameterized query"
    )


def test_safe_inline_repo_path_and_suggestion_extraction() -> None:
    assert safe_inline_repo_path("./src\\db/queries.py") == "src/db/queries.py"
    assert safe_inline_repo_path("../etc/passwd") is None
    assert safe_inline_repo_path("src/../../secrets.env") is None
    assert safe_inline_repo_path("") is None

    comment = format_inline_review_comment(_sample_finding(), verified_replacement=True)
    assert (
        extract_committable_suggestion(comment.body)
        == "    cursor.execute('SELECT * FROM users WHERE id = ?', (user_id,))"
    )


@pytest.mark.asyncio
async def test_client_get_and_reply_pull_review_comment_and_nested_root_walk() -> None:
    openrabbit_root = format_inline_review_comment(
        _sample_finding(),
        start_line=40,
        end_line=42,
        verified_replacement=True,
    )
    posted_replies: list[tuple[str, dict[str, object]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/o/r/pulls/comments/501":
            return httpx.Response(
                200,
                json=_review_comment_json(
                    501,
                    login="bob",
                    body="Intermediate reply",
                    in_reply_to_id=499,
                ),
            )
        if request.method == "GET" and request.url.path == "/repos/o/r/pulls/comments/499":
            return httpx.Response(
                200,
                json=_review_comment_json(
                    499,
                    login="custom-bot-user",
                    body=openrabbit_root.body,
                    line=42,
                    start_line=40,
                ),
            )
        if (
            request.method == "POST"
            and request.url.path == "/repos/o/r/pulls/12/comments/499/replies"
        ):
            payload = json.loads(request.content.decode("utf-8"))
            posted_replies.append((request.url.path, payload))
            return httpx.Response(
                201,
                json=_review_comment_json(
                    505,
                    login="openrabbit[bot]",
                    body=str(payload["body"]),
                    in_reply_to_id=499,
                ),
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(_handler)
    async with GitHubClient("tok", transport=transport) as client:
        with pytest.raises(ValueError, match="positive integer"):
            await client.get_pull_review_comment("o", "r", 0)
        with pytest.raises(ValueError, match="must not be empty"):
            await client.create_pull_review_comment_reply("o", "r", 12, 499, body="  ")

        handle = RepositoryHandle.from_full_name("o/r", client)
        captured_requests: list[InlineFixRequest] = []

        async def _fix_handler(
            req: InlineFixRequest,
            _repo_handle: RepositoryHandle,
        ) -> InlineFixOutcome:
            captured_requests.append(req)
            return InlineFixOutcome(
                status="fix_pr_opened",
                reply_body="Opened Fix PR #13 targeting your branch.",
                fix_pr_url="https://github.com/o/r/pull/13",
            )

        processor = InlineReplyProcessor(
            handle,
            fix_handler=_fix_handler,
            bot_logins=("openrabbit[bot]", "custom-bot-user"),
        )
        event = ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=502,
            author_login="alice",
            body="Please fix it for me",
            path="src/db/queries.py",
            line=42,
            in_reply_to_id=501,
            commit_id="a" * 40,
            installation_id=99,
        )
        result = await processor.process(event)
        assert result.status == "handled"
        assert result.kind == "fix_it"
        assert result.reply_comment_id == 505
        assert len(captured_requests) == 1
        fix_req = captured_requests[0]
        assert fix_req.thread_root_comment_id == 499
        assert fix_req.path == "src/db/queries.py"
        assert fix_req.start_line == 40
        assert fix_req.line == 42
        assert fix_req.finding_meta is not None
        assert fix_req.finding_meta.title == "SQL string interpolation"
        assert (
            fix_req.extracted_suggestion
            == "    cursor.execute('SELECT * FROM users WHERE id = ?', (user_id,))"
        )
        assert len(posted_replies) == 1
        assert posted_replies[0][1]["body"] == "Opened Fix PR #13 targeting your branch."

        # Duplicate replay of the same comment ID is suppressed.
        duplicate = await processor.process(event)
        assert duplicate.status == "ignored_duplicate"


@pytest.mark.asyncio
async def test_anti_hijack_guards_ignore_human_threads_and_unmentioned_reviews() -> None:
    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"
    handle.get_pull_review_comment.return_value = PullRequestReviewComment.model_validate(
        _review_comment_json(
            300,
            login="senior-reviewer",
            body="This query concatenates user input.",
        )
    )

    processor = InlineReplyProcessor(handle)

    # Human thread + unmentioned "fix it for me" -> ignored!
    human_thread_reply = ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action="created",
        repository="o/r",
        pr_number=12,
        comment_id=301,
        author_login="author",
        body="Can you fix it for me?",
        path="src/db/queries.py",
        line=42,
        in_reply_to_id=300,
    )
    res1 = await processor.process(human_thread_reply)
    assert res1.status == "ignored_non_openrabbit_thread"
    handle.create_pull_review_comment_reply.assert_not_called()

    # Human PullRequestReview body saying "Please fix it for me" -> ignored!
    human_review_body = ReviewCommentWebhookEvent(
        event_name="pull_request_review",
        action="submitted",
        repository="o/r",
        pr_number=12,
        comment_id=700,
        author_login="senior-reviewer",
        body="Please fix it for me before merging.",
    )
    res2 = await processor.process(human_review_body)
    assert res2.status == "ignored_non_openrabbit_thread"
    handle.create_issue_comment.assert_not_called()

    # Human root comment containing copied OpenRabbit metadata tag -> STILL ignored!
    spoofed_body = format_inline_review_comment(_sample_finding(), verified_replacement=True).body
    handle.get_pull_review_comment.return_value = PullRequestReviewComment.model_validate(
        _review_comment_json(
            350,
            login="malicious-human",
            body=spoofed_body,
        )
    )
    spoofed_reply = ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action="created",
        repository="o/r",
        pr_number=12,
        comment_id=351,
        author_login="alice",
        body="fix it for me",
        path="src/db/queries.py",
        line=42,
        in_reply_to_id=350,
    )
    res3 = await processor.process(spoofed_reply)
    assert res3.status == "ignored_non_openrabbit_thread"
    handle.create_pull_review_comment_reply.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_same_comment_and_cross_pr_pause_do_not_race() -> None:
    import asyncio

    openrabbit_root = format_inline_review_comment(_sample_finding(), verified_replacement=True)
    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"

    async def _slow_fetch(cid: int) -> PullRequestReviewComment:
        await asyncio.sleep(0.02)
        return PullRequestReviewComment.model_validate(
            _review_comment_json(cid, body=openrabbit_root.body)
        )

    handle.get_pull_review_comment.side_effect = _slow_fetch
    handle.create_pull_review_comment_reply.return_value = PullRequestReviewComment.model_validate(
        _review_comment_json(999, body="ok", in_reply_to_id=499)
    )

    fix_calls = 0

    async def _slow_fix(req: InlineFixRequest, _h: RepositoryHandle) -> str:
        nonlocal fix_calls
        fix_calls += 1
        await asyncio.sleep(0.02)
        return f"Fixed {req.trigger_comment_id}"

    processor = InlineReplyProcessor(handle, fix_handler=_slow_fix)

    # 1. Two concurrent deliveries for the SAME comment ID -> only 1 runs fix_handler.
    same_event = ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action="created",
        repository="o/r",
        pr_number=12,
        comment_id=701,
        author_login="alice",
        body="fix it for me",
        in_reply_to_id=499,
    )
    r_a, r_b = await asyncio.gather(processor.process(same_event), processor.process(same_event))
    assert sorted([r_a.status, r_b.status]) == ["handled", "ignored_duplicate"]
    assert fix_calls == 1

    # 2. Concurrent /openrabbit pause on two different PRs -> BOTH PRs remain paused!
    pause_pr_12 = ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action="created",
        repository="o/r",
        pr_number=12,
        comment_id=702,
        author_login="alice",
        body="/openrabbit pause",
        in_reply_to_id=499,
    )
    pause_pr_13 = ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action="created",
        repository="o/r",
        pr_number=13,
        comment_id=703,
        author_login="bob",
        body="/openrabbit pause",
        in_reply_to_id=499,
    )
    await asyncio.gather(processor.process(pause_pr_12), processor.process(pause_pr_13))
    final_state = processor._command_store.load()
    assert final_state.is_paused(12)
    assert final_state.is_paused(13)


@pytest.mark.asyncio
async def test_workspace_inline_handler_end_to_end_qna_learn_pause_and_dispatcher(
    tmp_path: Path,
) -> None:
    settings = Settings(
        repository=RepositorySettings(target="o/r"),
        memory=MemorySettings(
            enabled=True,
            learnings_enabled=True,
            path=str(tmp_path / "memory.db"),
        ),
    )
    openrabbit_root = format_inline_review_comment(_sample_finding(), verified_replacement=True)
    root_model = PullRequestReviewComment.model_validate(
        _review_comment_json(499, body=openrabbit_root.body)
    )

    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"
    handle.get_pull_review_comment.return_value = root_model
    handle.list_pull_review_comments.return_value = [root_model]
    reply_counter = 600

    async def _reply_stub(number: int, comment_id: int, *, body: str) -> PullRequestReviewComment:
        nonlocal reply_counter
        reply_counter += 1
        return PullRequestReviewComment.model_validate(
            _review_comment_json(reply_counter, body=body, in_reply_to_id=comment_id)
        )

    handle.create_pull_review_comment_reply.side_effect = _reply_stub

    captured_questions: list[str] = []

    async def _ask_runner(*_args: object, **kwargs: object) -> dict[str, object]:
        captured_questions.append(str(kwargs["question"]))
        return {
            "answer": {
                "answer": "Use parameterized `?` placeholders so sqlite3 escapes values.",
                "evidence": [
                    {"detail": "Direct f-string SQL query", "file": "src/db/queries.py", "line": 42}
                ],
            }
        }

    inline_handler = build_workspace_inline_reply_handler(
        settings,
        handle=handle,
        workspace=tmp_path,
        ask_runner=_ask_runner,
    )
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=handle,
        handler=AsyncMock(),
        on_review_comment_event=inline_handler,
    )

    # 1. Contextual thread question via webhook dispatcher
    q_plan = dispatcher.prepare(
        "pull_request_review_comment",
        {
            "repository": {"full_name": "o/r"},
            "action": "created",
            "pull_request": {
                "number": 12,
                "base": {"repo": {"full_name": "o/r"}},
            },
            "comment": {
                "id": 510,
                "user": {"login": "alice", "type": "User"},
                "body": "@openrabbit why is parameterized binding needed for int IDs?",
                "path": "src/db/queries.py",
                "line": 42,
                "in_reply_to_id": 499,
            },
        },
    )
    assert q_plan.request is not None
    await dispatcher.dispatch(q_plan.request)
    assert len(captured_questions) == 1
    assert "src/db/queries.py" in captured_questions[0]
    assert "SQL string interpolation" in captured_questions[0]

    # 2. Inline learning recorded to SQLite memory with file context
    learn_res = await inline_handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=511,
            author_login="alice",
            body="/openrabbit learn Always use sqlite3 `?` parameter tuples.",
            path="src/db/queries.py",
            line=42,
            in_reply_to_id=499,
        )
    )
    assert learn_res.status == "handled"
    assert learn_res.kind == "learn"
    exported = SQLitePullRequestMemory(tmp_path / "memory.db").export_repo("o/r")
    assert len(exported["learnings"]) == 1
    assert "[Context: src/db/queries.py]" in exported["learnings"][0]["instruction"]

    # 3. Inline pause blocks subsequent fix triggers until resumed, persisted across reloads
    pause_res = await inline_handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=512,
            author_login="alice",
            body="/openrabbit pause",
            in_reply_to_id=499,
        )
    )
    assert pause_res.status == "handled"

    paused_fix = await inline_handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=513,
            author_login="alice",
            body="fix it for me",
            in_reply_to_id=499,
        )
    )
    assert paused_fix.status == "ignored_paused"

    cmd_store = FileCommandStateStore(tmp_path / ".openrabbit" / "commands.json")
    persisted = cmd_store.load()
    assert persisted.is_paused(12)
    assert persisted.is_inline_trigger_completed(12, "pull_request_review_comment:510")


def test_command_state_inline_trigger_namespace_and_numeric_eviction() -> None:
    # Issue comment cursor at 2,500,000,000 must NEVER suppress lower inline review comment IDs.
    state = CommandState.empty().mark_comment_seen(42, 2_500_000_000)
    assert not state.is_inline_trigger_completed(42, "pull_request_review_comment:1800000000")

    for cid in range(995, 1005):
        state = state.mark_inline_trigger_completed(
            42,
            f"pull_request_review_comment:{cid}",
            max_per_pr=5,
        )
    # Numeric eviction keeps the 5 newest IDs (1000..1004), evicting 995..999.
    assert not state.is_inline_trigger_completed(42, "pull_request_review_comment:999")
    assert state.is_inline_trigger_completed(42, "pull_request_review_comment:1000")
    assert state.is_inline_trigger_completed(42, "pull_request_review_comment:1004")


def test_build_contextual_thread_question_formats_span_and_history() -> None:
    openrabbit_root = format_inline_review_comment(
        _sample_finding(),
        start_line=40,
        end_line=42,
        verified_replacement=True,
    )
    root_model = PullRequestReviewComment.model_validate(
        _review_comment_json(499, body=openrabbit_root.body, line=42, start_line=40)
    )
    from github_.inline_comments import extract_openrabbit_comment_meta
    from github_.inline_replies import InlineThreadContext

    ctx = InlineThreadContext(
        pr_number=12,
        reply_to_comment_id=499,
        root_comment=root_model,
        finding_meta=extract_openrabbit_comment_meta(openrabbit_root.body),
        is_openrabbit_thread=True,
        path="src/db/queries.py",
        line=42,
        start_line=40,
        extracted_suggestion=None,
        thread_messages=(("alice", "We validate user_id as int earlier."),),
    )
    prompt = build_contextual_thread_question(ctx, "Does int validation suffice?")
    assert "(lines 40-42)" in prompt
    assert "@alice: We validate user_id as int earlier." in prompt
    assert "Question: Does int validation suffice?" in prompt


@pytest.mark.asyncio
async def test_default_fix_ack_404_parent_resume_ignore_and_review_body_command(
    tmp_path: Path,
) -> None:
    from github_ import GitHubAPIError, IssueComment

    settings = Settings(repository=RepositorySettings(target="o/r"))
    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"
    handle.get_pull_review_comment.side_effect = GitHubAPIError(404, "not found")
    handle.create_pull_review_comment_reply.return_value = PullRequestReviewComment.model_validate(
        _review_comment_json(801, body="ack", in_reply_to_id=499)
    )
    handle.create_issue_comment.return_value = IssueComment.model_validate(
        {
            "id": 901,
            "user": {"login": "openrabbit[bot]", "id": 10},
            "body": "config",
            "html_url": "https://github.com/o/r/pull/12#issuecomment-901",
            "created_at": "2026-12-08T08:00:00Z",
            "updated_at": "2026-12-08T08:00:00Z",
        }
    )

    handler = build_workspace_inline_reply_handler(
        settings,
        handle=handle,
        workspace=tmp_path,
    )

    # Explicit @openrabbit fix with 404 parent falls back to default acknowledgement.
    fix_res = await handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=810,
            author_login="alice",
            body="@openrabbit fix keep backward compatibility",
            path="src/db/queries.py",
            line=42,
            in_reply_to_id=499,
        )
    )
    assert fix_res.status == "handled"
    assert fix_res.kind == "fix_it"
    posted_body = handle.create_pull_review_comment_reply.await_args.kwargs["body"]
    assert "Fix request noted for `src/db/queries.py:42`" in posted_body
    assert "keep backward compatibility" in posted_body

    # Ignore + resume via inline commands, plus pull_request_review configuration reply.
    ignore_res = await handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=811,
            author_login="alice",
            body="/openrabbit ignore",
            in_reply_to_id=499,
        )
    )
    assert ignore_res.status == "handled"

    resume_res = await handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review_comment",
            action="created",
            repository="o/r",
            pr_number=12,
            comment_id=812,
            author_login="alice",
            body="/openrabbit resume",
            in_reply_to_id=499,
        )
    )
    assert resume_res.status == "handled"

    review_cfg_res = await handler.process(
        ReviewCommentWebhookEvent(
            event_name="pull_request_review",
            action="submitted",
            repository="o/r",
            pr_number=12,
            comment_id=813,
            author_login="alice",
            body="@openrabbit configuration",
        )
    )
    assert review_cfg_res.status == "handled"
    assert review_cfg_res.reply_comment_id == 901
    handle.create_issue_comment.assert_awaited_once()
