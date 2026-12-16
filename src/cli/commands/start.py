"""Implementation of ``openrabbit start``.

Wires settings, GitHub access, polling state, and the review pipeline into one
foreground daemon. The daemon reviews new pull requests and new head commits,
while same-SHA metadata updates are logged and skipped.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from io import StringIO
from pathlib import Path
from typing import Any, Protocol

from agents.finishing_touches import (
    FinishingTouchesAgent,
    build_finishing_touches_agent,
)
from agents.fix_agent import build_sandboxed_fix_handler
from cli.commands.daemon import (
    clear_daemon_state,
    daemon_state_is_running,
    read_daemon_state,
    write_daemon_state,
)
from cli.commands.pr_summary import publish_pr_summary_body
from cli.logging import get_logger
from configs.settings import Settings
from github_ import (
    CommandStateStore,
    FileCommandStateStore,
    FileStateStore,
    GitHubClient,
    InlineFixHandler,
    InlineReplyProcessor,
    InlineThreadContext,
    InMemoryCommandStateStore,
    PollEvent,
    PollingService,
    PullRequestCommand,
    RepositoryHandle,
    build_contextual_thread_question,
    maybe_auto_assign_reviewers,
    parse_openrabbit_command,
)
from memory.store import SQLitePullRequestMemory
from review_controls.approvability_runner import (
    APPROVABILITY_STATE_FILENAME,
    ApprovabilityCoordinator,
    FileApprovabilityStateStore,
    ReviewThreadEventLike,
)
from review_controls.eligibility import evaluate_pr_review_eligibility
from review_controls.magic_labels import (
    apply_magic_label_to_settings,
    resolve_magic_and_always_review_labels,
)

_log = get_logger(__name__)

STATE_SUBDIR = ".openrabbit"
STATE_FILENAME = "state.json"
COMMAND_STATE_FILENAME = "commands.json"
MAX_PR_COMMAND_ATTEMPTS = 3
ReviewRunner = Callable[..., Awaitable[dict[str, object]]]
ImproveRunner = Callable[..., Awaitable[dict[str, object]]]
AskRunner = Callable[..., Awaitable[dict[str, object]]]
DescribeRunner = Callable[..., Awaitable[dict[str, object]]]
IssueCommentPublisher = Callable[..., Awaitable[None]]


class StartError(RuntimeError):
    """Raised when the start command cannot be wired up from settings."""


def format_start_banner(repo: str, interval: int, ver: str) -> str:
    """Return a one-line startup banner string for ``openrabbit start``."""
    return f"OpenRabbit {ver} | watching {repo} | polling every {interval}s"


def resolve_target_repo(settings: Settings, flag: str | None) -> str:
    """Pick the target repo. CLI flag wins over the setting; raise if neither set."""
    if flag:
        return flag
    if settings.repository.target:
        return settings.repository.target
    raise StartError(
        "no repository to watch. Pass --repo OWNER/REPO or set repository.target "
        "in .openrabbit/config.yml."
    )


async def _log_handler(event: PollEvent, handle: RepositoryHandle) -> None:
    _log.info(
        "polling.event",
        repo=handle.full_name,
        kind=event.kind,
        pr=event.number,
        title=event.pull_request.title,
    )


async def _run_manual_review(*args: Any, **kwargs: Any) -> dict[str, object]:
    """Import lazily to avoid a cycle with ``cli.commands.review``."""
    from cli.commands.review import run_review

    return await run_review(*args, **kwargs)


async def _run_manual_improve(*args: Any, **kwargs: Any) -> dict[str, object]:
    """Import lazily to avoid a cycle with ``cli.commands.improve``."""
    from cli.commands.improve import run_improve

    return await run_improve(*args, **kwargs)


async def _run_manual_ask(*args: Any, **kwargs: Any) -> dict[str, object]:
    """Import lazily to avoid a cycle with ``cli.commands.ask``."""
    from cli.commands.ask import run_ask

    return await run_ask(*args, **kwargs)


async def _run_manual_describe(*args: Any, **kwargs: Any) -> dict[str, object]:
    """Import lazily to avoid a cycle with ``cli.commands.describe``."""
    from cli.commands.describe import run_describe

    return await run_describe(*args, **kwargs)


def build_review_handler(
    settings: Settings,
    *,
    env: dict[str, str] | None = None,
    workspace: Path | None = None,
    review_runner: ReviewRunner | None = None,
    improve_runner: ImproveRunner | None = None,
    ask_runner: AskRunner | None = None,
    describe_runner: DescribeRunner | None = None,
    finishing_touches_agent: FinishingTouchesAgent | None = None,
    command_store: CommandStateStore | None = None,
    issue_comment_publisher: IssueCommentPublisher | None = None,
) -> Callable[[PollEvent, RepositoryHandle], Awaitable[None]]:
    """Build the polling handler that reviews PRs and handles PR commands."""
    review = review_runner or _run_manual_review
    improve = improve_runner or _run_manual_improve
    ask = ask_runner or _run_manual_ask
    describe = describe_runner or _run_manual_describe
    commands = command_store or InMemoryCommandStateStore()
    review_started_at: dict[int, float] = {}

    async def _handler(event: PollEvent, handle: RepositoryHandle) -> None:
        await _log_handler(event, handle)
        label_resolution = resolve_magic_and_always_review_labels(
            event.pull_request,
            settings.review,
            added_label=event.label_name if event.pr_action == "labeled" else None,
        )
        effective_settings = apply_magic_label_to_settings(settings, label_resolution)
        is_label_trigger = False

        if event.kind == "pull_request_updated":
            if event.pr_action == "labeled":
                if not label_resolution.triggered_by_added_label:
                    _log.info(
                        "start.review_skipped",
                        repo=handle.full_name,
                        pr=event.number,
                        reason="non_trigger_label",
                        label=event.label_name,
                    )
                    return
                eligibility = evaluate_pr_review_eligibility(
                    event.pull_request,
                    effective_settings.review,
                    trigger="always_review_label",
                )
                if not eligibility.correctness_eligible:
                    _log.info(
                        "start.review_skipped",
                        repo=handle.full_name,
                        pr=event.number,
                        reason=eligibility.correctness_reason,
                        label=event.label_name,
                    )
                    return
                is_label_trigger = True
            else:
                handled = await _handle_pr_commands(
                    effective_settings,
                    event=event,
                    handle=handle,
                    env=env,
                    workspace=workspace,
                    command_store=commands,
                    review_runner=review,
                    improve_runner=improve,
                    ask_runner=ask,
                    describe_runner=describe,
                    finishing_touches_agent=finishing_touches_agent,
                    issue_comment_publisher=issue_comment_publisher,
                )
                if not handled:
                    _log.info(
                        "start.review_skipped",
                        repo=handle.full_name,
                        pr=event.number,
                        reason="head_sha_unchanged",
                    )
                return

        state = commands.load()
        if state.is_ignored(event.number):
            _log.info(
                "start.review_skipped",
                repo=handle.full_name,
                pr=event.number,
                reason="openrabbit_ignored",
            )
            return

        if state.is_paused(event.number):
            _log.info(
                "start.review_skipped",
                repo=handle.full_name,
                pr=event.number,
                reason="openrabbit_paused",
            )
            return

        if not is_label_trigger:
            cooldown_remaining = _cooldown_remaining(
                event.number,
                review_started_at=review_started_at,
                now=time.monotonic(),
                cooldown_seconds=effective_settings.polling.review_cooldown_seconds,
            )
            if cooldown_remaining > 0:
                _log.info(
                    "start.review_skipped",
                    repo=handle.full_name,
                    pr=event.number,
                    reason="review_cooldown",
                    cooldown_remaining_seconds=round(cooldown_remaining, 3),
                )
                return

        if await _should_skip_for_changed_files(effective_settings, event=event, handle=handle):
            return

        if (
            effective_settings.review.auto_assign_reviewer
            and event.kind == "pull_request_opened"
            and event.pr_action in {None, "opened", "ready_for_review"}
        ):
            try:
                await maybe_auto_assign_reviewers(
                    effective_settings,
                    handle=handle,
                    pr_number=event.number,
                    pull_request=event.pull_request,
                    event_kind=event.kind,
                    pr_action=event.pr_action,
                )
            except Exception as exc:
                _log.warning(
                    "start.auto_assign_failed",
                    repo=handle.full_name,
                    pr=event.number,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )

        review_started_at[event.number] = time.monotonic()
        _log.info(
            "start.review_started",
            repo=handle.full_name,
            pr=event.number,
            event_kind=event.kind,
            head_sha=event.pull_request.head.sha,
            detection_mode=effective_settings.review.detection_mode,
            trigger_label=event.label_name if is_label_trigger else None,
        )
        try:
            summary = await review(
                effective_settings,
                number=event.number,
                repo=handle.full_name,
                env=env,
                dry_run=False,
                mode="incremental",
            )
        except Exception as exc:
            _log.error(
                "start.review_failed",
                repo=handle.full_name,
                pr=event.number,
                event_kind=event.kind,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise

        _log.info(
            "start.review_complete",
            repo=handle.full_name,
            pr=event.number,
            findings=summary.get("findings_count", 0),
            comments_posted=summary.get("comments_posted", False),
            publish_status=summary.get("publish_status"),
            published_findings=summary.get("published_findings_count", 0),
            context_loaded=summary.get("context_loaded"),
            memory_context=summary.get("memory_context"),
            skipped_paths=summary.get("skipped_paths_count", 0),
        )

    return _handler


def build_workspace_review_handler(
    settings: Settings,
    *,
    workspace: Path,
    env: dict[str, str] | None = None,
    review_runner: ReviewRunner | None = None,
    improve_runner: ImproveRunner | None = None,
    ask_runner: AskRunner | None = None,
    describe_runner: DescribeRunner | None = None,
    finishing_touches_agent: FinishingTouchesAgent | None = None,
    issue_comment_publisher: IssueCommentPublisher | None = None,
) -> Callable[[PollEvent, RepositoryHandle], Awaitable[None]]:
    """Build the shared review handler with workspace-persistent command state."""
    command_state_path = workspace / STATE_SUBDIR / COMMAND_STATE_FILENAME
    return build_review_handler(
        settings,
        env=env,
        workspace=workspace,
        review_runner=review_runner,
        improve_runner=improve_runner,
        ask_runner=ask_runner,
        describe_runner=describe_runner,
        finishing_touches_agent=finishing_touches_agent,
        command_store=FileCommandStateStore(command_state_path),
        issue_comment_publisher=issue_comment_publisher,
    )


def build_inline_reply_processor(
    settings: Settings,
    *,
    handle: RepositoryHandle,
    env: dict[str, str] | None = None,
    workspace: Path | None = None,
    command_store: CommandStateStore | None = None,
    fix_handler: InlineFixHandler | None = None,
    finishing_touches_agent: FinishingTouchesAgent | None = None,
    review_runner: ReviewRunner | None = None,
    improve_runner: ImproveRunner | None = None,
    ask_runner: AskRunner | None = None,
    describe_runner: DescribeRunner | None = None,
) -> InlineReplyProcessor:
    """Build an :class:`InlineReplyProcessor` wired to OpenRabbit's PR workflows."""
    review = review_runner or _run_manual_review
    improve = improve_runner or _run_manual_improve
    ask = ask_runner or _run_manual_ask
    describe = describe_runner or _run_manual_describe
    resolved_fix_handler = fix_handler or build_sandboxed_fix_handler(
        settings,
        env=env,
        workspace=workspace,
    )
    resolved_finishing = finishing_touches_agent or build_finishing_touches_agent(
        settings,
        env=env,
        workspace=workspace,
    )

    async def _answer_thread_question(
        context: InlineThreadContext,
        question: str,
        repo_handle: RepositoryHandle,
    ) -> str:
        contextual_question = build_contextual_thread_question(context, question)
        summary = await ask(
            settings,
            number=context.pr_number,
            question=contextual_question,
            repo=repo_handle.full_name,
            env=env,
        )
        return _format_ask_reply(summary)

    def _record_inline_learning(
        repo: str,
        pr_number: int,
        comment_id: int,
        author_login: str,
        instruction: str,
    ) -> bool:
        return _record_learning(
            settings,
            repo=repo,
            pr_number=pr_number,
            instruction=instruction,
            source_comment_id=comment_id,
            author=author_login,
        )

    async def _execute_pr_command(
        command: PullRequestCommand,
        pr_number: int,
        repo_handle: RepositoryHandle,
        author_login: str = "",
        comment_id: int = 0,
    ) -> str | None:
        if command.kind == "review":
            await review(
                settings,
                number=pr_number,
                repo=repo_handle.full_name,
                env=env,
                dry_run=False,
                mode="incremental",
            )
            return "Triggered an incremental OpenRabbit review on this pull request."
        if command.kind == "full_review":
            await review(
                settings,
                number=pr_number,
                repo=repo_handle.full_name,
                env=env,
                dry_run=False,
                mode="full",
            )
            return "Triggered a full OpenRabbit review on this pull request."
        if command.kind == "improve":
            await improve(
                settings,
                number=pr_number,
                repo=repo_handle.full_name,
                env=env,
                publish=True,
            )
            return "Published OpenRabbit improvement suggestions for this pull request."
        if command.kind == "summary":
            summary = await describe(
                settings,
                number=pr_number,
                repo=repo_handle.full_name,
                env=env,
            )
            await _publish_summary_reply(
                repo_handle,
                pr_number=pr_number,
                summary=summary,
                publisher=None,
            )
            return "Updated the OpenRabbit pull request summary."
        if command.kind == "configuration":
            return _format_configuration_reply(settings, repo=repo_handle.full_name)
        if command.kind in ("test", "docstrings", "fix_ci"):
            outcome = await resolved_finishing.execute_command(
                command.kind,
                handle=repo_handle,
                pr_number=pr_number,
                requested_by=author_login,
                trigger_id=comment_id or "inline",
                instruction=command.instruction,
            )
            return outcome.reply_body
        return None

    return InlineReplyProcessor(
        handle,
        command_store=command_store or InMemoryCommandStateStore(),
        fix_handler=resolved_fix_handler,
        thread_question_handler=_answer_thread_question,
        learning_recorder=_record_inline_learning,
        pr_command_executor=_execute_pr_command,
    )


def build_workspace_inline_reply_handler(
    settings: Settings,
    *,
    handle: RepositoryHandle,
    workspace: Path,
    env: dict[str, str] | None = None,
    fix_handler: InlineFixHandler | None = None,
    finishing_touches_agent: FinishingTouchesAgent | None = None,
    review_runner: ReviewRunner | None = None,
    improve_runner: ImproveRunner | None = None,
    ask_runner: AskRunner | None = None,
    describe_runner: DescribeRunner | None = None,
) -> InlineReplyProcessor:
    """Build an inline reply processor sharing workspace command state."""
    command_state_path = workspace / STATE_SUBDIR / COMMAND_STATE_FILENAME
    return build_inline_reply_processor(
        settings,
        handle=handle,
        env=env,
        workspace=workspace,
        command_store=FileCommandStateStore(command_state_path),
        fix_handler=fix_handler,
        finishing_touches_agent=finishing_touches_agent,
        review_runner=review_runner,
        improve_runner=improve_runner,
        ask_runner=ask_runner,
        describe_runner=describe_runner,
    )


def build_workspace_approvability_coordinator(
    settings: Settings,
    *,
    workspace: Path,
) -> ApprovabilityCoordinator:
    """Build an :class:`ApprovabilityCoordinator` backed by workspace state."""
    state_path = workspace / STATE_SUBDIR / APPROVABILITY_STATE_FILENAME
    return ApprovabilityCoordinator(
        workspace_root=workspace,
        settings=settings.approvability,
        state_store=FileApprovabilityStateStore(state_path),
    )


def build_workspace_approvability_thread_handler(
    settings: Settings,
    *,
    handle: RepositoryHandle,
    workspace: Path,
    coordinator: ApprovabilityCoordinator | None = None,
) -> Callable[[ReviewThreadEventLike], Awaitable[None]]:
    """Build a ``pull_request_review_thread`` webhook handler for Approvability auto-rerun."""
    runner = coordinator or build_workspace_approvability_coordinator(
        settings,
        workspace=workspace,
    )

    async def _on_thread_event(event: ReviewThreadEventLike) -> None:
        await runner.handle_review_thread_event(event, handle=handle)

    return _on_thread_event


class CheckRunActionEventLike(Protocol):
    """Structural protocol satisfied by ``api.dispatch.CheckRunWebhookEvent``."""

    @property
    def action(self) -> str: ...

    @property
    def target_id(self) -> int: ...

    @property
    def pr_numbers(self) -> tuple[int, ...]: ...

    @property
    def requested_action_identifier(self) -> str | None: ...

    @property
    def sender_login(self) -> str | None: ...


def build_workspace_check_run_handler(
    settings: Settings,
    *,
    handle: RepositoryHandle,
    workspace: Path,
    env: dict[str, str] | None = None,
    finishing_touches_agent: FinishingTouchesAgent | None = None,
    review_runner: ReviewRunner | None = None,
) -> Callable[[CheckRunActionEventLike], Awaitable[None]]:
    """Build a ``check_run`` / ``check_suite`` webhook handler for action buttons and re-runs."""
    finishing = finishing_touches_agent or build_finishing_touches_agent(
        settings,
        env=env,
        workspace=workspace,
    )
    review = review_runner or _run_manual_review
    command_store = FileCommandStateStore(workspace / STATE_SUBDIR / COMMAND_STATE_FILENAME)

    async def _on_check_run_event(event: CheckRunActionEventLike) -> None:
        if not event.pr_numbers:
            return
        pr_number = event.pr_numbers[0]
        state = command_store.load()
        if state.is_ignored(pr_number) or state.is_paused(pr_number):
            return

        if event.action == "requested_action" and event.requested_action_identifier:
            sender = (event.sender_login or "").strip()
            if not sender:
                _log.warning(
                    "start.check_run_action_missing_sender",
                    repo=handle.full_name,
                    pr=pr_number,
                    action_id=event.requested_action_identifier,
                )
                return
            outcome = await finishing.execute_check_run_action(
                event.requested_action_identifier,
                handle=handle,
                pr_number=pr_number,
                requested_by=sender,
                trigger_id=event.target_id,
            )
            if outcome is not None and outcome.reply_body.strip():
                await handle.create_issue_comment(pr_number, body=outcome.reply_body)
            return

        if event.action in {"rerequested", "requested"}:
            await review(
                settings,
                number=pr_number,
                repo=handle.full_name,
                env=env,
                dry_run=False,
                mode="incremental",
            )

    return _on_check_run_event


def _cooldown_remaining(
    pr_number: int,
    *,
    review_started_at: dict[int, float],
    now: float,
    cooldown_seconds: int,
) -> float:
    if cooldown_seconds <= 0:
        return 0.0
    previous = review_started_at.get(pr_number)
    if previous is None:
        return 0.0
    return max(0.0, cooldown_seconds - (now - previous))


async def _should_skip_for_changed_files(
    settings: Settings,
    *,
    event: PollEvent,
    handle: RepositoryHandle,
) -> bool:
    limit = settings.polling.max_changed_files
    if limit is None:
        return False
    try:
        changed_files = len(await handle.list_pull_files(event.number))
    except Exception as exc:
        _log.warning(
            "start.size_check_failed",
            repo=handle.full_name,
            pr=event.number,
            max_changed_files=limit,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return False
    if changed_files <= limit:
        return False
    _log.info(
        "start.review_skipped",
        repo=handle.full_name,
        pr=event.number,
        reason="changed_files_limit_exceeded",
        changed_files=changed_files,
        max_changed_files=limit,
    )
    return True


async def _handle_pr_commands(
    settings: Settings,
    *,
    event: PollEvent,
    handle: RepositoryHandle,
    env: dict[str, str] | None,
    workspace: Path | None = None,
    command_store: CommandStateStore,
    review_runner: ReviewRunner,
    improve_runner: ImproveRunner,
    ask_runner: AskRunner,
    describe_runner: DescribeRunner,
    finishing_touches_agent: FinishingTouchesAgent | None = None,
    issue_comment_publisher: IssueCommentPublisher | None,
) -> bool:
    state = command_store.load()
    comments = sorted(await handle.list_issue_comments(event.number), key=lambda item: item.id)
    handled = False

    for comment in comments:
        if state.is_comment_completed(event.number, comment.id):
            continue
        command = parse_openrabbit_command(comment.body)
        if command is None:
            state = state.mark_comment_completed(event.number, comment.id)
            command_store.save(state)
            continue
        handled = True
        if command.kind == "pause":
            state = state.pause(event.number).mark_comment_completed(event.number, comment.id)
            command_store.save(state)
            _log.info("start.command_pause", repo=handle.full_name, pr=event.number)
            continue
        if command.kind == "resume":
            state = state.resume(event.number).mark_comment_completed(event.number, comment.id)
            command_store.save(state)
            _log.info("start.command_resume", repo=handle.full_name, pr=event.number)
            continue
        if command.kind == "ignore":
            state = state.ignore(event.number).mark_comment_completed(event.number, comment.id)
            command_store.save(state)
            _log.info("start.command_ignore", repo=handle.full_name, pr=event.number)
            continue
        if state.is_ignored(event.number) or state.is_paused(event.number):
            reason = "openrabbit_ignored" if state.is_ignored(event.number) else "openrabbit_paused"
            _log.info(
                "start.command_ignored",
                repo=handle.full_name,
                pr=event.number,
                command=command.kind,
                reason=reason,
            )
            state = state.mark_comment_completed(event.number, comment.id)
            command_store.save(state)
            continue
        try:
            if command.kind == "review":
                await review_runner(
                    settings,
                    number=event.number,
                    repo=handle.full_name,
                    env=env,
                    dry_run=False,
                    mode="incremental",
                )
            elif command.kind == "full_review":
                await review_runner(
                    settings,
                    number=event.number,
                    repo=handle.full_name,
                    env=env,
                    dry_run=False,
                    mode="full",
                )
            elif command.kind == "improve":
                await improve_runner(
                    settings,
                    number=event.number,
                    repo=handle.full_name,
                    env=env,
                    publish=True,
                )
            elif command.kind == "ask":
                summary = await ask_runner(
                    settings,
                    number=event.number,
                    question=command.question,
                    repo=handle.full_name,
                    env=env,
                )
                await _publish_ask_reply(
                    handle,
                    pr_number=event.number,
                    summary=summary,
                    publisher=issue_comment_publisher,
                )
            elif command.kind == "summary":
                summary = await describe_runner(
                    settings,
                    number=event.number,
                    repo=handle.full_name,
                    env=env,
                )
                await _publish_summary_reply(
                    handle,
                    pr_number=event.number,
                    summary=summary,
                    publisher=issue_comment_publisher,
                )
            elif command.kind == "configuration":
                await _publish_configuration_reply(
                    settings,
                    handle,
                    pr_number=event.number,
                    publisher=issue_comment_publisher,
                )
            elif command.kind == "learn":
                _record_learning(
                    settings,
                    repo=handle.full_name,
                    pr_number=event.number,
                    instruction=command.instruction,
                    comment=comment,
                )
            elif command.kind in ("test", "docstrings", "fix_ci"):
                finishing = finishing_touches_agent or build_finishing_touches_agent(
                    settings,
                    env=env,
                    workspace=workspace,
                )
                outcome = await finishing.execute_command(
                    command.kind,
                    handle=handle,
                    pr_number=event.number,
                    requested_by=comment.user.login,
                    trigger_id=comment.id,
                    instruction=command.instruction,
                )
                await _publish_plain_reply(
                    handle,
                    pr_number=event.number,
                    body=outcome.reply_body,
                    publisher=issue_comment_publisher,
                )
        except Exception as exc:
            state = state.record_comment_failure(event.number, comment.id)
            attempts = state.failure_attempts(event.number, comment.id)
            if attempts >= MAX_PR_COMMAND_ATTEMPTS:
                state = state.mark_comment_completed(event.number, comment.id)
                _log.error(
                    "start.command_abandoned",
                    repo=handle.full_name,
                    pr=event.number,
                    comment_id=comment.id,
                    command=command.kind,
                    attempts=attempts,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            else:
                _log.warning(
                    "start.command_retry_scheduled",
                    repo=handle.full_name,
                    pr=event.number,
                    comment_id=comment.id,
                    command=command.kind,
                    attempts=attempts,
                    max_attempts=MAX_PR_COMMAND_ATTEMPTS,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            command_store.save(state)
            continue

        state = state.mark_comment_completed(event.number, comment.id)
        command_store.save(state)

    state = state.advance_comment_cursor(event.number, [comment.id for comment in comments])
    command_store.save(state)
    return handled


def _record_learning(
    settings: Settings,
    *,
    repo: str,
    pr_number: int,
    instruction: str,
    comment: Any = None,
    source_comment_id: int | None = None,
    author: str | None = None,
) -> bool:
    if not settings.memory.enabled or not settings.memory.learnings_enabled:
        _log.info(
            "start.command_learn_ignored",
            repo=repo,
            pr=pr_number,
            reason="memory_learnings_disabled",
        )
        return False
    resolved_comment_id = (
        source_comment_id if source_comment_id is not None else int(getattr(comment, "id", 0) or 0)
    )
    resolved_author = (
        author
        if author is not None
        else str(getattr(getattr(comment, "user", None), "login", "") or "")
    )
    store = SQLitePullRequestMemory(settings.resolved_memory_path())
    store.add_learning(
        repo=repo,
        instruction=instruction,
        source_pr_number=pr_number,
        source_comment_id=resolved_comment_id,
        source_url=str(getattr(comment, "html_url", "") or ""),
        author=resolved_author,
        created_at=getattr(comment, "created_at", None),
    )
    _log.info("start.command_learn", repo=repo, pr=pr_number)
    return True


async def _publish_plain_reply(
    handle: RepositoryHandle,
    *,
    pr_number: int,
    body: str,
    publisher: IssueCommentPublisher | None,
) -> None:
    if not body.strip():
        return
    if publisher is not None:
        await publisher(pr_number=pr_number, body=body)
        return
    await handle.create_issue_comment(pr_number, body=body)


async def _publish_ask_reply(
    handle: RepositoryHandle,
    *,
    pr_number: int,
    summary: dict[str, object],
    publisher: IssueCommentPublisher | None,
) -> None:
    body = _format_ask_reply(summary)
    if publisher is not None:
        await publisher(pr_number=pr_number, body=body)
        return
    await handle.create_issue_comment(pr_number, body=body)


async def _publish_summary_reply(
    handle: RepositoryHandle,
    *,
    pr_number: int,
    summary: dict[str, object],
    publisher: IssueCommentPublisher | None,
) -> None:
    await publish_pr_summary_body(
        handle,
        pr_number=pr_number,
        summary=summary,
        publisher=publisher,
    )


async def _publish_configuration_reply(
    settings: Settings,
    handle: RepositoryHandle,
    *,
    pr_number: int,
    publisher: IssueCommentPublisher | None,
) -> None:
    body = _format_configuration_reply(settings, repo=handle.full_name)
    if publisher is not None:
        await publisher(pr_number=pr_number, body=body)
        return
    await handle.create_issue_comment(pr_number, body=body)


def _format_ask_reply(summary: dict[str, object]) -> str:
    answer = summary.get("answer")
    if not isinstance(answer, dict):
        return "## OpenRabbit Answer\n\nI could not produce an answer for this question."
    out = StringIO()
    out.write("## OpenRabbit Answer\n\n")
    text = answer.get("answer")
    out.write(str(text or "I cannot determine that from the provided evidence."))
    evidence = answer.get("evidence")
    if isinstance(evidence, list) and evidence:
        out.write("\n\nEvidence:\n")
        for item in evidence:
            if not isinstance(item, dict):
                continue
            detail = item.get("detail", "")
            file_ = item.get("file", "")
            line = item.get("line")
            location = f" (`{file_}:{line}`)" if file_ and isinstance(line, int) else ""
            out.write(f"- {detail}{location}\n")
    return out.getvalue()


def _format_configuration_reply(settings: Settings, *, repo: str) -> str:
    enabled_reviews = [
        name
        for name in ("security", "performance", "architecture", "bug", "test_coverage", "style")
        if bool(getattr(settings.review, name))
    ]
    base_url = settings.model.base_url or "default"
    memory_state = "enabled" if settings.memory.enabled else "disabled"
    learnings_state = "enabled" if settings.memory.learnings_enabled else "disabled"
    max_changed_files = (
        str(settings.polling.max_changed_files)
        if settings.polling.max_changed_files is not None
        else "unbounded"
    )
    return "\n".join(
        [
            "## OpenRabbit Configuration",
            "",
            f"- Repository: `{repo}`",
            f"- Model provider: `{settings.model.provider}`",
            f"- Model name: `{settings.model.model_name}`",
            f"- Base URL: `{base_url}`",
            f"- Model key env: `{settings.model.api_key_env}`",
            f"- GitHub token env: `{settings.github.token_env}`",
            f"- Review profile: `{settings.review.profile}`",
            f"- Enabled checks: `{', '.join(enabled_reviews) or 'none'}`",
            f"- Memory: `{memory_state}`",
            f"- Learnings: `{learnings_state}`",
            f"- Poll interval: `{settings.polling.interval_seconds}s`",
            f"- Review cooldown: `{settings.polling.review_cooldown_seconds}s`",
            f"- Max concurrent reviews: `{settings.polling.max_concurrent_reviews}`",
            f"- Max changed files: `{max_changed_files}`",
            "",
            "Secrets are not displayed.",
        ]
    )


async def run_start(
    settings: Settings,
    *,
    workspace: Path,
    repo: str | None = None,
    env: dict[str, str] | None = None,
    review_runner: ReviewRunner | None = None,
    once: bool = False,
) -> None:
    """Run the polling service in the foreground until cancelled."""
    target = resolve_target_repo(settings, repo)
    if not once:
        existing = read_daemon_state(workspace)
        if existing is not None:
            if daemon_state_is_running(existing):
                raise StartError(
                    "OpenRabbit daemon already has local state for "
                    f"PID {existing.pid}. Run `openrabbit stop` first."
                )
            clear_daemon_state(workspace)
    client = GitHubClient.from_settings(settings, env=env)
    handle = RepositoryHandle.from_full_name(target, client)
    state_path = workspace / STATE_SUBDIR / STATE_FILENAME
    store = FileStateStore(state_path)
    command_state_path = workspace / STATE_SUBDIR / COMMAND_STATE_FILENAME
    handler = build_workspace_review_handler(
        settings,
        workspace=workspace,
        env=env,
        review_runner=review_runner,
    )

    service = PollingService(
        handle,
        interval_seconds=settings.polling.interval_seconds,
        max_concurrent_handlers=settings.polling.max_concurrent_reviews,
        store=store,
        handler=handler,
    )

    _log.info(
        "start.ready",
        repo=handle.full_name,
        interval_seconds=settings.polling.interval_seconds,
        max_concurrent_reviews=settings.polling.max_concurrent_reviews,
        review_cooldown_seconds=settings.polling.review_cooldown_seconds,
        max_changed_files=settings.polling.max_changed_files,
        state=str(state_path),
        command_state=str(command_state_path),
    )

    try:
        if once:
            await service.run_once()
        else:
            write_daemon_state(workspace, pid=os.getpid(), repo=handle.full_name)
            await service.run_forever()
    finally:
        if not once:
            clear_daemon_state(workspace)
        await client.aclose()


def run_start_blocking(
    settings: Settings,
    *,
    workspace: Path,
    repo: str | None = None,
    env: dict[str, str] | None = None,
    review_runner: ReviewRunner | None = None,
    once: bool = False,
) -> None:
    """Synchronous wrapper used by the Typer command."""
    try:
        asyncio.run(
            run_start(
                settings,
                workspace=workspace,
                repo=repo,
                env=env,
                review_runner=review_runner,
                once=once,
            )
        )
    except KeyboardInterrupt:
        _log.info("start.shutdown")
