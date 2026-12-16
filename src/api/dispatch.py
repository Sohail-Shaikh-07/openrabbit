"""Map GitHub webhook payloads into shared review and GitHub App handlers."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from github_ import (
    DEFAULT_OPENRABBIT_BOT_LOGINS,
    EventKind,
    Handler,
    IssueComment,
    PollEvent,
    PullRequestSummary,
    RepositoryHandle,
    has_inline_fix_trigger,
    parse_inline_reply_trigger,
    parse_openrabbit_command,
)

_ACTION_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_MAX_PUSH_COMMITS = 100
_MAX_PUSH_PATHS = 500


class WebhookPayloadError(ValueError):
    """Raised when an actionable webhook payload is malformed or misrouted."""


@dataclass(frozen=True)
class InstallationWebhookEvent:
    """Normalized GitHub App ``installation`` or ``installation_repositories`` event."""

    event_name: Literal["installation", "installation_repositories"]
    action: str
    installation_id: int
    account_login: str
    repository_selection: str | None = None
    repositories: tuple[str, ...] = ()
    repositories_added: tuple[str, ...] = ()
    repositories_removed: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewCommentWebhookEvent:
    """Normalized ``pull_request_review_comment`` or ``pull_request_review`` event."""

    event_name: Literal["pull_request_review_comment", "pull_request_review"]
    action: str
    repository: str
    pr_number: int
    comment_id: int
    author_login: str
    body: str
    path: str | None = None
    line: int | None = None
    in_reply_to_id: int | None = None
    commit_id: str | None = None
    installation_id: int | None = None


@dataclass(frozen=True)
class ReviewThreadWebhookEvent:
    """Normalized ``pull_request_review_thread`` event (e.g. ``resolved``)."""

    action: str
    repository: str
    pr_number: int
    thread_node_id: str
    comment_ids: tuple[int, ...] = ()
    resolved_by_login: str | None = None
    installation_id: int | None = None


@dataclass(frozen=True)
class CheckRunWebhookEvent:
    """Normalized ``check_run`` or ``check_suite`` re-request / action event."""

    event_name: Literal["check_run", "check_suite"]
    action: str
    repository: str
    target_id: int
    name: str
    head_sha: str
    pr_numbers: tuple[int, ...] = ()
    requested_action_identifier: str | None = None
    sender_login: str | None = None
    app_id: int | None = None
    installation_id: int | None = None


@dataclass(frozen=True)
class PushWebhookEvent:
    """Normalized branch ``push`` event for incremental indexing and status tracking."""

    repository: str
    ref: str
    before_sha: str
    after_sha: str
    deleted: bool = False
    default_branch: str | None = None
    commit_shas: tuple[str, ...] = ()
    modified_paths: tuple[str, ...] = ()
    sender_login: str | None = None
    installation_id: int | None = None


InstallationEventHandler = Callable[[InstallationWebhookEvent], Awaitable[None]]
ReviewCommentEventHandler = Callable[[ReviewCommentWebhookEvent], Awaitable[None]]
ReviewThreadEventHandler = Callable[[ReviewThreadWebhookEvent], Awaitable[None]]
CheckRunEventHandler = Callable[[CheckRunWebhookEvent], Awaitable[None]]
PushEventHandler = Callable[[PushWebhookEvent], Awaitable[None]]


@dataclass(frozen=True)
class WebhookDispatchRequest:
    """Validated work that can be handed to the shared review or App event handlers."""

    repository: str
    pr_number: int | None = None
    event_kind: EventKind | None = None
    pull_request: PullRequestSummary | None = None
    source_comment_id: int | None = None
    installation_id: int | None = None
    pr_action: str | None = None
    label_name: str | None = None
    installation_event: InstallationWebhookEvent | None = None
    review_comment_event: ReviewCommentWebhookEvent | None = None
    review_thread_event: ReviewThreadWebhookEvent | None = None
    check_run_event: CheckRunWebhookEvent | None = None
    push_event: PushWebhookEvent | None = None


@dataclass(frozen=True)
class WebhookDispatchPlan:
    """Mapping outcome for an accepted GitHub event."""

    repository: str
    request: WebhookDispatchRequest | None
    reason: str


class WebhookEventDispatcher:
    """Prepare webhook work and execute it through shared review and App hooks."""

    def __init__(
        self,
        *,
        expected_repository: str,
        handle: RepositoryHandle,
        handler: Handler,
        expected_app_id: int | None = None,
        on_installation_event: InstallationEventHandler | None = None,
        on_review_comment_event: ReviewCommentEventHandler | None = None,
        on_review_thread_event: ReviewThreadEventHandler | None = None,
        on_check_run_event: CheckRunEventHandler | None = None,
        on_push_event: PushEventHandler | None = None,
    ) -> None:
        self._expected_repository = expected_repository
        self._handle = handle
        self._handler = handler
        self._expected_app_id = expected_app_id
        self._on_installation_event = on_installation_event
        self._on_review_comment_event = on_review_comment_event
        self._on_review_thread_event = on_review_thread_event
        self._on_check_run_event = on_check_run_event
        self._on_push_event = on_push_event

    def prepare(
        self,
        event_name: str,
        payload: dict[str, object],
        *,
        expected_app_id: int | None = None,
    ) -> WebhookDispatchPlan:
        """Validate and map a webhook payload without performing I/O."""
        plan = map_webhook_event(
            event_name,
            payload,
            expected_repository=self._expected_repository,
            expected_app_id=(
                self._expected_app_id if self._expected_app_id is not None else expected_app_id
            ),
            has_review_comment_hook=self._on_review_comment_event is not None,
        )
        req = plan.request
        if req is None:
            return plan
        if req.installation_event is not None and self._on_installation_event is None:
            return WebhookDispatchPlan(
                repository=plan.repository,
                request=None,
                reason="installation_handler_unconfigured",
            )
        if req.push_event is not None and self._on_push_event is None:
            return WebhookDispatchPlan(
                repository=plan.repository,
                request=None,
                reason="push_handler_unconfigured",
            )
        if req.review_thread_event is not None and self._on_review_thread_event is None:
            return WebhookDispatchPlan(
                repository=plan.repository,
                request=None,
                reason="review_thread_handler_unconfigured",
            )
        if (
            req.check_run_event is not None
            and self._on_check_run_event is None
            and req.pr_number is None
        ):
            return WebhookDispatchPlan(
                repository=plan.repository,
                request=None,
                reason="check_run_without_pr_ignored",
            )
        return plan

    async def dispatch(self, request: WebhookDispatchRequest) -> None:
        """Run prepared work through specialized hooks or the polling review handler."""
        if request.installation_event is not None:
            if self._on_installation_event is not None:
                await self._on_installation_event(request.installation_event)
            return

        if request.push_event is not None:
            if self._on_push_event is not None:
                await self._on_push_event(request.push_event)
            return

        if request.review_thread_event is not None:
            if self._on_review_thread_event is not None:
                await self._on_review_thread_event(request.review_thread_event)
            return

        if request.check_run_event is not None:
            if self._on_check_run_event is not None:
                await self._on_check_run_event(request.check_run_event)
                return
            if request.pr_number is not None:
                pull_request = await self._handle.get_pull_request(request.pr_number)
                await self._handler(
                    PollEvent(kind="pull_request_updated", pull_request=pull_request),
                    self._handle,
                )
            return

        if request.review_comment_event is not None:
            if self._on_review_comment_event is not None:
                await self._on_review_comment_event(request.review_comment_event)
                return
            if (
                request.pr_number is not None
                and parse_openrabbit_command(request.review_comment_event.body) is not None
            ):
                pull_request = await self._handle.get_pull_request(request.pr_number)
                await self._handler(
                    PollEvent(kind="pull_request_updated", pull_request=pull_request),
                    self._handle,
                )
            return

        if request.event_kind is not None and request.pull_request is not None:
            event = PollEvent(
                kind=request.event_kind,
                pull_request=request.pull_request,
                pr_action=request.pr_action,
                label_name=request.label_name,
            )
            await self._handler(event, self._handle)
            return

        if request.pr_number is None:
            raise WebhookPayloadError("Actionable PR webhook dispatch requires a pr_number.")
        pull_request = await self._handle.get_pull_request(request.pr_number)
        event = PollEvent(
            kind=request.event_kind or "pull_request_updated",
            pull_request=pull_request,
            pr_action=request.pr_action,
            label_name=request.label_name,
        )
        await self._handler(event, self._handle)


def map_webhook_event(
    event_name: str,
    payload: dict[str, object],
    *,
    expected_repository: str,
    expected_app_id: int | None = None,
    has_review_comment_hook: bool = False,
) -> WebhookDispatchPlan:
    """Map supported GitHub events into shared review-handler or App hook work."""
    if event_name in {"installation", "installation_repositories"}:
        return _map_installation_event(
            event_name,  # type: ignore[arg-type]
            payload,
            expected_repository=expected_repository,
        )

    repository = _repository_full_name(payload)
    if expected_repository != "*" and repository.casefold() != expected_repository.casefold():
        raise WebhookPayloadError("Webhook repository does not match repository.target.")

    if event_name == "ping":
        return WebhookDispatchPlan(repository=repository, request=None, reason="ping")
    if event_name == "pull_request":
        return _map_pull_request(payload, repository=repository)
    if event_name == "issue_comment":
        return _map_issue_comment(payload, repository=repository)
    if event_name == "pull_request_review_comment":
        return _map_pull_request_review_comment(
            payload,
            repository=repository,
            has_review_comment_hook=has_review_comment_hook,
        )
    if event_name == "pull_request_review":
        return _map_pull_request_review(
            payload,
            repository=repository,
            has_review_comment_hook=has_review_comment_hook,
        )
    if event_name == "pull_request_review_thread":
        return _map_pull_request_review_thread(payload, repository=repository)
    if event_name in {"check_run", "check_suite"}:
        return _map_check_event(
            event_name,  # type: ignore[arg-type]
            payload,
            repository=repository,
            expected_app_id=expected_app_id,
        )
    if event_name == "push":
        return _map_push_event(payload, repository=repository)
    raise WebhookPayloadError("GitHub webhook event is unsupported for dispatch.")


def _map_pull_request(
    payload: dict[str, object],
    *,
    repository: str,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    event_kinds: dict[str, EventKind] = {
        "opened": "pull_request_opened",
        "reopened": "pull_request_opened",
        "ready_for_review": "pull_request_opened",
        "synchronize": "commit_pushed",
        "labeled": "pull_request_updated",
        "edited": "pull_request_updated",
    }
    event_kind = event_kinds.get(action)
    if event_kind is None:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"pull_request_action_{action}_ignored",
        )

    if action == "edited":
        if _is_bot_sender(payload):
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="pull_request_edited_by_bot_ignored",
            )
        changes = payload.get("changes")
        if isinstance(changes, dict) and not ({"title", "body", "base"} & set(changes)):
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="pull_request_edited_unrelated_ignored",
            )

    label_name: str | None = None
    if action == "labeled":
        sender = payload.get("sender")
        sender_login = sender.get("login") if isinstance(sender, dict) else None
        if (
            isinstance(sender_login, str)
            and sender_login.strip().casefold() in DEFAULT_OPENRABBIT_BOT_LOGINS
        ):
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="pull_request_labeled_by_openrabbit_ignored",
            )
        raw_label = payload.get("label")
        if not isinstance(raw_label, dict):
            raise WebhookPayloadError("Labeled pull request webhook is missing label data.")
        raw_label_name = raw_label.get("name")
        if not isinstance(raw_label_name, str) or not raw_label_name.strip():
            raise WebhookPayloadError("Labeled pull request webhook has an invalid label name.")
        label_name = raw_label_name.strip()

    raw_pull_request = payload.get("pull_request")
    if not isinstance(raw_pull_request, dict):
        raise WebhookPayloadError("Pull request webhook payload is missing pull_request data.")
    _validate_pull_request_base_repository(raw_pull_request, repository=repository)
    try:
        pull_request = PullRequestSummary.model_validate(raw_pull_request)
    except ValidationError as exc:
        raise WebhookPayloadError("Pull request webhook payload is malformed.") from exc
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            pr_number=pull_request.number,
            event_kind=event_kind,
            pull_request=pull_request,
            installation_id=_optional_installation_id(payload),
            pr_action=action,
            label_name=label_name,
        ),
        reason="scheduled",
    )


def _map_issue_comment(
    payload: dict[str, object],
    *,
    repository: str,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    if action != "created":
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"issue_comment_action_{action}_ignored",
        )

    issue = payload.get("issue")
    if not isinstance(issue, dict):
        raise WebhookPayloadError("Issue comment webhook payload is missing issue data.")
    if not isinstance(issue.get("pull_request"), dict):
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="issue_comment_not_on_pull_request",
        )
    pr_number = _positive_int(
        issue.get("number"),
        error="Issue comment webhook payload has an invalid issue number.",
    )

    raw_comment = payload.get("comment")
    if not isinstance(raw_comment, dict):
        raise WebhookPayloadError("Issue comment webhook payload is missing comment data.")
    if _is_bot_actor(raw_comment.get("user")) or _is_bot_sender(payload):
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="issue_comment_from_bot_ignored",
        )
    try:
        comment = IssueComment.model_validate(raw_comment)
    except ValidationError as exc:
        raise WebhookPayloadError("Issue comment webhook payload is malformed.") from exc
    if parse_openrabbit_command(comment.body) is None:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="issue_comment_without_command",
        )
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            pr_number=pr_number,
            source_comment_id=comment.id,
            installation_id=_optional_installation_id(payload),
        ),
        reason="scheduled",
    )


def _map_pull_request_review_comment(
    payload: dict[str, object],
    *,
    repository: str,
    has_review_comment_hook: bool,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    if action not in {"created", "edited"}:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"review_comment_action_{action}_ignored",
        )

    raw_pr = payload.get("pull_request")
    if not isinstance(raw_pr, dict):
        raise WebhookPayloadError("Review comment webhook payload is missing pull_request data.")
    _validate_pull_request_base_repository(raw_pr, repository=repository)
    pr_number = _positive_int(
        raw_pr.get("number"),
        error="Review comment webhook payload has an invalid pull_request number.",
    )

    raw_comment = payload.get("comment")
    if not isinstance(raw_comment, dict):
        raise WebhookPayloadError("Review comment webhook payload is missing comment data.")
    if _is_bot_actor(raw_comment.get("user")) or _is_bot_sender(payload):
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="review_comment_from_bot_ignored",
        )

    comment_id = _positive_int(
        raw_comment.get("id"),
        error="Review comment webhook payload has an invalid comment ID.",
    )
    author_login = _actor_login(raw_comment.get("user"), field="comment.user")
    body = raw_comment.get("body")
    if not isinstance(body, str):
        raise WebhookPayloadError("Review comment webhook payload is missing comment body.")

    raw_reply_id = raw_comment.get("in_reply_to_id")
    in_reply_to_id = (
        raw_reply_id
        if isinstance(raw_reply_id, int) and not isinstance(raw_reply_id, bool) and raw_reply_id > 0
        else None
    )
    has_command = parse_openrabbit_command(body) is not None
    has_fix_trigger = has_inline_fix_trigger(body)
    has_inline_trigger = parse_inline_reply_trigger(body) is not None
    if has_review_comment_hook:
        actionable = (
            has_command or has_fix_trigger or has_inline_trigger or (in_reply_to_id is not None)
        )
    else:
        if has_fix_trigger and not has_command:
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="review_comment_fix_handler_unconfigured",
            )
        actionable = has_command
    if not actionable:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="review_comment_without_trigger",
        )

    raw_path = raw_comment.get("path")
    raw_line = raw_comment.get("line") or raw_comment.get("original_line")
    raw_commit = raw_comment.get("commit_id")
    installation_id = _optional_installation_id(payload)

    event = ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action=action,
        repository=repository,
        pr_number=pr_number,
        comment_id=comment_id,
        author_login=author_login,
        body=body,
        path=raw_path.strip() if isinstance(raw_path, str) and raw_path.strip() else None,
        line=(
            raw_line
            if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0
            else None
        ),
        in_reply_to_id=in_reply_to_id,
        commit_id=(
            raw_commit.strip() if isinstance(raw_commit, str) and raw_commit.strip() else None
        ),
        installation_id=installation_id,
    )
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            pr_number=pr_number,
            source_comment_id=comment_id,
            installation_id=installation_id,
            review_comment_event=event,
        ),
        reason="scheduled",
    )


def _map_pull_request_review(
    payload: dict[str, object],
    *,
    repository: str,
    has_review_comment_hook: bool = False,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    if action != "submitted":
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"pull_request_review_action_{action}_ignored",
        )

    raw_pr = payload.get("pull_request")
    if not isinstance(raw_pr, dict):
        raise WebhookPayloadError("Pull request review webhook is missing pull_request data.")
    _validate_pull_request_base_repository(raw_pr, repository=repository)
    pr_number = _positive_int(
        raw_pr.get("number"),
        error="Pull request review webhook has an invalid pull_request number.",
    )

    raw_review = payload.get("review")
    if not isinstance(raw_review, dict):
        raise WebhookPayloadError("Pull request review webhook is missing review data.")
    if _is_bot_actor(raw_review.get("user")) or _is_bot_sender(payload):
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="pull_request_review_from_bot_ignored",
        )

    review_id = _positive_int(
        raw_review.get("id"),
        error="Pull request review webhook has an invalid review ID.",
    )
    author_login = _actor_login(raw_review.get("user"), field="review.user")
    raw_body = raw_review.get("body")
    body = raw_body if isinstance(raw_body, str) else ""
    if not body.strip():
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="pull_request_review_without_trigger",
        )
    has_command = parse_openrabbit_command(body) is not None
    has_fix_trigger = has_inline_fix_trigger(body)
    has_inline_trigger = parse_inline_reply_trigger(body) is not None
    if has_review_comment_hook:
        if not (has_command or has_fix_trigger or has_inline_trigger):
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="pull_request_review_without_trigger",
            )
    else:
        if has_fix_trigger and not has_command:
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="pull_request_review_fix_handler_unconfigured",
            )
        if not has_command:
            return WebhookDispatchPlan(
                repository=repository,
                request=None,
                reason="pull_request_review_without_trigger",
            )

    installation_id = _optional_installation_id(payload)
    event = ReviewCommentWebhookEvent(
        event_name="pull_request_review",
        action=action,
        repository=repository,
        pr_number=pr_number,
        comment_id=review_id,
        author_login=author_login,
        body=body,
        installation_id=installation_id,
    )
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            pr_number=pr_number,
            source_comment_id=review_id,
            installation_id=installation_id,
            review_comment_event=event,
        ),
        reason="scheduled",
    )


def _map_pull_request_review_thread(
    payload: dict[str, object],
    *,
    repository: str,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    if action not in {"resolved", "unresolved"}:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"review_thread_action_{action}_ignored",
        )

    raw_pr = payload.get("pull_request")
    if not isinstance(raw_pr, dict):
        raise WebhookPayloadError("Review thread webhook payload is missing pull_request data.")
    _validate_pull_request_base_repository(raw_pr, repository=repository)
    pr_number = _positive_int(
        raw_pr.get("number"),
        error="Review thread webhook payload has an invalid pull_request number.",
    )

    raw_thread = payload.get("thread")
    if not isinstance(raw_thread, dict):
        raise WebhookPayloadError("Review thread webhook payload is missing thread data.")
    node_id = raw_thread.get("node_id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise WebhookPayloadError("Review thread webhook payload is missing thread.node_id.")

    comment_ids: list[int] = []
    raw_comments = raw_thread.get("comments")
    if isinstance(raw_comments, list):
        for item in raw_comments:
            if isinstance(item, dict):
                cid = item.get("id")
                if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
                    comment_ids.append(cid)

    resolved_by = _optional_trimmed_str(payload.get("sender"), "login")
    installation_id = _optional_installation_id(payload)
    event = ReviewThreadWebhookEvent(
        action=action,
        repository=repository,
        pr_number=pr_number,
        thread_node_id=node_id.strip(),
        comment_ids=tuple(comment_ids),
        resolved_by_login=resolved_by,
        installation_id=installation_id,
    )
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            pr_number=pr_number,
            installation_id=installation_id,
            review_thread_event=event,
        ),
        reason="scheduled",
    )


def _map_check_event(
    event_name: Literal["check_run", "check_suite"],
    payload: dict[str, object],
    *,
    repository: str,
    expected_app_id: int | None,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    allowed_actions = (
        {"rerequested", "requested_action"}
        if event_name == "check_run"
        else {"rerequested", "requested"}
    )
    if action not in allowed_actions:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"{event_name}_action_{action}_ignored",
        )

    raw_obj = payload.get(event_name)
    if not isinstance(raw_obj, dict):
        raise WebhookPayloadError(f"GitHub {event_name} webhook payload is missing {event_name}.")

    target_id = _positive_int(
        raw_obj.get("id"),
        error=f"GitHub {event_name} webhook payload has an invalid {event_name}.id.",
    )
    head_sha = raw_obj.get("head_sha")
    if not isinstance(head_sha, str) or not _HEX_SHA_RE.fullmatch(head_sha.strip()):
        raise WebhookPayloadError(f"GitHub {event_name} webhook payload has an invalid head_sha.")

    app_id: int | None = None
    raw_app = raw_obj.get("app")
    if isinstance(raw_app, dict):
        raw_app_id = raw_app.get("id")
        if isinstance(raw_app_id, int) and not isinstance(raw_app_id, bool) and raw_app_id > 0:
            app_id = raw_app_id

    if expected_app_id is not None and app_id is not None and app_id != expected_app_id:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason=f"{event_name}_foreign_app_ignored",
        )

    pr_numbers: list[int] = []
    raw_prs = raw_obj.get("pull_requests")
    if isinstance(raw_prs, list):
        for pr_item in raw_prs:
            if not isinstance(pr_item, dict):
                continue
            _validate_pull_request_base_repository(pr_item, repository=repository)
            num = pr_item.get("number")
            if isinstance(num, int) and not isinstance(num, bool) and num > 0:
                pr_numbers.append(num)

    raw_name = raw_obj.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else event_name

    requested_action_id: str | None = None
    if action == "requested_action":
        raw_req_action = payload.get("requested_action")
        if isinstance(raw_req_action, dict):
            ident = raw_req_action.get("identifier")
            if isinstance(ident, str) and ident.strip():
                requested_action_id = ident.strip()

    installation_id = _optional_installation_id(payload)
    sender_login = _optional_trimmed_str(payload.get("sender"), "login")
    event = CheckRunWebhookEvent(
        event_name=event_name,
        action=action,
        repository=repository,
        target_id=target_id,
        name=name,
        head_sha=head_sha.strip(),
        pr_numbers=tuple(dict.fromkeys(pr_numbers)),
        requested_action_identifier=requested_action_id,
        sender_login=sender_login,
        app_id=app_id,
        installation_id=installation_id,
    )
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            pr_number=pr_numbers[0] if pr_numbers else None,
            installation_id=installation_id,
            check_run_event=event,
        ),
        reason="scheduled",
    )


def _map_installation_event(
    event_name: Literal["installation", "installation_repositories"],
    payload: dict[str, object],
    *,
    expected_repository: str,
) -> WebhookDispatchPlan:
    action = _required_action(payload)
    raw_inst = payload.get("installation")
    if not isinstance(raw_inst, dict):
        raise WebhookPayloadError("Installation webhook payload is missing installation data.")
    installation_id = _positive_int(
        raw_inst.get("id"),
        error="Installation webhook payload has an invalid installation.id.",
    )
    account_login = _actor_login(raw_inst.get("account"), field="installation.account")
    raw_selection = raw_inst.get("repository_selection")
    repo_selection = (
        raw_selection.strip() if isinstance(raw_selection, str) and raw_selection.strip() else None
    )

    repositories = _extract_repo_names(payload.get("repositories"))
    added = _extract_repo_names(payload.get("repositories_added"))
    removed = _extract_repo_names(payload.get("repositories_removed"))

    effective_repo = f"{account_login}/*" if expected_repository == "*" else expected_repository
    if expected_repository != "*":
        expected_owner = expected_repository.split("/", 1)[0]
        if account_login.casefold() != expected_owner.casefold():
            return WebhookDispatchPlan(
                repository=f"{account_login}/*",
                request=None,
                reason="installation_unmatched_owner_ignored",
            )
        mentioned = (*repositories, *added, *removed)
        if (
            mentioned
            and (event_name == "installation_repositories" or repo_selection != "all")
            and not any(r.casefold() == expected_repository.casefold() for r in mentioned)
        ):
            return WebhookDispatchPlan(
                repository=effective_repo,
                request=None,
                reason="installation_unmatched_target_ignored",
            )

    allowed_actions = (
        {"created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"}
        if event_name == "installation"
        else {"added", "removed"}
    )
    if action not in allowed_actions:
        return WebhookDispatchPlan(
            repository=effective_repo,
            request=None,
            reason=f"{event_name}_action_{action}_ignored",
        )

    event = InstallationWebhookEvent(
        event_name=event_name,
        action=action,
        installation_id=installation_id,
        account_login=account_login,
        repository_selection=repo_selection,
        repositories=repositories,
        repositories_added=added,
        repositories_removed=removed,
    )
    return WebhookDispatchPlan(
        repository=effective_repo,
        request=WebhookDispatchRequest(
            repository=effective_repo,
            installation_id=installation_id,
            installation_event=event,
        ),
        reason="scheduled",
    )


def _map_push_event(
    payload: dict[str, object],
    *,
    repository: str,
) -> WebhookDispatchPlan:
    raw_ref = payload.get("ref")
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise WebhookPayloadError("Push webhook payload is missing ref.")
    ref = raw_ref.strip()
    if not ref.startswith("refs/heads/"):
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="push_non_branch_ignored",
        )

    deleted = bool(payload.get("deleted", False))
    raw_after = payload.get("after")
    raw_before = payload.get("before")
    if not isinstance(raw_after, str) or not _HEX_SHA_RE.fullmatch(raw_after.strip()):
        raise WebhookPayloadError("Push webhook payload has an invalid after SHA.")
    before_sha = (
        raw_before.strip()
        if isinstance(raw_before, str) and _HEX_SHA_RE.fullmatch(raw_before.strip())
        else "0" * 40
    )
    after_sha = raw_after.strip()
    if deleted or set(after_sha) == {"0"}:
        return WebhookDispatchPlan(
            repository=repository,
            request=None,
            reason="push_branch_deleted_ignored",
        )

    default_branch = _optional_trimmed_str(payload.get("repository"), "default_branch")

    commit_shas: list[str] = []
    modified_paths: list[str] = []
    seen_paths: set[str] = set()
    raw_commits = payload.get("commits")
    if isinstance(raw_commits, list):
        for commit in raw_commits[:_MAX_PUSH_COMMITS]:
            if not isinstance(commit, dict):
                continue
            cid = commit.get("id")
            if isinstance(cid, str) and _HEX_SHA_RE.fullmatch(cid.strip()):
                commit_shas.append(cid.strip())
            for path_key in ("added", "modified", "removed"):
                raw_paths = commit.get(path_key)
                if not isinstance(raw_paths, list):
                    continue
                for p in raw_paths:
                    if (
                        isinstance(p, str)
                        and p.strip()
                        and p.strip() not in seen_paths
                        and len(modified_paths) < _MAX_PUSH_PATHS
                    ):
                        cleaned_p = p.strip()
                        seen_paths.add(cleaned_p)
                        modified_paths.append(cleaned_p)

    sender_login = _optional_trimmed_str(payload.get("sender"), "login")
    installation_id = _optional_installation_id(payload)
    event = PushWebhookEvent(
        repository=repository,
        ref=ref,
        before_sha=before_sha,
        after_sha=after_sha,
        deleted=False,
        default_branch=default_branch,
        commit_shas=tuple(commit_shas),
        modified_paths=tuple(modified_paths),
        sender_login=sender_login,
        installation_id=installation_id,
    )
    return WebhookDispatchPlan(
        repository=repository,
        request=WebhookDispatchRequest(
            repository=repository,
            installation_id=installation_id,
            push_event=event,
        ),
        reason="scheduled",
    )


def _extract_repo_names(raw_items: object) -> tuple[str, ...]:
    if not isinstance(raw_items, list):
        return ()
    names: list[str] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        full_name = item.get("full_name")
        if isinstance(full_name, str) and full_name.strip():
            names.append(full_name.strip())
    return tuple(dict.fromkeys(names))


def _repository_full_name(payload: dict[str, object]) -> str:
    repository = payload.get("repository")
    if not isinstance(repository, dict):
        raise WebhookPayloadError("GitHub webhook payload is missing repository data.")
    full_name = repository.get("full_name")
    if not isinstance(full_name, str) or not full_name.strip():
        raise WebhookPayloadError("GitHub webhook repository name is invalid.")
    return full_name.strip()


def _required_action(payload: dict[str, object]) -> str:
    value = payload.get("action")
    if not isinstance(value, str) or not value.strip():
        raise WebhookPayloadError("GitHub webhook payload is missing action.")
    normalized = value.strip().lower()
    if not _ACTION_RE.fullmatch(normalized):
        raise WebhookPayloadError("GitHub webhook payload has an invalid action.")
    return normalized


def _positive_int(value: object, *, error: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WebhookPayloadError(error)
    return value


def _optional_installation_id(payload: dict[str, object]) -> int | None:
    installation = payload.get("installation")
    if not isinstance(installation, dict):
        return None
    inst_id = installation.get("id")
    if isinstance(inst_id, int) and not isinstance(inst_id, bool) and inst_id > 0:
        return inst_id
    return None


def _optional_trimmed_str(container: object, key: str) -> str | None:
    if not isinstance(container, dict):
        return None
    val = container.get(key)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _actor_login(actor: object, *, field: str) -> str:
    if not isinstance(actor, dict):
        raise WebhookPayloadError(f"GitHub webhook payload is missing {field}.")
    login = actor.get("login")
    if not isinstance(login, str) or not login.strip():
        raise WebhookPayloadError(f"GitHub webhook payload has an invalid {field}.login.")
    return login.strip()


def _is_bot_actor(actor: object) -> bool:
    if not isinstance(actor, dict):
        return False
    user_type = actor.get("type")
    if isinstance(user_type, str) and user_type.strip().lower() == "bot":
        return True
    login = actor.get("login")
    return isinstance(login, str) and login.strip().lower().endswith("[bot]")


def _is_bot_sender(payload: dict[str, object]) -> bool:
    return _is_bot_actor(payload.get("sender"))


def _validate_pull_request_base_repository(
    pull_request: dict[str, object],
    *,
    repository: str,
) -> None:
    base = pull_request.get("base")
    if not isinstance(base, dict):
        return
    base_repository = base.get("repo")
    if base_repository is None:
        return
    if not isinstance(base_repository, dict):
        raise WebhookPayloadError("Pull request base repository metadata is malformed.")
    full_name = base_repository.get("full_name")
    if not isinstance(full_name, str) or not full_name.strip():
        raise WebhookPayloadError("Pull request base repository metadata is malformed.")
    if full_name.strip().casefold() != repository.casefold():
        raise WebhookPayloadError("Pull request base repository does not match repository.target.")
