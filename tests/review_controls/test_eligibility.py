"""Unit and integration tests for PR eligibility, review caps, and file/severity filters (OP-191)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agents.models import Finding, Severity
from configs.hierarchy import resolve_effective_settings
from configs.schema import AstInstruction, PathInstruction, PersonalAuthorOverrides, ReviewSettings
from configs.settings import Settings
from github_.models import (
    Label,
    PullRequestRef,
    PullRequestSummary,
    Repository,
    Review,
    User,
)
from github_.polling import PollingService
from github_.publisher import GitHubPublisher
from github_.state import FileStateStore, InMemoryStateStore, PollState, SeenPullRequest
from ranking.ranker import RankedFinding
from review_controls import apply_review_controls, prepare_review_controls
from review_controls.check_run_agents import (
    evaluate_check_run_agent_scope,
    parse_check_run_agent_markdown,
)
from review_controls.eligibility import (
    apply_repo_defaults_to_check_run_agent,
    evaluate_pr_review_eligibility,
    filter_by_min_comment_severity,
    is_cross_repo_pull_request,
)


def _repo(repo_id: int = 1, full_name: str = "acme/openrabbit") -> Repository:
    return Repository(
        id=repo_id,
        name=full_name.split("/")[1],
        full_name=full_name,
        default_branch="main",
        private=False,
    )


def _pr(
    *,
    number: int = 42,
    author: str = "alice",
    draft: bool = False,
    state: str = "open",
    base_ref: str = "main",
    head_ref: str = "feat/x",
    head_sha: str = "abcdef1234567",
    labels: list[str] | None = None,
    head_repo: Repository | None = None,
    base_repo: Repository | None = None,
    use_default_repos: bool = True,
    head_label: str | None = None,
    base_label: str | None = None,
) -> PullRequestSummary:
    resolved_base_repo = (
        _repo(1, "acme/openrabbit") if (use_default_repos and base_repo is None) else base_repo
    )
    resolved_head_repo = (
        _repo(1, "acme/openrabbit") if (use_default_repos and head_repo is None) else head_repo
    )
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    head_dict: dict[str, object] = {
        "ref": head_ref,
        "sha": head_sha,
        "label": head_label or f"acme:{head_ref}",
    }
    if use_default_repos or head_repo is not None or base_repo is not None:
        head_dict["repo"] = resolved_head_repo
    base_dict: dict[str, object] = {
        "ref": base_ref,
        "sha": "0000000",
        "label": base_label or f"acme:{base_ref}",
    }
    if resolved_base_repo is not None:
        base_dict["repo"] = resolved_base_repo
    return PullRequestSummary(
        number=number,
        title="Add feature",
        state="open" if state == "open" else "closed",
        draft=draft,
        user=User(login=author, id=10),
        head=PullRequestRef.model_validate(head_dict),
        base=PullRequestRef.model_validate(base_dict),
        created_at=now,
        updated_at=now,
        labels=[Label(name=name) for name in (labels or [])],
    )


@dataclass(frozen=True)
class _StubFile:
    path: str
    patch: str | None = None
    source_text: str | None = None
    source_warning: str | None = None
    size_bytes: int | None = None
    is_binary: bool = False
    changes: int = 5


@dataclass
class _StubPayload:
    pull_request: PullRequestSummary
    head_sha: str
    files: list[_StubFile]


def _make_ranked(severity: Severity, title: str, line: int = 10) -> RankedFinding:
    finding = Finding(
        file="src/app.py",
        line=line,
        severity=severity,
        category="bug",
        title=title,
        reason=f"{title} description",
        suggestion="Fix it.",
        confidence=0.91,
    )
    return RankedFinding(finding=finding, score=0.9)


def test_cross_repo_and_deleted_fork_detection_fails_closed() -> None:
    same_pr = _pr()
    assert is_cross_repo_pull_request(same_pr) is False

    fork_pr = _pr(
        head_repo=_repo(2, "contributor/openrabbit"),
        base_repo=_repo(1, "acme/openrabbit"),
        head_label="contributor:feat/x",
    )
    assert is_cross_repo_pull_request(fork_pr) is True

    same_owner_other_repo = _pr(
        head_repo=_repo(3, "acme/openrabbit-fork"),
        base_repo=_repo(1, "acme/openrabbit"),
    )
    assert is_cross_repo_pull_request(same_owner_other_repo) is True

    # Deleted fork: `head.repo` is None while `base.repo` is populated
    deleted_fork = _pr(
        head_repo=None,
        base_repo=_repo(1, "acme/openrabbit"),
        use_default_repos=False,
    )
    assert is_cross_repo_pull_request(deleted_fork) is True

    # Synthetic refs without `repo` fall back to owner label prefix
    synthetic_same = _pr(use_default_repos=False, head_label="acme:feat", base_label="acme:main")
    synthetic_fork = _pr(use_default_repos=False, head_label="bob:feat", base_label="acme:main")
    assert is_cross_repo_pull_request(synthetic_same) is False
    assert is_cross_repo_pull_request(synthetic_fork) is True

    # Disabled cross-repo setting blocks even when Always Review label is present
    settings = ReviewSettings(
        review_cross_repo_prs=False,
        always_review_labels=["always-review"],
    )
    blocked = evaluate_pr_review_eligibility(
        deleted_fork,
        settings,
        trigger="always_review_label",
    )
    assert blocked.correctness_eligible is False
    assert blocked.correctness_reason == "cross_repo_pr_disabled"
    assert blocked.check_run_agents_eligible is False

    # Partial webhook repo payloads (missing id/name/default_branch) validate cleanly
    webhook_pr = PullRequestSummary.model_validate(
        {
            "number": 55,
            "title": "Webhook PR",
            "state": "open",
            "draft": False,
            "user": {"login": "alice", "id": 1},
            "head": {
                "ref": "feat",
                "sha": "1111111",
                "label": "forker:feat",
                "repo": {"full_name": "forker/r", "private": True},
            },
            "base": {
                "ref": "main",
                "sha": "2222222",
                "label": "o:main",
                "repo": {"full_name": "o/r", "private": True},
            },
            "created_at": "2026-12-12T12:00:00Z",
            "updated_at": "2026-12-12T12:00:00Z",
        }
    )
    assert is_cross_repo_pull_request(webhook_pr) is True
    # Private fork metadata is never serialized into `model_dump()`
    assert "repo" not in webhook_pr.head.model_dump()
    assert "repo" not in webhook_pr.base.model_dump()

    allowed = evaluate_pr_review_eligibility(
        fork_pr,
        ReviewSettings(review_cross_repo_prs=True),
    )
    assert allowed.correctness_eligible is True


def test_skip_authors_overrides_personal_settings_and_always_review_labels() -> None:
    base_settings = Settings(
        review=ReviewSettings(
            skip_authors=["my-bot[bot]", "kayvz"],
            always_review_labels=["always-review"],
        )
    )
    resolved = resolve_effective_settings(
        base_settings,
        personal_overrides={"kayvz": PersonalAuthorOverrides(correctness="automatic")},
        author_login="Kayvz",
    )
    pr_with_always_label = _pr(author="Kayvz", labels=["always-review"])

    for blocked_trigger in ("automatic", "ready_for_review", "always_review_label"):
        decision = evaluate_pr_review_eligibility(
            pr_with_always_label,
            resolved.settings.review,
            trigger=blocked_trigger,  # type: ignore[arg-type]
        )
        assert decision.correctness_eligible is False
        assert decision.correctness_reason == "skipped_by_author"

    for manual_trigger in ("manual_mention", "check_run_rerequest"):
        decision = evaluate_pr_review_eligibility(
            pr_with_always_label,
            resolved.settings.review,
            trigger=manual_trigger,  # type: ignore[arg-type]
        )
        assert decision.correctness_eligible is True
        assert decision.counts_toward_automatic_review_cap is False


def test_draft_dependabot_labels_target_branch_and_manual_modes() -> None:
    settings = ReviewSettings(
        review_draft_prs=False,
        skip_dependabot=True,
        skip_labels=["skip-review", "wip"],
        skip_target_branches=["release/*", "legacy/**"],
        always_review_labels=["openrabbit-review"],
    )

    # Draft PR skipped automatically, allowed on `openrabbit-review` label or manual mention
    draft_pr = _pr(draft=True)
    assert (
        evaluate_pr_review_eligibility(draft_pr, settings).correctness_reason
        == "draft_pull_request"
    )
    draft_labeled = _pr(draft=True, labels=["openrabbit-review"])
    assert evaluate_pr_review_eligibility(draft_labeled, settings).correctness_eligible is True

    # Dependabot skipped automatically, allowed with Always Review label
    dep_pr = _pr(author="dependabot[bot]")
    assert (
        evaluate_pr_review_eligibility(dep_pr, settings).correctness_reason == "skipped_dependabot"
    )
    dep_labeled = _pr(author="dependabot[bot]", labels=["openrabbit-review"])
    assert evaluate_pr_review_eligibility(dep_labeled, settings).correctness_eligible is True

    # Skip label blocks automatic runs (even if PR also carries Always Review label on push!),
    # while explicit ad-hoc `trigger="always_review_label"` or `manual_mention` runs
    skip_lbl_pr = _pr(labels=["WIP", "openrabbit-review"])
    assert (
        evaluate_pr_review_eligibility(skip_lbl_pr, settings).correctness_reason
        == "skipped_by_label"
    )
    assert (
        evaluate_pr_review_eligibility(
            skip_lbl_pr,
            settings,
            trigger="always_review_label",
        ).correctness_eligible
        is True
    )

    # Skip target branch glob matching
    rel_pr = _pr(base_ref="release/2026.12")
    assert (
        evaluate_pr_review_eligibility(rel_pr, settings).correctness_reason
        == "skipped_by_target_branch"
    )
    deep_branch_pr = _pr(base_ref="legacy/v1/hotfix")
    assert (
        evaluate_pr_review_eligibility(deep_branch_pr, settings).correctness_reason
        == "skipped_by_target_branch"
    )

    # Manual invocation mode + `automatic_with_files` CRA mode
    manual_cfg = ReviewSettings(
        correctness_invocation="manual",
        check_run_agents_invocation="automatic_with_files",
        always_review_labels=["openrabbit-review"],
    )
    normal_pr = _pr()
    res = evaluate_pr_review_eligibility(normal_pr, manual_cfg, has_check_run_agent_files=False)
    assert res.correctness_reason == "manual_invocation_only"
    assert res.check_run_agents_reason == "no_check_run_agent_files"
    assert (
        evaluate_pr_review_eligibility(
            _pr(labels=["openrabbit-review"]),
            manual_cfg,
            has_check_run_agent_files=True,
        ).any_eligible
        is True
    )


@pytest.mark.asyncio
async def test_max_automatic_reviews_cap_exemptions_and_poll_state_persistence(
    tmp_path: Path,
) -> None:
    settings = ReviewSettings(max_automatic_reviews_per_pr=2)
    pr = _pr(number=99)

    first = evaluate_pr_review_eligibility(pr, settings, automatic_reviews_completed=1)
    assert first.correctness_eligible is True
    assert first.counts_toward_automatic_review_cap is True

    capped = evaluate_pr_review_eligibility(pr, settings, automatic_reviews_completed=2)
    assert capped.correctness_eligible is False
    assert capped.correctness_reason == "max_automatic_reviews_reached"
    assert capped.counts_toward_automatic_review_cap is False

    # Mentioning @openrabbit, re-running checks, ready_for_review, and ad-hoc label are all exempt
    for exempt_trigger in (
        "manual_mention",
        "check_run_rerequest",
        "ready_for_review",
        "always_review_label",
    ):
        exempt = evaluate_pr_review_eligibility(
            pr,
            settings,
            trigger=exempt_trigger,  # type: ignore[arg-type]
            automatic_reviews_completed=5,
        )
        assert exempt.correctness_eligible is True
        assert exempt.counts_toward_automatic_review_cap is False

    # FileStateStore round-trips `automatic_reviews_count` and PollingService preserves it across rounds
    state_file = tmp_path / "state.json"
    file_store = FileStateStore(state_file)
    seeded = PollState.empty().with_pull_request(
        SeenPullRequest(
            number=99,
            updated_at=pr.updated_at.isoformat(),
            head_sha="oldsha1",
            automatic_reviews_count=2,
        )
    )
    file_store.save(seeded)
    reloaded = file_store.load()
    assert reloaded.automatic_reviews_for(99) == 2
    incremented = reloaded.increment_automatic_reviews(99, head_sha="newsha2")
    assert incremented.automatic_reviews_for(99) == 3

    mem_store = InMemoryStateStore(initial=reloaded)
    fake_handle = AsyncMock()
    fake_handle.full_name = "acme/openrabbit"
    fake_handle.list_pull_requests = AsyncMock(return_value=[_pr(number=99, head_sha="newsha2")])
    poller = PollingService(fake_handle, interval_seconds=10.0, store=mem_store)
    events = await poller.run_once()
    assert len(events) == 1
    assert events[0].kind == "commit_pushed"
    assert mem_store.load().automatic_reviews_for(99) == 2


def test_apply_repo_defaults_to_check_run_agent_respects_agent_frontmatter() -> None:
    repo_settings = ReviewSettings(
        skip_authors=["bot-a[bot]"],
        skip_dependabot=True,
        skip_labels=["skip-ci"],
        always_review_labels=["force-review"],
        skip_target_branches=["release/*"],
        review_draft_prs=False,
    )

    inheriting_cra = parse_check_run_agent_markdown(
        "---\nname: Inheriting Check\n---\nCheck SQL.\n",
        relative_id="sql.md",
    )
    bound_inheriting = apply_repo_defaults_to_check_run_agent(inheriting_cra, repo_settings)
    assert "bot-a[bot]" in bound_inheriting.skip_authors
    assert "dependabot[bot]" in bound_inheriting.skip_authors
    assert bound_inheriting.skip_labels == ("skip-ci",)
    assert bound_inheriting.always_review_labels == ("force-review",)
    assert bound_inheriting.skip_target_branches == ("release/*",)
    assert bound_inheriting.review_drafts is False

    custom_cra = parse_check_run_agent_markdown(
        "---\n"
        "name: Release Draft Check\n"
        "skip_authors: [custom-bot]\n"
        "target_branches: [release/*]\n"
        "review_drafts: true\n"
        "---\n"
        "Validate release notes.\n",
        relative_id="release.md",
    )
    bound_custom = apply_repo_defaults_to_check_run_agent(custom_cra, repo_settings)
    assert bound_custom.skip_authors == ("custom-bot",)
    assert bound_custom.skip_target_branches == ()
    assert bound_custom.target_branches == ("release/*",)
    assert bound_custom.review_drafts is True

    release_draft_payload = _StubPayload(
        pull_request=_pr(author="bot-a[bot]", draft=True, base_ref="release/1.0"),
        head_sha="sha1",
        files=[_StubFile(path="CHANGELOG.md")],
    )
    assert evaluate_check_run_agent_scope(bound_inheriting, release_draft_payload).eligible is False
    assert evaluate_check_run_agent_scope(bound_custom, release_draft_payload).eligible is True


@pytest.mark.asyncio
async def test_max_file_size_kb_handles_deletions_and_pass_two_ast_source() -> None:
    settings = ReviewSettings(
        max_file_size_kb=2,
        path_instructions=[PathInstruction(path="src/**/*.py", instructions="Check types.")],
        ast_instructions=[
            AstInstruction(path="src/**/*.py", symbols=["function"], instructions="Check fn.")
        ],
    )

    # Deleting 10 KB of dead code leaving 100 bytes MUST NOT be skipped by a 2 KB limit
    large_deletion_patch = (
        "@@ -1,200 +1,2 @@\n"
        + ("-" + ("x" * 60) + "\n") * 180
        + "+def keep() -> int:\n+    return 1\n"
    )
    # Adding 4 KB of new code MUST be skipped on Pass 1
    large_addition_patch = "@@ -0,0 +1,80 @@\n" + ("+" + ("y" * 60) + "\n") * 80

    payload = _StubPayload(
        pull_request=_pr(),
        head_sha="sha123",
        files=[
            _StubFile(path="src/cleaned.py", patch=large_deletion_patch),
            _StubFile(path="src/added_big.py", patch=large_addition_patch),
            _StubFile(path="src/tiny_patch_huge_file.py", patch="+x = 1\n"),
        ],
    )

    pass_one = apply_review_controls(payload, settings)
    assert [f.path for f in pass_one.filtered_payload.files] == [
        "src/cleaned.py",
        "src/tiny_patch_huge_file.py",
    ]
    assert [s.path for s in pass_one.skipped_paths] == ["src/added_big.py"]
    assert pass_one.skipped_paths[0].reason == "max_file_size_kb"

    async def _loader(path: str, ref: str, *, max_bytes: int) -> str:
        _ = ref, max_bytes
        if path == "src/tiny_patch_huge_file.py":
            return "def big():\n    pass\n" + ("# " + ("z" * 80) + "\n") * 60
        return "def keep() -> int:\n    return 1\n"

    pass_two = await prepare_review_controls(payload, settings, source_loader=_loader)
    assert [f.path for f in pass_two.filtered_payload.files] == ["src/cleaned.py"]
    assert {(s.path, s.reason) for s in pass_two.skipped_paths} == {
        ("src/added_big.py", "max_file_size_kb"),
        ("src/tiny_patch_huge_file.py", "max_file_size_kb"),
    }

    # Even with NO `ast_instructions`, non-AST files (`.json`), and `max_files=1`,
    # an oversized file (`data/huge.json`) excluded after head-size measurement must NOT
    # consume the `max_files=1` budget slot ahead of `data/small.json`.
    no_ast_settings = ReviewSettings(max_file_size_kb=50, max_files=1)
    multi_mb_payload = _StubPayload(
        pull_request=_pr(),
        head_sha="sha456",
        files=[
            _StubFile(path="data/huge.json", patch='+"k": 1\n'),
            _StubFile(path="data/small.json", patch='+"ok": true\n'),
        ],
    )

    async def _github_like_loader(path: str, ref: str, *, max_bytes: int) -> str:
        _ = ref
        if path == "data/huge.json":
            from github_.client import GitHubFileTooLargeError

            assert max_bytes == 50 * 1024
            raise GitHubFileTooLargeError(actual_size=5 * 1024 * 1024, max_bytes=max_bytes)
        return '{"ok": true}\n'

    no_ast_res = await prepare_review_controls(
        multi_mb_payload,
        no_ast_settings,
        source_loader=_github_like_loader,
    )
    assert [f.path for f in no_ast_res.filtered_payload.files] == ["data/small.json"]
    assert [(s.path, s.reason) for s in no_ast_res.skipped_paths] == [
        ("data/huge.json", "max_file_size_kb")
    ]

    # Unexpected network/loader errors during size check emit a ReviewControlWarning
    async def _broken_loader(path: str, ref: str, *, max_bytes: int) -> str:
        _ = path, ref, max_bytes
        raise RuntimeError("transient network failure")

    warned_res = await prepare_review_controls(
        _StubPayload(
            pull_request=_pr(),
            head_sha="sha789",
            files=[_StubFile(path="data/small.json", patch='+"ok": true\n')],
        ),
        ReviewSettings(max_file_size_kb=50),
        source_loader=_broken_loader,
    )
    assert [(w.path, w.reason) for w in warned_res.warnings] == [
        ("data/small.json", "RuntimeError")
    ]

    # Hard suite gates (`max_automatic_reviews_per_pr`) prevent `allow_per_agent_filter_override`
    # even when an overridable filter (`skip_labels`) also matched
    exhausted_cap_with_wip = evaluate_pr_review_eligibility(
        _pr(labels=["wip"]),
        ReviewSettings(
            check_run_agents_invocation="always",
            skip_labels=["wip"],
            max_automatic_reviews_per_pr=1,
        ),
        automatic_reviews_completed=1,
    )
    assert exhausted_cap_with_wip.allow_per_agent_filter_override is False

    # Invalid UTF-8 bytes under `max_file_size_kb` (1024 raw 0xff bytes == 1 KiB, which expand to
    # 3 KiB of U+FFFD replacement bytes when decoded) must be measured by raw repository byte size
    import base64

    import httpx

    from github_.client import GitHubClient

    raw_non_utf8 = b"\xff" * 900  # < 1 KiB raw, but 2700 UTF-8 bytes after U+FFFD replacement
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "type": "file",
                "encoding": "base64",
                "size": len(raw_non_utf8),
                "content": base64.b64encode(raw_non_utf8).decode("ascii"),
            },
        )
    )
    async with GitHubClient(token="ghs_test", transport=transport) as gh_client:
        latin_res = await prepare_review_controls(
            _StubPayload(
                pull_request=_pr(),
                head_sha="sha999",
                files=[_StubFile(path="src/legacy_latin1.py", patch="+x = 1\n")],
            ),
            ReviewSettings(
                max_file_size_kb=1,
                ast_instructions=[
                    AstInstruction(
                        path="src/**/*.py",
                        symbols=["function"],
                        instructions="Check fn.",
                    )
                ],
            ),
            source_loader=lambda p, r, *, max_bytes: gh_client.get_file_text(
                "acme", "openrabbit", p, r, max_bytes=max_bytes
            ),
        )
    assert [f.path for f in latin_res.filtered_payload.files] == ["src/legacy_latin1.py"]
    assert latin_res.skipped_paths == []


@pytest.mark.asyncio
async def test_min_comment_severity_filtering_and_publisher_gate() -> None:
    findings = [
        _make_ranked(Severity.low, "Minor nit", line=1),
        _make_ranked(Severity.medium, "Edge case", line=2),
        _make_ranked(Severity.high, "Null dereference", line=3),
        _make_ranked(Severity.critical, "SQL injection", line=4),
    ]
    assert len(filter_by_min_comment_severity(findings, "off")) == 4
    assert [r.finding.severity.name for r in filter_by_min_comment_severity(findings, "high")] == [
        "high",
        "critical",
    ]

    mock_client = AsyncMock()
    mock_client.create_review = AsyncMock(
        return_value=Review(id=7, state="COMMENTED", html_url="https://example.test/r/7")
    )
    publisher = GitHubPublisher(owner="acme", repo="openrabbit", client=mock_client)

    # When all findings are below threshold, no GitHub review is posted
    await publisher.publish(
        pr_number=42,
        ranked=findings[:2],
        head_sha="sha1",
        min_comment_severity="high",
    )
    mock_client.create_review.assert_not_called()

    # High and critical findings are posted when `min_comment_severity="high"`
    await publisher.publish(
        pr_number=42,
        ranked=findings,
        head_sha="sha1",
        min_comment_severity="high",
    )
    mock_client.create_review.assert_called_once()
    call_kwargs = mock_client.create_review.call_args.kwargs
    assert len(call_kwargs["comments"]) == 2
    assert "Minor nit" not in call_kwargs["body"]
    assert "SQL injection" in call_kwargs["body"]
