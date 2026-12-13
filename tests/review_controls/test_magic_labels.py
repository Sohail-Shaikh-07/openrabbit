"""Unit and integration tests for Magic PR Labels and Always Review Labels (OP-192)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from api import WebhookEventDispatcher, map_webhook_event
from cli.commands.start import build_review_handler
from configs.schema import PollingSettings, ReviewSettings
from configs.settings import Settings
from github_.models import PullRequestSummary
from github_.pr_commands import CommandState, InMemoryCommandStateStore
from github_.repository import RepositoryHandle
from review_controls.magic_labels import (
    apply_magic_label_to_settings,
    is_always_review_label,
    parse_magic_detection_label,
    resolve_magic_and_always_review_labels,
)


def _webhook_pr_dict(
    *,
    number: int = 17,
    author: str = "alice",
    draft: bool = False,
    labels: list[str] | None = None,
    head_repo_full_name: str = "acme/openrabbit",
    base_repo_full_name: str = "acme/openrabbit",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": "Implement payment retries",
        "state": "open",
        "draft": draft,
        "user": {"login": author, "id": 10},
        "head": {
            "ref": "feat/retries",
            "sha": "a" * 40,
            "label": f"{head_repo_full_name.split('/')[0]}:feat/retries",
            "repo": {"full_name": head_repo_full_name, "private": False},
        },
        "base": {
            "ref": "main",
            "sha": "b" * 40,
            "label": f"{base_repo_full_name.split('/')[0]}:main",
            "repo": {"full_name": base_repo_full_name, "private": False},
        },
        "created_at": "2026-12-13T10:00:00Z",
        "updated_at": "2026-12-13T10:05:00Z",
        "labels": [{"name": lbl} for lbl in (labels or [])],
    }


def _labeled_webhook_payload(
    label_name: str,
    *,
    pr_dict: dict[str, Any] | None = None,
    sender_login: str = "alice",
    sender_type: str = "User",
) -> dict[str, Any]:
    pr = pr_dict or _webhook_pr_dict(labels=[label_name])
    return {
        "action": "labeled",
        "label": {"name": label_name},
        "repository": {"full_name": "acme/openrabbit"},
        "sender": {"login": sender_login, "type": sender_type},
        "pull_request": pr,
    }


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("openrabbit-budget", ("budget", "openrabbit")),
        ("OPENRABBIT-BALANCED", ("balanced", "openrabbit")),
        ("  openrabbit-precise ", ("precise", "openrabbit")),
        ("openrabbit-ultra", ("ultra", "openrabbit")),
        ("macroscope-budget", ("budget", "macroscope")),
        ("Macroscope-Balanced", ("balanced", "macroscope")),
        ("macroscope-precise", ("precise", "macroscope")),
        ("macroscope-ultra", ("ultra", "macroscope")),
        ("bug", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_magic_detection_label_and_compat_toggle(
    raw: str | None,
    expected: tuple[str, str] | None,
) -> None:
    assert parse_magic_detection_label(raw) == expected
    if raw and raw.lower().startswith("macroscope-"):
        assert parse_magic_detection_label(raw, include_macroscope_compat=False) is None


def test_magic_label_precedence_tie_breaking_and_immutability(tmp_path: Path) -> None:
    review_cfg = ReviewSettings(
        detection_mode="balanced",
        always_review_labels=["needs-ai-review", "security-audit"],
    )
    assert is_always_review_label("NEEDS-AI-REVIEW", review_cfg.always_review_labels) is True
    assert is_always_review_label("enhancement", review_cfg.always_review_labels) is False

    # 1. Newly added magic label wins even when downgrading from an older higher-tier label
    pr_downgrade = PullRequestSummary.model_validate(
        _webhook_pr_dict(labels=["openrabbit-ultra", "openrabbit-budget"])
    )
    res_added = resolve_magic_and_always_review_labels(
        pr_downgrade,
        review_cfg,
        added_label="openrabbit-budget",
    )
    assert res_added.detection_mode == "budget"
    assert res_added.mode_source == "added_magic_label"
    assert res_added.triggered_by_added_label is True
    assert res_added.trigger_kind == "magic_label"
    assert len(res_added.ambiguous_magic_labels) == 2

    # 2. Without a newly added magic label, `openrabbit-*` beats `macroscope-*`
    pr_mixed_ns = PullRequestSummary.model_validate(
        _webhook_pr_dict(labels=["macroscope-ultra", "openrabbit-budget"])
    )
    res_ns = resolve_magic_and_always_review_labels(pr_mixed_ns, review_cfg)
    assert res_ns.detection_mode == "budget"
    assert res_ns.matched_namespace == "openrabbit"
    assert res_ns.mode_source == "pr_magic_label"

    # 3. Within the same namespace, highest precision wins (`ultra > precise > balanced > budget`)
    pr_same_ns = PullRequestSummary.model_validate(
        _webhook_pr_dict(labels=["openrabbit-budget", "openrabbit-precise"])
    )
    res_tie = resolve_magic_and_always_review_labels(pr_same_ns, review_cfg)
    assert res_tie.detection_mode == "precise"
    assert res_tie.mode_source == "pr_magic_label"

    # 4. Always Review label trigger combines with active magic label on PR (or repo default)
    pr_always_with_magic = PullRequestSummary.model_validate(
        _webhook_pr_dict(labels=["macroscope-ultra", "needs-ai-review"])
    )
    res_always = resolve_magic_and_always_review_labels(
        pr_always_with_magic,
        review_cfg,
        added_label="needs-ai-review",
    )
    assert res_always.triggered_by_added_label is True
    assert res_always.trigger_kind == "always_review_label"
    assert res_always.detection_mode == "ultra"

    # 5. Settings copy preserves identity when unchanged and preserves private paths when changed
    base_settings = Settings(review=review_cfg)
    base_settings._workspace_root = tmp_path
    no_change = resolve_magic_and_always_review_labels(
        PullRequestSummary.model_validate(_webhook_pr_dict(labels=[])),
        review_cfg,
    )
    assert apply_magic_label_to_settings(base_settings, no_change) is base_settings

    changed_settings = apply_magic_label_to_settings(base_settings, res_always)
    assert changed_settings is not base_settings
    assert changed_settings.review.detection_mode == "ultra"
    assert base_settings.review.detection_mode == "balanced"
    assert changed_settings.resolved_workspace_root() == tmp_path.resolve()


@pytest.mark.asyncio
async def test_webhook_labeled_dispatch_triggers_magic_and_always_review_modes() -> None:
    recorded_modes: list[str] = []

    async def _fake_review(settings: Settings, **kwargs: Any) -> dict[str, object]:
        _ = kwargs
        recorded_modes.append(settings.review.detection_mode)
        return {"findings_count": 0, "comments_posted": False}

    settings = Settings(
        review=ReviewSettings(
            detection_mode="balanced",
            correctness_invocation="manual",
            review_draft_prs=False,
            always_review_labels=["always-review"],
        ),
        polling=PollingSettings(review_cooldown_seconds=600),
    )
    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "acme/openrabbit"
    command_store = InMemoryCommandStateStore()
    handler = build_review_handler(
        settings,
        review_runner=_fake_review,
        command_store=command_store,
    )
    dispatcher = WebhookEventDispatcher(
        expected_repository="acme/openrabbit",
        handle=handle,
        handler=handler,
    )

    # 1. Unrelated label on a draft PR in manual mode is skipped without hitting GitHub comments API
    unrelated_plan = dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload(
            "documentation",
            pr_dict=_webhook_pr_dict(draft=True, labels=["documentation"]),
        ),
    )
    assert unrelated_plan.request is not None
    await dispatcher.dispatch(unrelated_plan.request)
    assert recorded_modes == []
    handle.list_issue_comments.assert_not_called()

    # 2. Magic label `openrabbit-ultra` triggers ad-hoc review in `ultra` mode even on a Draft PR in `manual` mode
    ultra_plan = dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload(
            "openrabbit-ultra",
            pr_dict=_webhook_pr_dict(draft=True, labels=["openrabbit-ultra"]),
        ),
    )
    assert ultra_plan.request is not None
    await dispatcher.dispatch(ultra_plan.request)
    assert recorded_modes == ["ultra"]

    # 3. Macroscope compat magic label `macroscope-budget` immediately runs despite 600s cooldown!
    budget_plan = dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload(
            "macroscope-budget",
            pr_dict=_webhook_pr_dict(
                draft=True,
                labels=["openrabbit-ultra", "macroscope-budget"],
            ),
        ),
    )
    assert budget_plan.request is not None
    await dispatcher.dispatch(budget_plan.request)
    assert recorded_modes == ["ultra", "budget"]

    # 4. Always Review label triggers review using repo's default mode (`balanced`) when no magic label is present
    always_plan = dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload(
            "always-review",
            pr_dict=_webhook_pr_dict(draft=True, labels=["always-review"]),
        ),
    )
    assert always_plan.request is not None
    await dispatcher.dispatch(always_plan.request)
    assert recorded_modes == ["ultra", "budget", "balanced"]

    # 5. Normal `synchronize` webhook on a PR carrying `openrabbit-precise` runs in `precise` mode
    sync_plan = dispatcher.prepare(
        "pull_request",
        {
            "action": "synchronize",
            "repository": {"full_name": "acme/openrabbit"},
            "pull_request": _webhook_pr_dict(number=88, labels=["openrabbit-precise"]),
        },
    )
    assert sync_plan.request is not None
    await dispatcher.dispatch(sync_plan.request)
    assert recorded_modes == ["ultra", "budget", "balanced", "precise"]


@pytest.mark.asyncio
async def test_label_triggers_respect_bot_self_guard_skip_authors_cross_repo_off_and_paused() -> (
    None
):
    # 1. OpenRabbit's own bot login applying a label is ignored at webhook mapping (anti-loop)
    self_bot_plan = map_webhook_event(
        "pull_request",
        _labeled_webhook_payload(
            "openrabbit-ultra",
            sender_login="openrabbit[bot]",
            sender_type="Bot",
        ),
        expected_repository="acme/openrabbit",
    )
    assert self_bot_plan.request is None
    assert self_bot_plan.reason == "pull_request_labeled_by_openrabbit_ignored"

    # External GitHub Actions triage bot (`github-actions[bot]`) IS allowed to apply magic labels
    gha_plan = map_webhook_event(
        "pull_request",
        _labeled_webhook_payload(
            "openrabbit-precise",
            sender_login="github-actions[bot]",
            sender_type="Bot",
        ),
        expected_repository="acme/openrabbit",
    )
    assert gha_plan.request is not None

    calls: list[int] = []

    async def _fake_review(settings: Settings, **kwargs: Any) -> dict[str, object]:
        _ = settings
        calls.append(int(kwargs["number"]))
        return {"findings_count": 0}

    strict_settings = Settings(
        review=ReviewSettings(
            skip_authors=["kayvz"],
            review_cross_repo_prs=False,
            always_review_labels=["always-review"],
        )
    )
    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "acme/openrabbit"
    cmd_store = InMemoryCommandStateStore(CommandState().pause(77))
    handler = build_review_handler(
        strict_settings,
        review_runner=_fake_review,
        command_store=cmd_store,
    )
    dispatcher = WebhookEventDispatcher(
        expected_repository="acme/openrabbit",
        handle=handle,
        handler=handler,
    )

    # 2. `skip_authors` blocks both `always-review` and `openrabbit-ultra` label triggers
    for lbl in ("always-review", "openrabbit-ultra"):
        plan = dispatcher.prepare(
            "pull_request",
            _labeled_webhook_payload(
                lbl,
                pr_dict=_webhook_pr_dict(author="Kayvz", labels=[lbl]),
            ),
        )
        assert plan.request is not None
        await dispatcher.dispatch(plan.request)
    assert calls == []

    # 3. Cross-repo fork PR blocked when `review_cross_repo_prs=False`
    fork_plan = dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload(
            "openrabbit-ultra",
            pr_dict=_webhook_pr_dict(
                head_repo_full_name="forker/openrabbit",
                labels=["openrabbit-ultra"],
            ),
        ),
    )
    assert fork_plan.request is not None
    await dispatcher.dispatch(fork_plan.request)
    assert calls == []

    # 4. Paused PR (#77) blocked even on magic label
    paused_plan = dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload(
            "openrabbit-ultra",
            pr_dict=_webhook_pr_dict(number=77, labels=["openrabbit-ultra"]),
        ),
    )
    assert paused_plan.request is not None
    await dispatcher.dispatch(paused_plan.request)
    assert calls == []

    # 5. `correctness_invocation="off"` blocks label triggers
    off_handler = build_review_handler(
        Settings(review=ReviewSettings(correctness_invocation="off")),
        review_runner=_fake_review,
    )
    off_dispatcher = WebhookEventDispatcher(
        expected_repository="acme/openrabbit",
        handle=handle,
        handler=off_handler,
    )
    off_plan = off_dispatcher.prepare(
        "pull_request",
        _labeled_webhook_payload("openrabbit-ultra"),
    )
    assert off_plan.request is not None
    await off_dispatcher.dispatch(off_plan.request)
    assert calls == []
