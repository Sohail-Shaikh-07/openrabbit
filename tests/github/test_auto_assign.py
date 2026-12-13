"""Tests for CODEOWNERS and commit-history Auto-Assign Human Reviewer engine (OP-193)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from cli.commands.start import build_review_handler
from configs.settings import Settings
from github_.auto_assign import (
    MAX_CODEOWNERS_BYTES,
    discover_local_codeowners,
    is_bot_reviewer_login,
    is_eligible_human_reviewer,
    load_repository_codeowners,
    maybe_auto_assign_reviewers,
    parse_codeowners,
    rank_commit_history_reviewers,
    select_codeowners_reviewers,
)
from github_.client import GitHubAPIError, GitHubClient
from github_.models import (
    CommitAuthor,
    CommitInfo,
    Label,
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestRef,
    PullRequestReview,
    PullRequestSummary,
    Team,
    User,
)
from github_.polling import PollEvent
from github_.repository import RepositoryHandle

_NOW = datetime(2026, 4, 15, 12, 0, tzinfo=UTC)


def _make_pr(
    *,
    number: int = 42,
    author: str = "alice",
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    base_ref: str = "main",
    head_repo_full_name: str = "acme/openrabbit",
    head_repo_id: int = 100,
    base_repo_full_name: str = "acme/openrabbit",
    base_repo_id: int = 100,
    requested_users: Sequence[str] = (),
    requested_teams: Sequence[str] = (),
    labels: Sequence[str] = (),
) -> PullRequest:
    payload: dict[str, Any] = {
        "id": 9000 + number,
        "number": number,
        "title": "Add billing reconciliation worker",
        "body": "Implements reconciliation retry policy.",
        "state": state,
        "draft": draft,
        "merged": merged,
        "user": {"login": author, "id": 1},
        "head": {
            "ref": "feature/billing",
            "sha": "a" * 40,
            "label": f"{head_repo_full_name.split('/')[0]}:feature/billing",
            "repo": {"id": head_repo_id, "name": "openrabbit", "full_name": head_repo_full_name},
        },
        "base": {
            "ref": base_ref,
            "sha": "b" * 40,
            "label": f"{base_repo_full_name.split('/')[0]}:{base_ref}",
            "repo": {"id": base_repo_id, "name": "openrabbit", "full_name": base_repo_full_name},
        },
        "created_at": _NOW.isoformat(),
        "updated_at": _NOW.isoformat(),
        "requested_reviewers": [
            {"login": login, "id": idx + 10} for idx, login in enumerate(requested_users)
        ],
        "requested_teams": [
            {"slug": slug, "name": slug, "id": idx + 50} for idx, slug in enumerate(requested_teams)
        ],
        "labels": [
            {"id": idx + 1, "name": name, "color": "ededed"} for idx, name in enumerate(labels)
        ],
    }
    return PullRequest.model_validate(payload)


def _make_file(
    filename: str,
    *,
    changes: int = 20,
    status: str = "modified",
    previous_filename: str | None = None,
) -> PullRequestFile:
    return PullRequestFile(
        sha="c" * 40,
        filename=filename,
        status=status,
        additions=changes,
        deletions=0,
        changes=changes,
        patch="@@ -1 +1 @@\n-old\n+new",
        previous_filename=previous_filename,
    )


def _make_commit(
    sha: str,
    login: str | None,
    *,
    email: str = "dev@example.com",
) -> PullRequestCommit:
    return PullRequestCommit(
        sha=sha,
        commit=CommitInfo(
            message="Update module",
            author=CommitAuthor(name=login or "Unknown", email=email, date=_NOW),
        ),
        author=User(login=login, id=77) if login else None,
    )


class _FakeAutoAssignHandle:
    def __init__(
        self,
        *,
        owner: str = "acme",
        repo: str = "openrabbit",
        pr: PullRequest | None = None,
        files: list[PullRequestFile] | None = None,
        reviews: list[PullRequestReview] | None = None,
        remote_files: dict[str, str | Exception] | None = None,
        commits_by_path: dict[str, list[PullRequestCommit]] | None = None,
        email_to_login: dict[str, str] | None = None,
        reject_reviewers_422: set[str] | None = None,
    ) -> None:
        self.owner = owner
        self.repo = repo
        self.full_name = f"{owner}/{repo}"
        self.pr = pr or _make_pr()
        self.files = files if files is not None else [_make_file("src/billing/worker.py")]
        self.reviews = reviews if reviews is not None else []
        self.remote_files = remote_files or {}
        self.commits_by_path = commits_by_path or {}
        self.email_to_login = {k.casefold(): v for k, v in (email_to_login or {}).items()}
        self.reject_reviewers_422 = {item.casefold() for item in (reject_reviewers_422 or set())}
        self.requested_calls: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    async def search_user_login_by_email(self, email: str) -> str | None:
        return self.email_to_login.get(email.strip().casefold())

    async def get_pull_request(self, number: int) -> PullRequest:
        assert number == self.pr.number
        return self.pr

    async def list_pull_files(self, number: int) -> list[PullRequestFile]:
        assert number == self.pr.number
        return list(self.files)

    async def list_pull_reviews(self, number: int) -> list[PullRequestReview]:
        assert number == self.pr.number
        return list(self.reviews)

    async def get_file_text(self, path: str, ref: str, *, max_bytes: int) -> str:
        assert ref
        assert max_bytes > 0
        if path in self.remote_files:
            val = self.remote_files[path]
            if isinstance(val, Exception):
                raise val
            return val
        raise GitHubAPIError(status_code=404, message="Not Found")

    async def list_repository_commits(
        self,
        *,
        path: str | None = None,
        sha: str | None = None,
        per_page: int = 30,
    ) -> list[PullRequestCommit]:
        assert per_page >= 1
        _ = sha
        return list(self.commits_by_path.get(path or "", []))

    async def request_pull_reviewers(
        self,
        number: int,
        *,
        reviewers: Sequence[str] = (),
        team_reviewers: Sequence[str] = (),
    ) -> PullRequest:
        assert number == self.pr.number
        users_t = tuple(reviewers)
        teams_t = tuple(team_reviewers)
        self.requested_calls.append((users_t, teams_t))
        for item in (*users_t, *teams_t):
            if item.casefold() in self.reject_reviewers_422:
                raise GitHubAPIError(
                    status_code=422,
                    message="Reviews may only be requested from collaborators.",
                )
        return self.pr


def test_parse_codeowners_matches_github_specification() -> None:
    content = "\ufeff" + "\n".join(
        [
            "# Global fallback",
            "* @global-owner",
            "/* @root-only",
            "*.js @js-owner # inline comment",
            "*.go docs@example.com",
            "*.py 12345+py-noreply@users.noreply.github.com",
            "*.rs not_a_valid_owner_token",
            "/src/[ab].txt @range-unsupported",
            "/src/{c,d}.txt @brace-unsupported",
            "/build/logs/ @acme/infra-ops",
            "apps/ @apps-owner",
            "docs/* @docs-direct",
            "docs/guides/** @docs-deep",
            "docs/getting\\ started @space-dir-owner",
            "trailing\\  @trailing-space-owner",
            "literal\\*star.txt @star-owner",
            "\\#secret @escaped-hash-owner",
            "/public/",
        ]
    )
    parsed = parse_codeowners(content)

    assert [(t.kind, t.handle) for t in parsed.owners_for_path("src/core/engine.rb")] == [
        ("user", "global-owner")
    ]
    assert [(t.kind, t.handle) for t in parsed.owners_for_path("cmd/server.go")] == [
        ("email", "docs@example.com")
    ]
    assert [(t.kind, t.handle) for t in parsed.owners_for_path("src/core/engine.py")] == [
        ("user", "py-noreply")
    ]
    # Malformed owner token and unsupported `[ab]` / `{c,d}` patterns are skipped (not resets!)
    assert [t.handle for t in parsed.owners_for_path("src/lib.rs")] == ["global-owner"]
    assert [t.handle for t in parsed.owners_for_path("src/a.txt")] == ["global-owner"]
    assert [t.handle for t in parsed.owners_for_path("src/c.txt")] == ["global-owner"]
    assert [t.handle for t in parsed.owners_for_path("README.md")] == ["root-only"]
    assert [t.handle for t in parsed.owners_for_path("web/app.js")] == ["js-owner"]
    assert [t.handle for t in parsed.owners_for_path("build/logs/error.log")] == ["acme/infra-ops"]
    assert [t.handle for t in parsed.owners_for_path("nested/build/logs/error.log")] == [
        "global-owner"
    ]
    assert [t.handle for t in parsed.owners_for_path("services/apps/api.rb")] == ["apps-owner"]
    # `apps/` directory-only rule must not match a regular file named `apps`
    assert [t.handle for t in parsed.owners_for_path("services/apps")] == ["global-owner"]
    # `docs/*` matches direct children of `docs/` only, not nested subdirectories
    assert [t.handle for t in parsed.owners_for_path("docs/intro.md")] == ["docs-direct"]
    assert [t.handle for t in parsed.owners_for_path("docs/sub/intro.md")] == ["global-owner"]
    assert [t.handle for t in parsed.owners_for_path("docs/guides/a/b.md")] == ["docs-deep"]
    # Escaped space directory without trailing slash still matches nested files
    assert [t.handle for t in parsed.owners_for_path("docs/getting started/setup.md")] == [
        "space-dir-owner"
    ]
    assert [t.handle for t in parsed.owners_for_path("trailing ")] == ["trailing-space-owner"]
    assert [t.handle for t in parsed.owners_for_path("literal*star.txt")] == ["star-owner"]
    assert [t.handle for t in parsed.owners_for_path("literalXstar.txt")] == ["root-only"]
    # Escaped leading `\#` is unsupported by GitHub and must not override earlier rules
    assert [t.handle for t in parsed.owners_for_path("#secret")] == ["root-only"]
    # Zero-owner reset rule clears inherited `*` owner
    assert parsed.owners_for_path("public/index.html") == ()


def test_bot_and_human_reviewer_eligibility_guards() -> None:
    assert is_bot_reviewer_login("dependabot[bot]") is True
    assert is_bot_reviewer_login("openrabbit-ai") is True
    assert is_bot_reviewer_login("macroscopeapp[bot]") is True
    assert is_bot_reviewer_login("github-actions") is True
    assert is_bot_reviewer_login("talbot") is False
    assert is_bot_reviewer_login("robotnik") is False

    assert is_eligible_human_reviewer("talbot", pr_author_login="alice") is True
    assert is_eligible_human_reviewer("@Alice", pr_author_login="alice") is False
    assert is_eligible_human_reviewer("dependabot[bot]", pr_author_login="alice") is False
    assert (
        is_eligible_human_reviewer("bob", pr_author_login="alice", excluded_logins=["@BOB"])
        is False
    )


def test_discover_local_codeowners_priority_and_size_cap(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "CODEOWNERS").write_text("* @docs-owner\n", encoding="utf-8")
    (tmp_path / "CODEOWNERS").write_text("* @root-owner\n", encoding="utf-8")
    found = discover_local_codeowners(tmp_path)
    assert found is not None
    assert found.source_path == "CODEOWNERS"

    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "CODEOWNERS").write_text("* @gh-owner\n", encoding="utf-8")
    found_gh = discover_local_codeowners(tmp_path)
    assert found_gh is not None
    assert found_gh.source_path == ".github/CODEOWNERS"

    # Oversized `.github/CODEOWNERS` is skipped safely in favor of `CODEOWNERS`
    (tmp_path / ".github" / "CODEOWNERS").write_bytes(b"#" * (MAX_CODEOWNERS_BYTES + 10))
    fallback = discover_local_codeowners(tmp_path)
    assert fallback is not None
    assert fallback.source_path == "CODEOWNERS"


@pytest.mark.asyncio
async def test_load_repository_codeowners_does_not_leak_local_workspace_on_authoritative_404(
    tmp_path: Path,
) -> None:
    (tmp_path / "CODEOWNERS").write_text("* @wrong-local-owner\n", encoding="utf-8")
    handle_404 = _FakeAutoAssignHandle(remote_files={})
    loaded = await load_repository_codeowners(
        handle_404,
        base_ref="main",
        workspace_root=tmp_path,
    )
    assert loaded is None

    # Transient API failure (502) may fall back to an explicitly supplied workspace root
    handle_502 = _FakeAutoAssignHandle(
        remote_files={
            ".github/CODEOWNERS": GitHubAPIError(
                status_code=502,
                message="Bad Gateway",
            )
        }
    )
    fallback = await load_repository_codeowners(
        handle_502,
        base_ref="main",
        workspace_root=tmp_path,
    )
    assert fallback is not None
    assert fallback.source_path == "CODEOWNERS"


def test_select_codeowners_reviewers_ranks_files_excludes_author_and_handles_renames() -> None:
    codeowners = parse_codeowners(
        "\n".join(
            [
                "* @alice @bob",
                "/src/payments/ @carol @acme/payments-review @otherorg/foreign-team",
                "/src/legacy/ @dave",
                "/src/unowned/",
            ]
        )
    )
    files = [
        _make_file("src/payments/charge.py", changes=80),
        _make_file("src/payments/refund.py", changes=40),
        _make_file(
            "src/unowned/moved.py",
            changes=15,
            status="renamed",
            previous_filename="src/legacy/moved.py",
        ),
    ]
    users, teams = select_codeowners_reviewers(
        codeowners,
        files,
        pr_author_login="alice",
        repo_owner="acme",
        max_reviewers=3,
    )
    assert users == ("carol", "dave")
    assert teams == ("payments-review",)


@pytest.mark.asyncio
async def test_rank_commit_history_reviewers_and_local_git_noreply_fallback(
    tmp_path: Path,
) -> None:
    files = [
        _make_file("src/billing/worker.py", changes=120),
        _make_file("src/billing/models.py", changes=30),
    ]
    handle = _FakeAutoAssignHandle(
        files=files,
        commits_by_path={
            "src/billing/worker.py": [
                _make_commit("1" * 40, "alice"),
                _make_commit("2" * 40, "dependabot[bot]"),
                _make_commit("3" * 40, "carol"),
                _make_commit("4" * 40, "bob"),
            ],
            "src/billing/models.py": [
                _make_commit("5" * 40, "bob"),
            ],
        },
    )
    ranked = await rank_commit_history_reviewers(
        handle,
        files,
        base_ref="main",
        pr_author_login="alice",
        max_reviewers=2,
    )
    assert set(ranked) == {"bob", "carol"}
    assert len(ranked) == 2

    # Local git log `@users.noreply.github.com` fallback when remote commit author objects are absent
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    target_file = repo_dir / "worker.py"
    target_file.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "worker.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Evelyn",
            "-c",
            "user.email=98765+evelyn-dev@users.noreply.github.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    empty_api_handle = _FakeAutoAssignHandle(
        files=[
            _make_file("--upload-pack=evil", changes=50),
            _make_file("worker.py", changes=20),
        ],
        commits_by_path={},
    )
    local_ranked = await rank_commit_history_reviewers(
        empty_api_handle,
        empty_api_handle.files,
        base_ref="main",
        pr_author_login="alice",
        workspace_root=repo_dir,
    )
    assert local_ranked == ("evelyn-dev",)


@pytest.mark.asyncio
async def test_github_client_commits_and_request_pull_reviewers_http() -> None:
    captured_requests: list[tuple[str, str, str]] = []

    def _transport(request: httpx.Request) -> httpx.Response:
        body_str = request.content.decode("utf-8") if request.content else ""
        captured_requests.append((request.method, str(request.url), body_str))
        if request.method == "GET" and request.url.path.endswith("/commits"):
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "f" * 40,
                        "commit": {
                            "message": "feat: add parser",
                            "author": {
                                "name": "Bob",
                                "email": "bob@example.com",
                                "date": _NOW.isoformat(),
                            },
                        },
                        "author": {"login": "bob", "id": 12},
                    }
                ],
            )
        if request.method == "GET" and request.url.path == "/search/users":
            return httpx.Response(
                200,
                json={"total_count": 1, "items": [{"login": "go-owner", "id": 88}]},
            )
        if request.method == "POST" and request.url.path.endswith("/requested_reviewers"):
            pr_obj = _make_pr(requested_users=["bob"], requested_teams=["core-eng"])
            return httpx.Response(201, json=json.loads(pr_obj.model_dump_json()))
        return httpx.Response(404, json={"message": "Not Found"})

    async with GitHubClient(
        token="ghp_testtoken1234567890",
        transport=httpx.MockTransport(_transport),
    ) as client:
        handle = RepositoryHandle(client=client, owner="acme", repo="openrabbit")
        commits = await handle.list_repository_commits(
            path="src/parser.py",
            sha="main",
            per_page=10,
        )
        assert len(commits) == 1
        assert commits[0].author is not None
        assert commits[0].author.login == "bob"

        with pytest.raises(ValueError, match="at least one user or team"):
            await handle.request_pull_reviewers(42)

        updated_pr = await handle.request_pull_reviewers(
            42,
            reviewers=["@bob", "bob"],
            team_reviewers=["@core-eng"],
        )
        assert [u.login for u in updated_pr.requested_reviewers] == ["bob"]
        assert [t.slug for t in updated_pr.requested_teams] == ["core-eng"]
        assert await handle.search_user_login_by_email("docs@example.com") == "go-owner"

    post_calls = [item for item in captured_requests if item[0] == "POST"]
    assert len(post_calls) == 1
    assert json.loads(post_calls[0][2]) == {
        "reviewers": ["bob"],
        "team_reviewers": ["core-eng"],
    }


@pytest.mark.asyncio
async def test_maybe_auto_assign_reviewers_codeowners_fallback_and_422_retry() -> None:
    settings = Settings.model_validate({"review": {"auto_assign_reviewer": True}})

    # 1. CODEOWNERS match with one stale collaborator returning 422 -> valid user still assigned
    handle = _FakeAutoAssignHandle(
        remote_files={".github/CODEOWNERS": "* @stale-user @carol\n"},
        reject_reviewers_422={"stale-user"},
    )
    res = await maybe_auto_assign_reviewers(
        settings,
        handle=handle,
        pr_number=42,
        event_kind="pull_request_opened",
        pr_action="opened",
    )
    assert res.status == "assigned"
    assert res.source == "codeowners"
    assert res.assigned_users == ("carol",)
    assert res.codeowners_path == ".github/CODEOWNERS"
    assert len(handle.requested_calls) == 3  # batch attempt + 2 individual retries

    # 2. CODEOWNERS only lists PR author -> falls back to commit-history scorer
    fallback_handle = _FakeAutoAssignHandle(
        remote_files={"CODEOWNERS": "* @alice\n"},
        commits_by_path={"src/billing/worker.py": [_make_commit("9" * 40, "diana")]},
    )
    res_fallback = await maybe_auto_assign_reviewers(
        settings,
        handle=fallback_handle,
        pr_number=42,
    )
    assert res_fallback.status == "assigned"
    assert res_fallback.source == "commit_history"
    assert res_fallback.assigned_users == ("diana",)

    # 3. Email CODEOWNERS rule (`*.go docs@example.com`) resolves to GitHub account via search or commits
    email_search_handle = _FakeAutoAssignHandle(
        files=[_make_file("cmd/main.go")],
        remote_files={".github/CODEOWNERS": "* @global-owner\n*.go docs@example.com\n"},
        email_to_login={"docs@example.com": "go-maintainer"},
        commits_by_path={"cmd/main.go": [_make_commit("8" * 40, "unrelated-committer")]},
    )
    res_email_search = await maybe_auto_assign_reviewers(
        settings,
        handle=email_search_handle,
        pr_number=42,
    )
    assert res_email_search.status == "assigned"
    assert res_email_search.source == "codeowners"
    assert res_email_search.assigned_users == ("go-maintainer",)

    email_commit_handle = _FakeAutoAssignHandle(
        files=[_make_file("cmd/main.go")],
        remote_files={".github/CODEOWNERS": "*.go docs@example.com\n"},
        commits_by_path={
            "cmd/main.go": [
                _make_commit("7" * 40, "unrelated-committer", email="other@example.com"),
                _make_commit("6" * 40, "go-author-match", email="docs@example.com"),
            ]
        },
    )
    res_email_commit = await maybe_auto_assign_reviewers(
        settings,
        handle=email_commit_handle,
        pr_number=42,
    )
    assert res_email_commit.status == "assigned"
    assert res_email_commit.source == "codeowners"
    assert res_email_commit.assigned_users == ("go-author-match",)

    # 4. Unresolvable email CODEOWNERS owner falls back to commit-history ranking
    unresolved_email_handle = _FakeAutoAssignHandle(
        files=[_make_file("cmd/main.go")],
        remote_files={".github/CODEOWNERS": "*.go external-list@example.com\n"},
        commits_by_path={
            "cmd/main.go": [
                _make_commit("5" * 40, "unrelated-committer", email="other@example.com"),
            ]
        },
    )
    res_unresolved = await maybe_auto_assign_reviewers(
        settings,
        handle=unresolved_email_handle,
        pr_number=42,
    )
    assert res_unresolved.status == "assigned"
    assert res_unresolved.source == "commit_history"
    assert res_unresolved.assigned_users == ("unrelated-committer",)


@pytest.mark.asyncio
async def test_maybe_auto_assign_reviewers_zero_reviewer_and_governance_guards() -> None:
    base_settings = Settings.model_validate({"review": {"auto_assign_reviewer": True}})

    # Already has a requested human reviewer -> skip
    h_existing_user = _FakeAutoAssignHandle(
        pr=_make_pr(requested_users=["bob"]),
        remote_files={".github/CODEOWNERS": "* @carol\n"},
    )
    r1 = await maybe_auto_assign_reviewers(base_settings, handle=h_existing_user, pr_number=42)
    assert r1.status == "already_has_reviewer"
    assert h_existing_user.requested_calls == []

    # Bot reviewer requested (e.g. Copilot) does NOT block assigning a human reviewer
    h_bot_only = _FakeAutoAssignHandle(
        pr=_make_pr(requested_users=["copilot-pull-request-reviewer[bot]"]),
        remote_files={".github/CODEOWNERS": "* @carol\n"},
    )
    r_bot = await maybe_auto_assign_reviewers(base_settings, handle=h_bot_only, pr_number=42)
    assert r_bot.status == "assigned"
    assert r_bot.assigned_users == ("carol",)

    # Existing human review already submitted -> skip
    existing_review = PullRequestReview(
        id=1,
        user=User(login="dave", id=4),
        body="LGTM",
        state="COMMENTED",
        html_url="https://github.com/acme/openrabbit/pull/42#pullrequestreview-1",
        submitted_at=_NOW,
    )
    h_reviewed = _FakeAutoAssignHandle(
        reviews=[existing_review],
        remote_files={".github/CODEOWNERS": "* @carol\n"},
    )
    r_rev = await maybe_auto_assign_reviewers(base_settings, handle=h_reviewed, pr_number=42)
    assert r_rev.status == "already_has_reviewer"

    # Draft PR skipped when review_draft_prs=False
    h_draft = _FakeAutoAssignHandle(
        pr=_make_pr(draft=True),
        remote_files={".github/CODEOWNERS": "* @carol\n"},
    )
    assert (
        await maybe_auto_assign_reviewers(base_settings, handle=h_draft, pr_number=42)
    ).status == "draft_skipped"

    # Cross-repo fork PR skipped when review_cross_repo_prs=False
    h_fork = _FakeAutoAssignHandle(
        pr=_make_pr(head_repo_full_name="forker/openrabbit", head_repo_id=999),
        remote_files={".github/CODEOWNERS": "* @carol\n"},
    )
    assert (
        await maybe_auto_assign_reviewers(base_settings, handle=h_fork, pr_number=42)
    ).status == "cross_repo_pr_disabled"

    # Dependabot PR skipped when skip_dependabot=True
    h_dep = _FakeAutoAssignHandle(
        pr=_make_pr(author="dependabot[bot]"),
        remote_files={".github/CODEOWNERS": "* @carol\n"},
    )
    res_dep = await maybe_auto_assign_reviewers(base_settings, handle=h_dep, pr_number=42)
    assert res_dep.status == "filtered_out"
    assert res_dep.detail == "skipped_dependabot"

    # Non-opened synchronize event skipped
    h_sync = _FakeAutoAssignHandle(remote_files={".github/CODEOWNERS": "* @carol\n"})
    assert (
        await maybe_auto_assign_reviewers(
            base_settings,
            handle=h_sync,
            pr_number=42,
            event_kind="pull_request_updated",
            pr_action="synchronize",
        )
    ).status == "not_opened_event"


@pytest.mark.asyncio
async def test_build_review_handler_invokes_auto_assign_on_opened_pr() -> None:
    settings = Settings.model_validate({"review": {"auto_assign_reviewer": True}})
    assigned_payloads: list[dict[str, Any]] = []
    reviewed_prs: list[int] = []
    pr_obj = _make_pr(number=55)

    def _transport(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/55"):
            return httpx.Response(200, json=json.loads(pr_obj.model_dump_json()))
        if request.method == "GET" and path.endswith("/pulls/55/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.endswith("/pulls/55/files"):
            return httpx.Response(
                200,
                json=[json.loads(_make_file("src/app.py").model_dump_json())],
            )
        if request.method == "GET" and "/contents/.github/CODEOWNERS" in path:
            import base64

            encoded = base64.b64encode(b"* @reviewer-one\n").decode("ascii")
            return httpx.Response(
                200,
                json={"type": "file", "encoding": "base64", "size": 16, "content": encoded},
            )
        if request.method == "POST" and path.endswith("/pulls/55/requested_reviewers"):
            assigned_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=json.loads(pr_obj.model_dump_json()))
        return httpx.Response(404, json={"message": "Not Found"})

    async def _fake_review_runner(
        effective_settings: Settings,
        *,
        number: int,
        repo: str,
        env: Any,
        dry_run: bool,
        mode: str = "incremental",
    ) -> Any:
        _ = (effective_settings, repo, env, dry_run, mode)
        reviewed_prs.append(number)
        return {"findings_count": 0}

    summary = PullRequestSummary(
        number=55,
        title=pr_obj.title,
        state="open",
        draft=False,
        user=User(login="alice", id=1),
        head=PullRequestRef(ref="feature/x", sha="a" * 40, label="acme:feature/x"),
        base=PullRequestRef(ref="main", sha="b" * 40, label="acme:main"),
        created_at=_NOW,
        updated_at=_NOW,
        labels=[Label(id=1, name="enhancement")],
        requested_reviewers=[],
        requested_teams=[Team(slug="existing", id=1)] if False else [],
    )
    event = PollEvent(
        kind="pull_request_opened",
        pull_request=summary,
        pr_action="opened",
    )

    async with GitHubClient(
        token="ghp_testtoken1234567890",
        transport=httpx.MockTransport(_transport),
    ) as client:
        handle = RepositoryHandle(client=client, owner="acme", repo="openrabbit")
        handler = build_review_handler(settings, env={}, review_runner=_fake_review_runner)
        await handler(event, handle)

    assert assigned_payloads == [{"reviewers": ["reviewer-one"]}]
    assert reviewed_prs == [55]
