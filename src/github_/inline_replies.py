"""Inline PR review thread reply trigger parsing and dispatch (OP-183).

Handles developer replies inside GitHub inline review threads (and top-level
review bodies when explicitly mentioning ``@openrabbit`` / ``/openrabbit``):

1. **Sanitized Trigger Detection**: Strips ``<details>`` blocks, HTML comments,
   fenced code blocks, and ``>`` Markdown blockquotes before scanning so
   GitHub "Quote reply" copies of OpenRabbit's ``Reply "fix it for me"`` footer
   never self-trigger, while rejecting negated or first-person statements such
   as ``"don't fix it"`` or ``"I'll fix this"``.
2. **Parent Thread Context Resolution**: Walks ``in_reply_to_id`` to the thread
   root comment, extracts embedded :class:`OpenRabbitCommentMeta` and any
   committable ``suggestion`` snippet, and enforces an anti-hijack guard so
   human-to-human review threads are ignored unless ``@openrabbit`` or
   ``/openrabbit`` is explicitly mentioned.
3. **Structured Thread Dispatch**: Dispatches ``fix_it`` (:class:`InlineFixRequest`
   for ``OP-194`` sandboxed Fix PRs), contextualized ``thread_question`` Q&A,
   repository ``learn`` instructions, and PR-level commands with persistent
   idempotency in :class:`CommandStateStore`.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from cli.logging import get_logger
from github_.client import GitHubAPIError
from github_.inline_comments import (
    OpenRabbitCommentMeta,
    extract_openrabbit_comment_meta,
    normalize_repo_path,
)
from github_.models import PullRequestReviewComment
from github_.pr_commands import (
    CommandStateStore,
    InMemoryCommandStateStore,
    PullRequestCommand,
    parse_openrabbit_command,
)
from github_.repository import RepositoryHandle

_log = get_logger(__name__)

InlineReplyKind = Literal["fix_it", "thread_question", "learn", "pr_command"]
InlineReplyStatus = Literal[
    "handled",
    "ignored_no_trigger",
    "ignored_non_openrabbit_thread",
    "ignored_duplicate",
    "ignored_paused",
]
InlineFixStatus = Literal[
    "queued",
    "applied",
    "fix_pr_opened",
    "suggestion_ready",
    "unavailable",
    "failed",
]

DEFAULT_OPENRABBIT_BOT_LOGINS: frozenset[str] = frozenset(
    {
        "openrabbit",
        "openrabbit[bot]",
        "openrabbit-ai",
        "openrabbit-ai[bot]",
        "openrabbit-code-reviewer",
        "openrabbit-code-reviewer[bot]",
    }
)

_DETAILS_BLOCK_RE = re.compile(r"<details\b[^>]*>.*?</details>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_SUGGESTION_BLOCK_RE = re.compile(
    r"^[ \t]*```suggestion[ \t]*\r?\n(.*?)\r?\n[ \t]*```[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
_EXPLICIT_BOT_LINE_RE = re.compile(
    r"^\s*(?:/|@)openrabbit(?:-[a-z0-9-]+)?(?:\[bot\])?(?:\s+(.+?))?\s*$",
    re.IGNORECASE,
)
_FIX_SUBCOMMAND_RE = re.compile(
    r"^fix(?:\s+(?:(?:it|this)(?:\s+for\s+me)?\b)?\s*(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_EXPLAIN_SUBCOMMAND_RE = re.compile(
    r"^explain(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_NEGATED_OR_SELF_FIX_RE = re.compile(
    r"\b(?:"
    r"don['\u2018\u2019]?t|do\s+not|doesn['\u2018\u2019]?t|did\s+not|didn['\u2018\u2019]?t|"
    r"won['\u2018\u2019]?t|will\s+not|wouldn['\u2018\u2019]?t|would\s+not|"
    r"can['\u2018\u2019]?t|cannot|couldn['\u2018\u2019]?t|could\s+not|"
    r"shouldn['\u2018\u2019]?t|should\s+not|must\s+not|never|not|no|"
    r"i['\u2018\u2019]?ll|i\s+will|we['\u2018\u2019]?ll|we\s+will|i\s+can|we\s+can|"
    r"i\s+am\s+going\s+to|i['\u2018\u2019]?m\s+going\s+to|"
    r"already|i['\u2018\u2019]?ve|i\s+have|we['\u2018\u2019]?ve|we\s+have"
    r")\b[^.!?\n]{0,40}\bfix\s+(?:it|this)\b",
    re.IGNORECASE,
)
_FIX_FOR_ME_PHRASE_RE = re.compile(
    r"\bfix\s+(?:it|this)\s+for\s+me\b",
    re.IGNORECASE,
)
_STANDALONE_FIX_LINE_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+(?:please\s+)?|could\s+you\s+(?:please\s+)?)?"
    r"fix\s+(?:it|this)(?:\s+for\s+me)?[.!?]*\s*$",
    re.IGNORECASE,
)
_MAX_PARENT_HOPS = 5
_MAX_THREAD_HISTORY_MESSAGES = 8


class InlineReplyEventLike(Protocol):
    """Structural interface satisfied by ``ReviewCommentWebhookEvent``."""

    @property
    def event_name(self) -> Literal["pull_request_review_comment", "pull_request_review"]: ...

    @property
    def action(self) -> str: ...

    @property
    def repository(self) -> str: ...

    @property
    def pr_number(self) -> int: ...

    @property
    def comment_id(self) -> int: ...

    @property
    def author_login(self) -> str: ...

    @property
    def body(self) -> str: ...

    @property
    def path(self) -> str | None: ...

    @property
    def line(self) -> int | None: ...

    @property
    def in_reply_to_id(self) -> int | None: ...

    @property
    def commit_id(self) -> str | None: ...

    @property
    def installation_id(self) -> int | None: ...


@dataclass(frozen=True)
class InlineReplyTrigger:
    """Parsed intent from an inline PR review comment or reply."""

    kind: InlineReplyKind
    explicit_mention: bool
    instruction: str = ""
    question: str = ""
    pr_command: PullRequestCommand | None = None


@dataclass(frozen=True)
class InlineThreadContext:
    """Resolved parent review thread metadata for an inline reply event."""

    pr_number: int
    reply_to_comment_id: int
    root_comment: PullRequestReviewComment | None
    finding_meta: OpenRabbitCommentMeta | None
    is_openrabbit_thread: bool
    path: str | None
    line: int | None
    start_line: int | None
    extracted_suggestion: str | None
    thread_messages: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class InlineFixRequest:
    """Structured fix-it-for-me payload passed to the sandboxed Fix Agent."""

    repository: str
    pr_number: int
    trigger_comment_id: int
    thread_root_comment_id: int
    requested_by: str
    path: str | None
    line: int | None
    start_line: int | None
    commit_id: str | None
    finding_meta: OpenRabbitCommentMeta | None
    parent_comment_body: str | None
    extracted_suggestion: str | None
    user_instruction: str = ""
    installation_id: int | None = None


@dataclass(frozen=True)
class InlineFixOutcome:
    """Result returned by an :data:`InlineFixHandler`."""

    status: InlineFixStatus
    reply_body: str
    fix_pr_url: str | None = None
    branch_name: str | None = None


@dataclass(frozen=True)
class InlineReplyResult:
    """Outcome of processing one inline review comment webhook event."""

    status: InlineReplyStatus
    kind: InlineReplyKind | None = None
    reply_comment_id: int | None = None
    fix_request: InlineFixRequest | None = None


InlineFixHandler = Callable[
    [InlineFixRequest, RepositoryHandle],
    Awaitable[InlineFixOutcome | str | None],
]
InlineQuestionHandler = Callable[
    [InlineThreadContext, str, RepositoryHandle],
    Awaitable[str],
]
InlineLearningRecorder = Callable[
    [str, int, int, str, str],
    bool,
]
InlinePRCommandExecutor = (
    Callable[[PullRequestCommand, int, RepositoryHandle], Awaitable[str | None]]
    | Callable[[PullRequestCommand, int, RepositoryHandle, str, int], Awaitable[str | None]]
)


def safe_inline_repo_path(file_path: str | None) -> str | None:
    """Normalize a repository-relative path and reject ``..`` traversal segments."""
    if not file_path:
        return None
    normalized = normalize_repo_path(file_path)
    if not normalized:
        return None
    parts = [segment for segment in normalized.split("/") if segment]
    if not parts or any(segment == ".." for segment in parts):
        return None
    return "/".join(parts)


def extract_committable_suggestion(body: str | None) -> str | None:
    """Extract the first GitHub ``suggestion`` block from a review comment body."""
    if not body:
        return None
    match = _SUGGESTION_BLOCK_RE.search(body)
    if match is None:
        return None
    return match.group(1)


def strip_non_trigger_content(body: str) -> str:
    """Remove HTML comments, ``<details>`` blocks, code fences, and blockquotes."""
    if not body:
        return ""
    without_comments = _HTML_COMMENT_RE.sub("", body)
    without_details = _DETAILS_BLOCK_RE.sub("", without_comments)

    kept_lines: list[str] = []
    active_fence_char: str | None = None
    active_fence_len = 0

    for raw_line in without_details.splitlines():
        fence_match = _FENCE_OPEN_RE.match(raw_line)
        if active_fence_char is not None:
            if fence_match is not None:
                marker = fence_match.group(1)
                if (
                    marker[0] == active_fence_char
                    and len(marker) >= active_fence_len
                    and not raw_line[fence_match.end() :].strip()
                ):
                    active_fence_char = None
                    active_fence_len = 0
            continue

        if fence_match is not None:
            marker = fence_match.group(1)
            active_fence_char = marker[0]
            active_fence_len = len(marker)
            continue

        if raw_line.lstrip().startswith(">"):
            continue

        kept_lines.append(raw_line)

    return "\n".join(kept_lines).strip()


def has_inline_fix_trigger(body: str) -> bool:
    """Return ``True`` when ``body`` requests an automated inline fix."""
    cleaned = strip_non_trigger_content(body)
    if not cleaned:
        return False

    lines = cleaned.splitlines()
    for line_index, line in enumerate(lines):
        bot_match = _EXPLICIT_BOT_LINE_RE.match(line)
        if bot_match is not None:
            first_part = " ".join((bot_match.group(1) or "").split())
            trailing = [ln.strip() for ln in lines[line_index + 1 :] if ln.strip()]
            remainder = "\n".join(part for part in [first_part, *trailing] if part).strip()
            if _FIX_SUBCOMMAND_RE.match(remainder) is not None:
                return True
            continue

        if _NEGATED_OR_SELF_FIX_RE.search(line) is not None:
            continue
        if _FIX_FOR_ME_PHRASE_RE.search(line) is not None:
            return True
        if _STANDALONE_FIX_LINE_RE.match(line) is not None:
            return True

    return False


def parse_inline_reply_trigger(body: str) -> InlineReplyTrigger | None:
    """Parse ``body`` into an :class:`InlineReplyTrigger`, if actionable."""
    cleaned = strip_non_trigger_content(body)
    if not cleaned:
        return None

    lines = cleaned.splitlines()
    for line_index, line in enumerate(lines):
        bot_match = _EXPLICIT_BOT_LINE_RE.match(line)
        if bot_match is None:
            continue
        first_part = " ".join((bot_match.group(1) or "").split())
        trailing = [ln.strip() for ln in lines[line_index + 1 :] if ln.strip()]
        remainder = "\n".join(part for part in [first_part, *trailing] if part).strip()
        if not remainder:
            return None

        collapsed_remainder = " ".join(remainder.split())
        standard_cmd = parse_openrabbit_command(f"/openrabbit {collapsed_remainder}")
        if standard_cmd is None and first_part:
            first_line_cmd = parse_openrabbit_command(f"/openrabbit {first_part}")
            if first_line_cmd is not None and first_line_cmd.kind not in {"ask", "learn"}:
                standard_cmd = first_line_cmd

        if standard_cmd is not None:
            if standard_cmd.kind == "ask":
                return InlineReplyTrigger(
                    kind="thread_question",
                    explicit_mention=True,
                    question=standard_cmd.question,
                )
            if standard_cmd.kind == "learn":
                return InlineReplyTrigger(
                    kind="learn",
                    explicit_mention=True,
                    instruction=standard_cmd.instruction,
                )
            return InlineReplyTrigger(
                kind="pr_command",
                explicit_mention=True,
                pr_command=standard_cmd,
            )

        fix_match = _FIX_SUBCOMMAND_RE.match(remainder)
        if fix_match is not None:
            extra = (fix_match.group(1) or "").strip()
            return InlineReplyTrigger(
                kind="fix_it",
                explicit_mention=True,
                instruction=extra,
            )

        explain_match = _EXPLAIN_SUBCOMMAND_RE.match(remainder)
        if explain_match is not None:
            detail = (explain_match.group(1) or "").strip()
            question = (
                f"Explain this review finding in detail: {detail}"
                if detail
                else "Explain this review finding and why the suggested change is needed."
            )
            return InlineReplyTrigger(
                kind="thread_question",
                explicit_mention=True,
                question=question,
            )

        return InlineReplyTrigger(
            kind="thread_question",
            explicit_mention=True,
            question=remainder,
        )

    if has_inline_fix_trigger(cleaned):
        return InlineReplyTrigger(kind="fix_it", explicit_mention=False, instruction=cleaned)

    return None


async def resolve_inline_thread_context(
    handle: RepositoryHandle,
    event: InlineReplyEventLike,
    *,
    bot_logins: Collection[str] = DEFAULT_OPENRABBIT_BOT_LOGINS,
    include_thread_history: bool = False,
) -> InlineThreadContext:
    """Fetch parent review comment metadata and determine thread ownership."""
    normalized_bots = {login.strip().casefold() for login in bot_logins if login.strip()}
    root_comment: PullRequestReviewComment | None = None
    reply_target_id = event.in_reply_to_id or event.comment_id

    if event.event_name == "pull_request_review_comment" and event.in_reply_to_id is not None:
        current_id: int | None = event.in_reply_to_id
        visited: set[int] = set()
        hops = 0
        while current_id is not None and current_id not in visited and hops < _MAX_PARENT_HOPS:
            visited.add(current_id)
            hops += 1
            try:
                fetched = await handle.get_pull_review_comment(current_id)
            except GitHubAPIError as exc:
                if exc.status_code == 404:
                    break
                raise
            root_comment = fetched
            reply_target_id = fetched.id
            current_id = fetched.in_reply_to_id

    is_openrabbit_thread = bool(
        root_comment is not None and root_comment.user.login.strip().casefold() in normalized_bots
    )
    meta = (
        extract_openrabbit_comment_meta(root_comment.body)
        if is_openrabbit_thread and root_comment is not None
        else None
    )

    resolved_path = safe_inline_repo_path(
        meta.file
        if meta is not None
        else (root_comment.path if root_comment is not None else event.path)
    )
    resolved_line: int | None = None
    if meta is not None and meta.line > 0:
        resolved_line = meta.line
    elif root_comment is not None and (root_comment.line or root_comment.original_line):
        candidate_line = root_comment.line or root_comment.original_line
        if candidate_line is not None and candidate_line > 0:
            resolved_line = candidate_line
    elif event.line is not None and event.line > 0:
        resolved_line = event.line

    resolved_start_line: int | None = None
    if meta is not None and meta.start_line is not None and meta.start_line > 0:
        resolved_start_line = meta.start_line
    elif (
        root_comment is not None
        and root_comment.start_line is not None
        and root_comment.start_line > 0
    ):
        resolved_start_line = root_comment.start_line

    extracted_suggestion = (
        extract_committable_suggestion(root_comment.body)
        if is_openrabbit_thread and root_comment is not None
        else None
    )

    thread_messages: list[tuple[str, str]] = []
    if include_thread_history and event.event_name == "pull_request_review_comment":
        all_comments = sorted(
            await handle.list_pull_review_comments(event.pr_number),
            key=lambda item: item.id,
        )
        for item in all_comments:
            if item.id == event.comment_id:
                continue
            if item.id == reply_target_id or item.in_reply_to_id == reply_target_id:
                cleaned_msg = strip_non_trigger_content(item.body)
                if cleaned_msg:
                    thread_messages.append((item.user.login, cleaned_msg))
        if len(thread_messages) > _MAX_THREAD_HISTORY_MESSAGES:
            thread_messages = thread_messages[-_MAX_THREAD_HISTORY_MESSAGES:]

    return InlineThreadContext(
        pr_number=event.pr_number,
        reply_to_comment_id=reply_target_id,
        root_comment=root_comment,
        finding_meta=meta,
        is_openrabbit_thread=is_openrabbit_thread,
        path=resolved_path,
        line=resolved_line,
        start_line=resolved_start_line,
        extracted_suggestion=extracted_suggestion,
        thread_messages=tuple(thread_messages),
    )


def build_contextual_thread_question(context: InlineThreadContext, question: str) -> str:
    """Enrich an inline thread question with file, line, finding, and reply context."""
    parts: list[str] = []
    if context.path:
        if context.line and context.start_line and context.start_line < context.line:
            parts.append(
                f"Inline review thread on `{context.path}` "
                f"(lines {context.start_line}-{context.line})."
            )
        elif context.line:
            parts.append(f"Inline review thread on `{context.path}` (line {context.line}).")
        else:
            parts.append(f"Inline review thread on `{context.path}`.")

    if context.finding_meta is not None:
        parts.append(
            f"Original OpenRabbit finding [{context.finding_meta.severity}/"
            f"{context.finding_meta.category}]: {context.finding_meta.title}."
        )

    if context.thread_messages:
        formatted_history = "\n".join(
            f"- @{author}: {msg[:300]}" for author, msg in context.thread_messages
        )
        if formatted_history:
            parts.append(f"Prior thread context:\n{formatted_history}")

    parts.append(f"Question: {question.strip()}")
    return "\n\n".join(parts)


def format_default_fix_acknowledgement(request: InlineFixRequest) -> str:
    """Render a helpful fallback reply when no sandboxed Fix PR runner is attached."""
    loc = ""
    if request.path:
        if request.line and request.start_line and request.start_line < request.line:
            loc = f" for `{request.path}:{request.start_line}-{request.line}`"
        elif request.line:
            loc = f" for `{request.path}:{request.line}`"
        else:
            loc = f" for `{request.path}`"

    lines = [f"Fix request noted{loc}."]
    if request.extracted_suggestion:
        lines.extend(
            [
                "",
                "The parent comment already includes a verified `suggestion` block that you can "
                "apply directly with GitHub's **Commit suggestion** button, or automated Fix PR "
                "generation will handle it when the sandboxed fix runner is active.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "Automated Fix PR generation is not active on this server instance yet. "
                "You can copy the **AI Prompt** from the parent comment into your coding agent "
                "to apply the change locally.",
            ]
        )
    if request.user_instruction:
        compact_note = " ".join(request.user_instruction.replace("`", "'").split())
        lines.extend(["", f"Requested constraint: `{compact_note}`"])
    return "\n".join(lines)


class InlineReplyProcessor:
    """Process inline review comment and review submission triggers end-to-end."""

    def __init__(
        self,
        handle: RepositoryHandle,
        *,
        command_store: CommandStateStore | None = None,
        fix_handler: InlineFixHandler | None = None,
        thread_question_handler: InlineQuestionHandler | None = None,
        learning_recorder: InlineLearningRecorder | None = None,
        pr_command_executor: InlinePRCommandExecutor | None = None,
        bot_logins: Collection[str] = DEFAULT_OPENRABBIT_BOT_LOGINS,
    ) -> None:
        self._handle = handle
        self._command_store = command_store or InMemoryCommandStateStore()
        self._fix_handler = fix_handler
        self._thread_question_handler = thread_question_handler
        self._learning_recorder = learning_recorder
        self._pr_command_executor = pr_command_executor
        self._bot_logins = frozenset(
            login.strip().casefold() for login in bot_logins if login.strip()
        )
        self._state_lock = asyncio.Lock()
        self._trigger_locks: dict[str, asyncio.Lock] = {}
        self._trigger_refcounts: dict[str, int] = {}

    @asynccontextmanager
    async def _acquire_trigger_lock(self, lock_key: str) -> AsyncIterator[None]:
        lock = self._trigger_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._trigger_locks[lock_key] = lock
        self._trigger_refcounts[lock_key] = self._trigger_refcounts.get(lock_key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._trigger_refcounts.get(lock_key, 1) - 1
            if remaining <= 0:
                self._trigger_refcounts.pop(lock_key, None)
                self._trigger_locks.pop(lock_key, None)
            else:
                self._trigger_refcounts[lock_key] = remaining

    async def __call__(self, event: InlineReplyEventLike) -> None:
        """Adapter matching ``ReviewCommentEventHandler`` in :mod:`api.dispatch`."""
        await self.process(event)

    async def process(self, event: InlineReplyEventLike) -> InlineReplyResult:
        """Validate, resolve thread ownership, execute trigger, and post reply."""
        trigger = parse_inline_reply_trigger(event.body)
        if trigger is None:
            return InlineReplyResult(status="ignored_no_trigger")

        if event.event_name == "pull_request_review" and not trigger.explicit_mention:
            return InlineReplyResult(
                status="ignored_non_openrabbit_thread",
                kind=trigger.kind,
            )

        trigger_key = f"{event.event_name}:{event.comment_id}"
        lock_key = f"{event.repository}:{event.pr_number}:{trigger_key}"

        async with self._acquire_trigger_lock(lock_key):
            async with self._state_lock:
                if self._command_store.load().is_inline_trigger_completed(
                    event.pr_number, trigger_key
                ):
                    return InlineReplyResult(status="ignored_duplicate", kind=trigger.kind)

            context = await resolve_inline_thread_context(
                self._handle,
                event,
                bot_logins=self._bot_logins,
                include_thread_history=(trigger.kind == "thread_question"),
            )
            if not trigger.explicit_mention and not context.is_openrabbit_thread:
                return InlineReplyResult(
                    status="ignored_non_openrabbit_thread",
                    kind=trigger.kind,
                )

            if trigger.kind == "pr_command" and trigger.pr_command is not None:
                cmd = trigger.pr_command
                if cmd.kind in {"pause", "resume", "ignore"}:
                    async with self._state_lock:
                        fresh = self._command_store.load()
                        if cmd.kind == "pause":
                            mutated = fresh.pause(event.pr_number)
                            ack_msg = "Paused automatic OpenRabbit reviews on this pull request."
                        elif cmd.kind == "resume":
                            mutated = fresh.resume(event.pr_number)
                            ack_msg = "Resumed OpenRabbit reviews on this pull request."
                        else:
                            mutated = fresh.ignore(event.pr_number)
                            ack_msg = "Ignoring automatic OpenRabbit reviews on this pull request."
                        self._command_store.save(
                            mutated.mark_inline_trigger_completed(event.pr_number, trigger_key)
                        )
                    reply_id = await self._post_reply(event, context, ack_msg)
                    return InlineReplyResult(
                        status="handled",
                        kind="pr_command",
                        reply_comment_id=reply_id,
                    )

            async with self._state_lock:
                fresh_state = self._command_store.load()
                if fresh_state.is_ignored(event.pr_number) or fresh_state.is_paused(
                    event.pr_number
                ):
                    self._command_store.save(
                        fresh_state.mark_inline_trigger_completed(event.pr_number, trigger_key)
                    )
                    is_paused_or_ignored = True
                else:
                    is_paused_or_ignored = False

            if is_paused_or_ignored:
                _log.info(
                    "inline_replies.skipped_paused",
                    repo=event.repository,
                    pr=event.pr_number,
                    comment_id=event.comment_id,
                    kind=trigger.kind,
                )
                return InlineReplyResult(status="ignored_paused", kind=trigger.kind)

            reply_comment_id: int | None = None
            fix_request: InlineFixRequest | None = None

            if trigger.kind == "fix_it":
                fix_request = InlineFixRequest(
                    repository=event.repository,
                    pr_number=event.pr_number,
                    trigger_comment_id=event.comment_id,
                    thread_root_comment_id=context.reply_to_comment_id,
                    requested_by=event.author_login,
                    path=context.path,
                    line=context.line,
                    start_line=context.start_line,
                    commit_id=event.commit_id,
                    finding_meta=context.finding_meta,
                    parent_comment_body=(
                        context.root_comment.body if context.root_comment is not None else None
                    ),
                    extracted_suggestion=context.extracted_suggestion,
                    user_instruction=trigger.instruction,
                    installation_id=event.installation_id,
                )
                if self._fix_handler is not None:
                    outcome = await self._fix_handler(fix_request, self._handle)
                    reply_text = (
                        outcome.reply_body
                        if isinstance(outcome, InlineFixOutcome)
                        else (outcome or "")
                    )
                else:
                    reply_text = format_default_fix_acknowledgement(fix_request)
                if reply_text.strip():
                    reply_comment_id = await self._post_reply(event, context, reply_text)

            elif trigger.kind == "thread_question":
                if self._thread_question_handler is not None:
                    reply_text = await self._thread_question_handler(
                        context,
                        trigger.question,
                        self._handle,
                    )
                else:
                    reply_text = "Inline Q&A is not configured on this OpenRabbit server."
                if reply_text.strip():
                    reply_comment_id = await self._post_reply(event, context, reply_text)

            elif trigger.kind == "learn":
                scoped_instruction = _format_scoped_learning(trigger.instruction, context.path)
                recorded = False
                if self._learning_recorder is not None:
                    recorded = self._learning_recorder(
                        self._handle.full_name,
                        event.pr_number,
                        event.comment_id,
                        event.author_login,
                        scoped_instruction,
                    )
                reply_text = (
                    f"Recorded this learning for future reviews on `{self._handle.full_name}`."
                    if recorded
                    else "Repository learnings are currently disabled in OpenRabbit settings."
                )
                reply_comment_id = await self._post_reply(event, context, reply_text)

            elif trigger.kind == "pr_command" and trigger.pr_command is not None:
                reply_text = ""
                if self._pr_command_executor is not None:
                    param_count = len(inspect.signature(self._pr_command_executor).parameters)
                    if param_count >= 5:
                        five_arg_exec = cast(
                            Callable[
                                [PullRequestCommand, int, RepositoryHandle, str, int],
                                Awaitable[str | None],
                            ],
                            self._pr_command_executor,
                        )
                        result_text = await five_arg_exec(
                            trigger.pr_command,
                            event.pr_number,
                            self._handle,
                            event.author_login,
                            event.comment_id,
                        )
                    else:
                        three_arg_exec = cast(
                            Callable[
                                [PullRequestCommand, int, RepositoryHandle],
                                Awaitable[str | None],
                            ],
                            self._pr_command_executor,
                        )
                        result_text = await three_arg_exec(
                            trigger.pr_command,
                            event.pr_number,
                            self._handle,
                        )
                    reply_text = result_text or ""
                if reply_text.strip():
                    reply_comment_id = await self._post_reply(event, context, reply_text)

            async with self._state_lock:
                latest_state = self._command_store.load().mark_inline_trigger_completed(
                    event.pr_number,
                    trigger_key,
                )
                self._command_store.save(latest_state)

            return InlineReplyResult(
                status="handled",
                kind=trigger.kind,
                reply_comment_id=reply_comment_id,
                fix_request=fix_request,
            )

    async def _post_reply(
        self,
        event: InlineReplyEventLike,
        context: InlineThreadContext,
        body: str,
    ) -> int:
        if event.event_name == "pull_request_review_comment":
            created = await self._handle.create_pull_review_comment_reply(
                event.pr_number,
                context.reply_to_comment_id,
                body=body,
            )
            return created.id
        issue_comment = await self._handle.create_issue_comment(event.pr_number, body=body)
        return issue_comment.id


def _format_scoped_learning(instruction: str, path: str | None) -> str:
    cleaned = " ".join(instruction.split())
    if path and path not in cleaned:
        candidate = f"[Context: {path}] {cleaned}"
        if len(candidate) <= 1000:
            return candidate
    return cleaned[:1000]
