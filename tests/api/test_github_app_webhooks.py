"""Tests for expanded GitHub App webhook intake and routing (OP-178)."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from api import (
    GITHUB_WEBHOOK_PATH,
    CheckRunWebhookEvent,
    InstallationWebhookEvent,
    PushWebhookEvent,
    ReviewCommentWebhookEvent,
    ReviewThreadWebhookEvent,
    SQLiteDeliveryStateStore,
    WebhookEventDispatcher,
    WebhookPayloadError,
    create_app,
    map_webhook_event,
)
from configs import (
    GITHUB_APP_WEBHOOK_EVENTS,
    RepositorySettings,
    Settings,
    WebhookSettings,
)
from github_ import (
    GitHubAppCredentials,
    GitHubAppCredentialsStore,
    PullRequest,
    RepositoryHandle,
)


def _pr_summary(number: int = 42) -> dict[str, object]:
    return {
        "number": number,
        "title": "Refactor auth pipeline",
        "state": "open",
        "draft": False,
        "user": {"login": "alice", "id": 1},
        "head": {"ref": "feature/auth", "sha": "a" * 40, "label": "alice:feature/auth"},
        "base": {
            "ref": "main",
            "sha": "b" * 40,
            "label": "o:main",
            "repo": {"full_name": "o/r"},
        },
        "created_at": "2026-08-01T00:00:00Z",
        "updated_at": "2026-08-01T01:00:00Z",
        "labels": [],
    }


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_webhook_settings_accept_all_github_app_events() -> None:
    ws = WebhookSettings(enabled=True, allowed_events=list(GITHUB_APP_WEBHOOK_EVENTS))
    assert set(ws.allowed_events) == set(GITHUB_APP_WEBHOOK_EVENTS)


def test_pull_request_labeled_and_edited_mapping_and_bot_guard() -> None:
    labeled = map_webhook_event(
        "pull_request",
        {
            "repository": {"full_name": "o/r"},
            "action": "labeled",
            "label": {"name": "always-review"},
            "pull_request": _pr_summary(),
            "installation": {"id": 9001},
        },
        expected_repository="o/r",
    )
    assert labeled.request is not None
    assert labeled.request.event_kind == "pull_request_updated"
    assert labeled.request.label_name == "always-review"
    assert labeled.request.installation_id == 9001

    edited_human = map_webhook_event(
        "pull_request",
        {
            "repository": {"full_name": "o/r"},
            "action": "edited",
            "changes": {"body": {"from": "old"}},
            "sender": {"login": "alice", "type": "User"},
            "pull_request": _pr_summary(),
        },
        expected_repository="o/r",
    )
    assert edited_human.request is not None
    assert edited_human.request.event_kind == "pull_request_updated"

    edited_bot = map_webhook_event(
        "pull_request",
        {
            "repository": {"full_name": "o/r"},
            "action": "edited",
            "changes": {"body": {"from": "old"}},
            "sender": {"login": "openrabbit[bot]", "type": "Bot"},
            "pull_request": _pr_summary(),
        },
        expected_repository="o/r",
    )
    assert edited_bot.request is None
    assert edited_bot.reason == "pull_request_edited_by_bot_ignored"


@pytest.mark.asyncio
async def test_review_comment_fix_trigger_thread_reply_and_bot_ignore() -> None:
    base_payload: dict[str, object] = {
        "repository": {"full_name": "o/r"},
        "action": "created",
        "pull_request": _pr_summary(),
        "installation": {"id": 77},
    }

    fix_payload = {
        **base_payload,
        "comment": {
            "id": 501,
            "user": {"login": "alice", "type": "User"},
            "body": "Please fix it for me on this branch",
            "path": "src/auth.py",
            "line": 44,
            "in_reply_to_id": 499,
            "commit_id": "a" * 40,
        },
    }
    unconfigured_fix = map_webhook_event(
        "pull_request_review_comment",
        fix_payload,
        expected_repository="o/r",
        has_review_comment_hook=False,
    )
    assert unconfigured_fix.request is None
    assert unconfigured_fix.reason == "review_comment_fix_handler_unconfigured"

    fix_plan = map_webhook_event(
        "pull_request_review_comment",
        fix_payload,
        expected_repository="o/r",
        has_review_comment_hook=True,
    )
    assert fix_plan.request is not None
    assert fix_plan.request.review_comment_event == ReviewCommentWebhookEvent(
        event_name="pull_request_review_comment",
        action="created",
        repository="o/r",
        pr_number=42,
        comment_id=501,
        author_login="alice",
        body="Please fix it for me on this branch",
        path="src/auth.py",
        line=44,
        in_reply_to_id=499,
        commit_id="a" * 40,
        installation_id=77,
    )

    # Plain thread reply without trigger is ignored unless review-comment hook is registered.
    plain_reply = {
        **base_payload,
        "comment": {
            "id": 502,
            "user": {"login": "alice", "type": "User"},
            "body": "This is intentional because we validate upstream.",
            "in_reply_to_id": 499,
        },
    }
    assert (
        map_webhook_event(
            "pull_request_review_comment",
            plain_reply,
            expected_repository="o/r",
            has_review_comment_hook=False,
        ).request
        is None
    )
    hook_plan = map_webhook_event(
        "pull_request_review_comment",
        plain_reply,
        expected_repository="o/r",
        has_review_comment_hook=True,
    )
    assert hook_plan.request is not None

    # Bot comments are always ignored to prevent loops.
    bot_reply = {
        **base_payload,
        "comment": {
            "id": 503,
            "user": {"login": "openrabbit[bot]", "type": "Bot"},
            "body": "/openrabbit review",
        },
    }
    assert (
        map_webhook_event(
            "pull_request_review_comment",
            bot_reply,
            expected_repository="o/r",
        ).reason
        == "review_comment_from_bot_ignored"
    )

    # Dispatch routes to on_review_comment_event hook when registered.
    comment_hook = AsyncMock()
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=AsyncMock(spec=RepositoryHandle),
        handler=AsyncMock(),
        on_review_comment_event=comment_hook,
    )
    prepared = dispatcher.prepare("pull_request_review_comment", plain_reply)
    assert prepared.request is not None
    await dispatcher.dispatch(prepared.request)
    comment_hook.assert_awaited_once_with(prepared.request.review_comment_event)


@pytest.mark.asyncio
async def test_review_thread_resolved_dispatch() -> None:
    thread_hook = AsyncMock()
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=AsyncMock(spec=RepositoryHandle),
        handler=AsyncMock(),
        on_review_thread_event=thread_hook,
    )
    plan = dispatcher.prepare(
        "pull_request_review_thread",
        {
            "repository": {"full_name": "o/r"},
            "action": "resolved",
            "pull_request": _pr_summary(19),
            "thread": {
                "node_id": "PRRT_kwDO12345",
                "comments": [{"id": 10}, {"id": 11}],
            },
            "sender": {"login": "bob"},
            "installation": {"id": 88},
        },
    )
    assert plan.request is not None
    assert plan.request.review_thread_event == ReviewThreadWebhookEvent(
        action="resolved",
        repository="o/r",
        pr_number=19,
        thread_node_id="PRRT_kwDO12345",
        comment_ids=(10, 11),
        resolved_by_login="bob",
        installation_id=88,
    )
    await dispatcher.dispatch(plan.request)
    thread_hook.assert_awaited_once_with(plan.request.review_thread_event)


@pytest.mark.asyncio
async def test_check_run_filters_foreign_app_and_reruns_pr() -> None:
    handle = AsyncMock(spec=RepositoryHandle)
    handle.get_pull_request.return_value = PullRequest.model_validate(_pr_summary(42))
    review_handler = AsyncMock()
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=handle,
        handler=review_handler,
        expected_app_id=777,
    )

    # Foreign app check_run rerequested is ignored.
    foreign = dispatcher.prepare(
        "check_run",
        {
            "repository": {"full_name": "o/r"},
            "action": "rerequested",
            "check_run": {
                "id": 900,
                "name": "Lint",
                "head_sha": "a" * 40,
                "app": {"id": 15368},
                "pull_requests": [{"number": 42}],
            },
        },
    )
    assert foreign.request is None
    assert foreign.reason == "check_run_foreign_app_ignored"

    # Completed check_run from our own app is ignored (no self-loop).
    completed = dispatcher.prepare(
        "check_run",
        {
            "repository": {"full_name": "o/r"},
            "action": "completed",
            "check_run": {
                "id": 901,
                "name": "OpenRabbit - Correctness",
                "head_sha": "a" * 40,
                "app": {"id": 777},
                "pull_requests": [{"number": 42}],
            },
        },
    )
    assert completed.request is None
    assert completed.reason == "check_run_action_completed_ignored"

    # Rerequested check_run from our own app dispatches PR re-review by default.
    own = dispatcher.prepare(
        "check_run",
        {
            "repository": {"full_name": "o/r"},
            "action": "rerequested",
            "check_run": {
                "id": 902,
                "name": "OpenRabbit - Correctness",
                "head_sha": "a" * 40,
                "app": {"id": 777},
                "pull_requests": [{"number": 42}],
            },
        },
    )
    assert own.request is not None
    assert isinstance(own.request.check_run_event, CheckRunWebhookEvent)
    await dispatcher.dispatch(own.request)
    handle.get_pull_request.assert_awaited_once_with(42)
    review_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_installation_and_push_events() -> None:
    inst_hook = AsyncMock()
    push_hook = AsyncMock()
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=AsyncMock(spec=RepositoryHandle),
        handler=AsyncMock(),
        on_installation_event=inst_hook,
        on_push_event=push_hook,
    )

    # Matching installation_repositories.added schedules InstallationWebhookEvent.
    inst_plan = dispatcher.prepare(
        "installation_repositories",
        {
            "action": "added",
            "installation": {
                "id": 333,
                "account": {"login": "o"},
                "repository_selection": "selected",
            },
            "repositories_added": [{"full_name": "o/r"}],
            "repositories_removed": [],
        },
    )
    assert inst_plan.request is not None
    assert inst_plan.request.installation_event == InstallationWebhookEvent(
        event_name="installation_repositories",
        action="added",
        installation_id=333,
        account_login="o",
        repository_selection="selected",
        repositories=(),
        repositories_added=("o/r",),
        repositories_removed=(),
    )
    await dispatcher.dispatch(inst_plan.request)
    inst_hook.assert_awaited_once()

    # Other org installation is cleanly ignored without 400 error.
    other_org = dispatcher.prepare(
        "installation",
        {
            "action": "created",
            "installation": {"id": 334, "account": {"login": "someone-else"}},
            "repositories": [{"full_name": "someone-else/app"}],
        },
    )
    assert other_org.request is None
    assert other_org.reason == "installation_unmatched_owner_ignored"

    # Tag push and deleted branch push are ignored.
    assert (
        dispatcher.prepare(
            "push",
            {
                "repository": {"full_name": "o/r"},
                "ref": "refs/tags/v2.0.0",
                "before": "a" * 40,
                "after": "b" * 40,
            },
        ).reason
        == "push_non_branch_ignored"
    )
    assert (
        dispatcher.prepare(
            "push",
            {
                "repository": {"full_name": "o/r"},
                "ref": "refs/heads/old-branch",
                "before": "a" * 40,
                "after": "0" * 40,
                "deleted": True,
            },
        ).reason
        == "push_branch_deleted_ignored"
    )

    # Branch push extracts deduplicated modified paths and dispatches to hook.
    push_plan = dispatcher.prepare(
        "push",
        {
            "repository": {"full_name": "o/r", "default_branch": "main"},
            "ref": "refs/heads/main",
            "before": "1" * 40,
            "after": "2" * 40,
            "commits": [
                {"id": "2" * 40, "added": ["src/a.py"], "modified": ["src/b.py"], "removed": []},
                {"id": "3" * 40, "added": [], "modified": ["src/a.py"], "removed": ["src/c.py"]},
            ],
            "sender": {"login": "alice"},
            "installation": {"id": 333},
        },
    )
    assert push_plan.request is not None
    assert push_plan.request.push_event == PushWebhookEvent(
        repository="o/r",
        ref="refs/heads/main",
        before_sha="1" * 40,
        after_sha="2" * 40,
        deleted=False,
        default_branch="main",
        commit_shas=("2" * 40, "3" * 40),
        modified_paths=("src/a.py", "src/b.py", "src/c.py"),
        sender_login="alice",
        installation_id=333,
    )
    await dispatcher.dispatch(push_plan.request)
    push_hook.assert_awaited_once()


def test_server_auto_allows_github_app_events_and_keeps_delivery_store_secret_free(
    tmp_path: Path,
) -> None:
    creds_store = GitHubAppCredentialsStore(tmp_path / ".openrabbit" / "github_app.json")
    creds_store.save(
        GitHubAppCredentials(
            app_id=777,
            slug="openrabbit-app",
            name="OpenRabbit App",
            html_url="https://github.com/apps/openrabbit-app",
            owner_login="o",
            client_id="Iv1.777",
            client_secret="sec",
            webhook_secret="app-wh-secret",
            pem="PEM-SECRET",
        )
    )
    push_hook = AsyncMock()
    thread_hook = AsyncMock()
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=AsyncMock(spec=RepositoryHandle),
        handler=AsyncMock(),
        on_push_event=push_hook,
        on_review_thread_event=thread_hook,
    )
    delivery_store = SQLiteDeliveryStateStore(tmp_path / "deliveries.sqlite3")
    app = create_app(
        Settings(
            webhook=WebhookSettings(enabled=True),
            repository=RepositorySettings(target="o/r"),
        ),
        app_credentials_store=creds_store,
        dispatcher=dispatcher,
        delivery_store=delivery_store,
    )
    client = TestClient(app)

    # 1. Push event succeeds with persisted app secret and does not store secret branch names.
    push_body = json.dumps(
        {
            "repository": {"full_name": "o/r"},
            "ref": "refs/heads/secret-customer-branch",
            "before": "1" * 40,
            "after": "2" * 40,
            "commits": [{"id": "2" * 40, "modified": ["src/main.py"]}],
        }
    ).encode("utf-8")
    resp_push = client.post(
        GITHUB_WEBHOOK_PATH,
        content=push_body,
        headers={
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": "deliv-push-1",
            "X-Hub-Signature-256": _sign(push_body, "app-wh-secret"),
            "Content-Type": "application/json",
        },
    )
    assert resp_push.status_code == 202
    assert resp_push.json()["dispatched"] is True
    push_hook.assert_awaited_once()

    # 2. Foreign check_run is ignored using stored_creds.app_id (777 != 15368).
    foreign_check = json.dumps(
        {
            "repository": {"full_name": "o/r"},
            "action": "rerequested",
            "check_run": {
                "id": 88,
                "name": "CI",
                "head_sha": "a" * 40,
                "app": {"id": 15368},
                "pull_requests": [{"number": 42}],
            },
        }
    ).encode("utf-8")
    resp_foreign = client.post(
        GITHUB_WEBHOOK_PATH,
        content=foreign_check,
        headers={
            "X-GitHub-Event": "check_run",
            "X-GitHub-Delivery": "deliv-check-foreign",
            "X-Hub-Signature-256": _sign(foreign_check, "app-wh-secret"),
            "Content-Type": "application/json",
        },
    )
    assert resp_foreign.status_code == 202
    assert resp_foreign.json()["dispatched"] is False
    assert resp_foreign.json()["reason"] == "check_run_foreign_app_ignored"
    rec = delivery_store.get("deliv-check-foreign")
    assert rec is not None
    assert rec.pr_number == 42

    # 3. Verify branch name and secrets never land in SQLite delivery ledger.
    raw_sqlite = delivery_store.path.read_bytes().decode(errors="ignore")
    assert "secret-customer-branch" not in raw_sqlite
    assert "app-wh-secret" not in raw_sqlite
    assert "PEM-SECRET" not in raw_sqlite


def test_malformed_action_characters_rejected() -> None:
    with pytest.raises(WebhookPayloadError, match="invalid action"):
        map_webhook_event(
            "pull_request",
            {
                "repository": {"full_name": "o/r"},
                "action": "opened; drop table",
                "pull_request": _pr_summary(),
            },
            expected_repository="o/r",
        )
