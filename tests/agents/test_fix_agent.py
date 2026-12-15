"""Tests for Sandboxed Fix Agent, Fix PR publisher, and green-CI Auto-Merge (OP-194)."""

from __future__ import annotations

import base64
import json
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from agents.fix_agent import (
    SandboxedFixAgent,
    apply_line_range_replacement,
    evaluate_ref_ci_readiness,
    relocate_line_span_if_shifted,
    validate_safe_fix_rel_path,
    verify_files_in_sandbox,
)
from api.dispatch import ReviewCommentWebhookEvent
from cli.commands.start import build_workspace_inline_reply_handler
from configs.schema import PersonalAuthorOverrides, QualitySettings
from configs.settings import Settings
from github_.client import GitHubAPIError, GitHubClient, validate_git_branch_name
from github_.inline_comments import OpenRabbitCommentMeta
from github_.inline_replies import InlineFixRequest
from github_.models import (
    CheckRun,
    CombinedCommitStatus,
    CommitStatusItem,
    PullRequest,
    PullRequestMergeMethod,
    PullRequestMergeResult,
    PullRequestState,
    PullRequestSummary,
)
from github_.repository import RepositoryHandle
from quality.runner import CommandExecution, LocalQualityRunner

_NOW = datetime(2026, 4, 15, 14, 0, tzinfo=UTC)
_HEAD_SHA = "a" * 40
_BASE_SHA = "b" * 40
_OLD_SHA = "c" * 40
_FIX_COMMIT_SHA = "d" * 40


def _make_pr(
    *,
    number: int = 42,
    author: str = "alice",
    state: str = "open",
    merged: bool = False,
    mergeable: bool | None = True,
    head_ref: str = "feature/sql-query",
    head_sha: str = _HEAD_SHA,
    base_ref: str = "main",
    head_repo_full_name: str = "acme/openrabbit",
    head_repo_id: int = 100,
    base_repo_full_name: str = "acme/openrabbit",
    base_repo_id: int = 100,
) -> PullRequest:
    return PullRequest.model_validate(
        {
            "number": number,
            "title": f"PR #{number}",
            "body": "Body",
            "state": state,
            "draft": False,
            "merged": merged,
            "mergeable": mergeable,
            "user": {"login": author, "id": 1},
            "head": {
                "ref": head_ref,
                "sha": head_sha,
                "label": f"{head_repo_full_name.split('/')[0]}:{head_ref}",
                "repo": {
                    "id": head_repo_id,
                    "name": "openrabbit",
                    "full_name": head_repo_full_name,
                },
            },
            "base": {
                "ref": base_ref,
                "sha": _BASE_SHA,
                "label": f"{base_repo_full_name.split('/')[0]}:{base_ref}",
                "repo": {
                    "id": base_repo_id,
                    "name": "openrabbit",
                    "full_name": base_repo_full_name,
                },
            },
            "created_at": _NOW.isoformat(),
            "updated_at": _NOW.isoformat(),
            "html_url": f"https://github.com/{base_repo_full_name}/pull/{number}",
            "labels": [],
        }
    )


class _StubLLMClient:
    def __init__(self, response: str) -> None:
        self._response = response
        self.prompts: list[str] = []

    @property
    def provider_name(self) -> str:
        return "stub"

    @property
    def model_name(self) -> str:
        return "stub-fixer"

    async def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self._response


class _FakeFixHandle:
    def __init__(
        self,
        *,
        target_pr: PullRequest | None = None,
        files_by_ref: dict[tuple[str, str], str] | None = None,
        permissions: dict[str, str | Exception] | None = None,
        check_sequences: list[tuple[list[CheckRun], CombinedCommitStatus]] | None = None,
        merge_result: PullRequestMergeResult | None = None,
    ) -> None:
        self.owner = "acme"
        self.repo = "openrabbit"
        self.full_name = "acme/openrabbit"
        self.target_pr = target_pr or _make_pr()
        self.files_by_ref = files_by_ref or {}
        self.permissions = {k.casefold(): v for k, v in (permissions or {"alice": "write"}).items()}
        self.check_sequences = list(check_sequences or [])
        self.merge_result = merge_result or PullRequestMergeResult(
            merged=True,
            sha="e" * 40,
            message="Pull Request successfully merged",
        )
        self.created_fix_pr: PullRequest | None = None
        self.committed_branches: list[tuple[str, str, dict[str, str], str]] = []
        self.merged_calls: list[tuple[int, str | None, str]] = []
        self.deleted_branches: list[str] = []
        self._poll_idx = 0

    async def get_pull_request(self, number: int) -> PullRequest:
        if self.created_fix_pr is not None and number == self.created_fix_pr.number:
            return self.created_fix_pr
        assert number == self.target_pr.number
        return self.target_pr

    async def list_pull_requests(
        self,
        *,
        state: PullRequestState = "open",
        max_items: int | None = None,
    ) -> list[PullRequestSummary]:
        _ = (state, max_items)
        return [self.created_fix_pr] if self.created_fix_pr is not None else []

    async def get_collaborator_permission(self, username: str) -> str:
        val = self.permissions.get(username.strip().casefold(), "none")
        if isinstance(val, Exception):
            raise val
        return val

    async def get_file_text(self, path: str, ref: str, *, max_bytes: int) -> str:
        assert max_bytes > 0
        key = (path, ref)
        if key in self.files_by_ref:
            return self.files_by_ref[key]
        raise GitHubAPIError(404, "Not Found")

    async def commit_files_to_branch(
        self,
        *,
        branch: str,
        base_commit_sha: str,
        files: Mapping[str, str],
        message: str,
        force_update_openrabbit_branch: bool = False,
    ) -> str:
        _ = force_update_openrabbit_branch
        self.committed_branches.append((branch, base_commit_sha, dict(files), message))
        return _FIX_COMMIT_SHA

    async def create_pull_request(
        self,
        *,
        title: str,
        head: str,
        base: str,
        body: str = "",
        draft: bool = False,
    ) -> PullRequest:
        _ = (body, draft)
        self.created_fix_pr = _make_pr(
            number=99,
            author="openrabbit[bot]",
            head_ref=head,
            head_sha=_FIX_COMMIT_SHA,
            base_ref=base,
        ).model_copy(update={"title": title})
        return self.created_fix_pr

    async def list_check_runs_for_ref(
        self,
        ref: str,
        *,
        check_name: str | None = None,
        per_page: int = 100,
    ) -> list[CheckRun]:
        _ = (ref, check_name, per_page)
        if not self.check_sequences:
            return []
        idx = min(self._poll_idx, len(self.check_sequences) - 1)
        return self.check_sequences[idx][0]

    async def get_combined_commit_status(self, ref: str) -> CombinedCommitStatus:
        if not self.check_sequences:
            return CombinedCommitStatus(state="pending", sha=ref, total_count=0, statuses=[])
        idx = min(self._poll_idx, len(self.check_sequences) - 1)
        self._poll_idx += 1
        return self.check_sequences[idx][1]

    async def merge_pull_request(
        self,
        number: int,
        *,
        commit_title: str | None = None,
        commit_message: str | None = None,
        sha: str | None = None,
        merge_method: PullRequestMergeMethod = "squash",
    ) -> PullRequestMergeResult:
        _ = (commit_title, commit_message)
        self.merged_calls.append((number, sha, merge_method))
        return self.merge_result

    async def delete_branch_ref(self, branch: str) -> None:
        self.deleted_branches.append(branch)


def test_branch_and_path_validation_guards() -> None:
    assert validate_git_branch_name("openrabbit/fix-pr-42-501") == "openrabbit/fix-pr-42-501"
    for invalid_branch in (
        "",
        "refs/heads/main",
        "-bad",
        "bad..branch",
        "bad@{0}",
        "bad.lock",
        "openrabbit/.hidden",
        "openrabbit/space here",
    ):
        with pytest.raises(ValueError):
            validate_git_branch_name(invalid_branch)

    assert validate_safe_fix_rel_path("src/db/queries.py") == ("src/db/queries.py", "")
    assert validate_safe_fix_rel_path("../etc/passwd")[0] is None
    assert validate_safe_fix_rel_path(".git/config") == (None, "protected_git_metadata_path")
    assert validate_safe_fix_rel_path(".github/workflows/ci.yml") == (
        None,
        "protected_workflow_path",
    )
    assert validate_safe_fix_rel_path("C:/secret.txt")[0] is None


def test_apply_line_range_replacement_and_line_shift_relocation() -> None:
    crlf_src = "line1\r\nline2\r\nline3\r\n"
    patched_crlf = apply_line_range_replacement(
        crlf_src,
        start_line=2,
        end_line=2,
        replacement="updated2\n",
        preserve_trailing_blank_line=True,
    )
    assert patched_crlf == "line1\r\nupdated2\r\n\r\nline3\r\n"

    # LLM single trailing newline is trimmed cleanly, while "" deletes the target line
    lf_src = "a = 1\nb = 2\nc = 3\n"
    assert (
        apply_line_range_replacement(lf_src, start_line=2, end_line=2, replacement="b = 20\n")
        == "a = 1\nb = 20\nc = 3\n"
    )
    assert (
        apply_line_range_replacement(lf_src, start_line=2, end_line=2, replacement="")
        == "a = 1\nc = 3\n"
    )

    # Mixed LF/CRLF file preserves untouched line terminators byte-for-byte
    mixed_eol = "first\r\nsecond\nthird\r\n"
    assert (
        apply_line_range_replacement(
            mixed_eol,
            start_line=2,
            end_line=2,
            replacement="SECOND",
        )
        == "first\r\nSECOND\nthird\r\n"
    )

    # Shifted lines between review comment commit and newer head commit
    old_rev = "def run():\n    bad = eval(x)\n    return bad\n"
    shifted_head = "# header1\n# header2\ndef run():\n    bad = eval(x)\n    return bad\n"
    assert relocate_line_span_if_shifted(old_rev, shifted_head, start_line=2, end_line=2) == (4, 4)

    # Same line number now holds an identical common line, while surrounding context moved below
    old_same_pos = "def first():\n    pass\ndef target():\n    return None\n    # marker\n"
    head_same_pos = (
        "# inserted_1\n# inserted_2\ndef first():\n    return None\n"
        "def target():\n    return None\n    # marker\n"
    )
    assert relocate_line_span_if_shifted(old_same_pos, head_same_pos, start_line=4, end_line=4) == (
        6,
        6,
    )

    # Ambiguous duplicate block without unique context returns None (fail-closed)
    ambiguous_head = (
        "def a():\n    bad = eval(x)\n    return bad\n"
        "def b():\n    bad = eval(x)\n    return bad\n"
    )
    assert (
        relocate_line_span_if_shifted(
            "    bad = eval(x)\n", ambiguous_head, start_line=1, end_line=1
        )
        is None
    )


def test_evaluate_ref_ci_readiness_handles_check_runs_statuses_and_reruns() -> None:
    # 0 checks -> fail-closed pending
    empty_status = CombinedCommitStatus(state="pending", sha=_FIX_COMMIT_SHA, total_count=0)
    res_zero = evaluate_ref_ci_readiness([], empty_status)
    assert res_zero.verdict == "pending"
    assert res_zero.reason == "no_checks_reported_yet"

    # Check Runs green + 0 legacy commit statuses (GitHub reports state="pending" when statuses==[]) -> green
    check_fail_old = CheckRun(
        id=10,
        name="Lint, type-check, test",
        head_sha=_FIX_COMMIT_SHA,
        status="completed",
        conclusion="failure",
    )
    check_pass_rerun = CheckRun(
        id=11,
        name="Lint, type-check, test",
        head_sha=_FIX_COMMIT_SHA,
        status="completed",
        conclusion="success",
    )
    check_neutral = CheckRun(
        id=12,
        name="Macroscope - Approvability Check",
        head_sha=_FIX_COMMIT_SHA,
        status="completed",
        conclusion="neutral",
    )
    res_green = evaluate_ref_ci_readiness(
        [check_fail_old, check_pass_rerun, check_neutral], empty_status
    )
    assert res_green.verdict == "green"

    # Any in-progress run blocks green verdict
    check_running = CheckRun(
        id=13,
        name="Docker image",
        head_sha=_FIX_COMMIT_SHA,
        status="in_progress",
        conclusion=None,
    )
    assert (
        evaluate_ref_ci_readiness([check_pass_rerun, check_running], empty_status).verdict
        == "pending"
    )

    # Failing legacy commit status fails overall readiness
    failed_legacy = CombinedCommitStatus(
        state="failure",
        sha=_FIX_COMMIT_SHA,
        total_count=1,
        statuses=[CommitStatusItem(context="ci/circleci", state="failure", id=1)],
    )
    res_failed = evaluate_ref_ci_readiness([check_pass_rerun], failed_legacy)
    assert res_failed.verdict == "failed"
    assert res_failed.failing_checks == ("ci/circleci",)


def test_verify_files_in_sandbox_git_worktree_cleanup_and_quality_diff(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Dev", "-c", "user.email=dev@example.com", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # 1. Invalid Python syntax fails before quality tools run
    bad_syntax = verify_files_in_sandbox(
        original_files={"app.py": "x = 1\n"},
        updated_files={"app.py": "def broken(:\n"},
        head_sha=head_sha,
        workspace_root=repo_dir,
        quality_runner=None,
    )
    assert not bad_syntax.passed
    assert "Python syntax error" in bad_syntax.failure_summary

    # 2. Differential quality runner: pre-existing lint ignored, newly added lint rejected
    def _fake_executor(command: tuple[str, ...], workspace: Path, timeout: int) -> CommandExecution:
        _ = (command, timeout)
        text = (workspace / "app.py").read_text(encoding="utf-8")
        diags: list[dict[str, Any]] = [
            {
                "code": "E501",
                "message": "Pre-existing line length notice",
                "filename": str(workspace / "app.py"),
                "location": {"row": 1, "column": 1},
            }
        ]
        if "BAD_SYMBOL" in text:
            diags.append(
                {
                    "code": "F821",
                    "message": "Undefined name `BAD_SYMBOL`",
                    "filename": str(workspace / "app.py"),
                    "location": {"row": 2, "column": 5},
                }
            )
        if "BREAK_CALLER" in text:
            diags.append(
                {
                    "code": "arg-type",
                    "message": "Incompatible argument in dependent caller",
                    "filename": str(workspace / "caller.py"),
                    "location": {"row": 8, "column": 1},
                }
            )
        return CommandExecution(
            exit_code=1,
            stdout=json.dumps(diags),
            stderr="",
            duration_ms=5.0,
        )

    runner = LocalQualityRunner(
        QualitySettings(enabled=True, auto_detect=False, tools=["ruff"]),
        executor=_fake_executor,
        availability=lambda _tool, _ws: True,
    )

    clean_report = verify_files_in_sandbox(
        original_files={"app.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        updated_files={"app.py": "def add(a: int, b: int) -> int:\n    return int(a + b)\n"},
        head_sha=head_sha,
        workspace_root=repo_dir,
        quality_runner=runner,
    )
    assert clean_report.passed
    assert clean_report.used_git_worktree is True

    regressed_report = verify_files_in_sandbox(
        original_files={"app.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        updated_files={"app.py": "def add(a: int, b: int) -> int:\n    return BAD_SYMBOL\n"},
        head_sha=head_sha,
        workspace_root=repo_dir,
        quality_runner=runner,
    )
    assert not regressed_report.passed
    assert "F821" in regressed_report.failure_summary

    caller_regressed = verify_files_in_sandbox(
        original_files={"app.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        updated_files={"app.py": "def add(a: int, b: int) -> int:\n    return BREAK_CALLER\n"},
        head_sha=head_sha,
        workspace_root=repo_dir,
        quality_runner=runner,
    )
    assert not caller_regressed.passed
    assert "caller.py" in caller_regressed.failure_summary

    # Verify temporary worktree was removed and pruned cleanly
    worktrees = subprocess.run(
        ["git", "worktree", "list"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "openrabbit-fix-sandbox-" not in worktrees


@pytest.mark.asyncio
async def test_github_client_git_data_commit_pr_status_and_merge_endpoints() -> None:
    calls: list[tuple[str, str, Any]] = []
    ref_already_exists = True

    def _transport(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, path, body))

        if request.method == "GET" and path.endswith(f"/git/commits/{_HEAD_SHA}"):
            return httpx.Response(200, json={"sha": _HEAD_SHA, "tree": {"sha": "1" * 40}})
        if request.method == "GET" and path.endswith(f"/git/trees/{'1' * 40}"):
            return httpx.Response(
                200,
                json={
                    "sha": "1" * 40,
                    "truncated": False,
                    "tree": [
                        {
                            "path": "scripts/deploy.sh",
                            "mode": "100755",
                            "type": "blob",
                            "sha": "8" * 40,
                        }
                    ],
                },
            )
        if request.method == "POST" and path.endswith("/git/blobs"):
            decoded = base64.b64decode(body["content"]).decode("utf-8")
            assert "SELECT ? FROM users" in decoded or "#!/usr/bin/env bash" in decoded
            return httpx.Response(201, json={"sha": "2" * 40})
        if request.method == "POST" and path.endswith("/git/trees"):
            by_path = {entry["path"]: entry["mode"] for entry in body["tree"]}
            if "scripts/deploy.sh" in by_path:
                assert by_path["scripts/deploy.sh"] == "100755"
            if "src/db.py" in by_path:
                assert by_path["src/db.py"] == "100644"
            return httpx.Response(201, json={"sha": "3" * 40})
        if request.method == "POST" and path.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": _FIX_COMMIT_SHA})
        if request.method == "POST" and path.endswith("/git/refs"):
            if ref_already_exists:
                return httpx.Response(422, json={"message": "Reference already exists"})
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "PATCH" and "/git/refs/heads/openrabbit/fix-pr-42-7" in path:
            return httpx.Response(200, json={"ref": "refs/heads/openrabbit/fix-pr-42-7"})
        if request.method == "POST" and path.endswith("/pulls"):
            pr_json = json.loads(_make_pr(number=99, head_ref=body["head"]).model_dump_json())
            return httpx.Response(201, json=pr_json)
        if request.method == "GET" and "/collaborators/alice/permission" in path:
            return httpx.Response(200, json={"permission": "write"})
        if request.method == "GET" and path.endswith(f"/commits/{_FIX_COMMIT_SHA}/status"):
            return httpx.Response(
                200,
                json={
                    "state": "success",
                    "sha": _FIX_COMMIT_SHA,
                    "total_count": 1,
                    "statuses": [{"context": "ci/test", "state": "success", "id": 5}],
                },
            )
        if request.method == "PUT" and path.endswith("/pulls/99/merge"):
            return httpx.Response(
                200,
                json={"merged": True, "sha": "9" * 40, "message": "Merged"},
            )
        if request.method == "DELETE" and "/git/refs/heads/openrabbit/fix-pr-42-7" in path:
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "Not Found"})

    async with GitHubClient(
        token="ghp_testtoken1234567890",
        transport=httpx.MockTransport(_transport),
    ) as client:
        handle = RepositoryHandle(client=client, owner="acme", repo="openrabbit")
        assert await handle.get_collaborator_permission("alice") == "write"

        with pytest.raises(ValueError, match="unsafe commit file path"):
            await handle.commit_files_to_branch(
                branch="openrabbit/fix-pr-42-7",
                base_commit_sha=_HEAD_SHA,
                files={".github/workflows/pwn.yml": "name: bad\n"},
                message="bad",
            )

        with pytest.raises(ValueError, match="openrabbit/\\*"):
            await handle.delete_branch_ref("main")

        sha = await handle.commit_files_to_branch(
            branch="openrabbit/fix-pr-42-7",
            base_commit_sha=_HEAD_SHA,
            files={
                "src/db.py": "query = 'SELECT ? FROM users'\n",
                "scripts/deploy.sh": "#!/usr/bin/env bash\nset -euo pipefail\n",
            },
            message="fix: parameterize SQL query",
            force_update_openrabbit_branch=True,
        )
        assert sha == _FIX_COMMIT_SHA

        created_pr = await handle.create_pull_request(
            title="[OpenRabbit Fix] Parameterize SQL",
            head="openrabbit/fix-pr-42-7",
            base="feature/sql-query",
            body="Automated fix",
        )
        assert created_pr.number == 99

        combined = await handle.get_combined_commit_status(_FIX_COMMIT_SHA)
        assert combined.state == "success"

        merged = await handle.merge_pull_request(99, sha=_FIX_COMMIT_SHA, merge_method="squash")
        assert merged.merged is True
        await handle.delete_branch_ref("openrabbit/fix-pr-42-7")


@pytest.mark.asyncio
async def test_sandboxed_fix_agent_suggestion_llm_security_and_automerge() -> None:
    meta = OpenRabbitCommentMeta(
        kind="code_review",
        severity="high",
        category="security",
        file="src/db/queries.py",
        line=2,
        title="Parameterize SQL query",
    )
    base_req = InlineFixRequest(
        repository="acme/openrabbit",
        pr_number=42,
        trigger_comment_id=501,
        thread_root_comment_id=400,
        requested_by="alice",
        path="src/db/queries.py",
        line=2,
        start_line=2,
        commit_id=_OLD_SHA,
        finding_meta=meta,
        parent_comment_body="Use `?` placeholder instead of f-string.",
        extracted_suggestion='    return db.execute("SELECT * FROM users WHERE id = ?", (uid,))',
    )

    # 1. Cross-repo fork PR is rejected fail-closed
    fork_handle = _FakeFixHandle(
        target_pr=_make_pr(head_repo_full_name="forker/openrabbit", head_repo_id=999)
    )
    fork_agent = SandboxedFixAgent(Settings())
    fork_out = await fork_agent.handle_fix_request(base_req, fork_handle)
    assert fork_out.status == "unavailable"
    assert "cross-repository fork" in fork_out.reply_body
    assert fork_handle.committed_branches == []

    # 2. Public read-only commenter is rejected fail-closed
    unauth_handle = _FakeFixHandle(permissions={"mallory": "read"})
    unauth_req = InlineFixRequest(**{**base_req.__dict__, "requested_by": "mallory"})
    unauth_out = await fork_agent.handle_fix_request(unauth_req, unauth_handle)
    assert unauth_out.status == "unavailable"
    assert "collaborators with write access" in unauth_out.reply_body
    assert unauth_handle.committed_branches == []

    # 3. Deterministic suggestion relocated onto shifted head SHA + auto-merged via Personal Override!
    settings_with_personal_automerge = Settings.model_validate(
        {
            "review": {"auto_merge_fix_prs": False},
            "quality": {"enabled": False},
            "workspace": {
                "personal_overrides": {
                    "alice": PersonalAuthorOverrides(auto_merge_fix_prs="on").model_dump()
                }
            },
        }
    )
    pending_run = CheckRun(
        id=1,
        name="Lint, type-check, test",
        head_sha=_FIX_COMMIT_SHA,
        status="in_progress",
        conclusion=None,
    )
    green_run = CheckRun(
        id=1,
        name="Lint, type-check, test",
        head_sha=_FIX_COMMIT_SHA,
        status="completed",
        conclusion="success",
    )
    empty_combined = CombinedCommitStatus(state="pending", sha=_FIX_COMMIT_SHA, total_count=0)

    automerge_handle = _FakeFixHandle(
        files_by_ref={
            (
                "src/db/queries.py",
                _OLD_SHA,
            ): 'def get_user(db, uid):\n    return db.execute(f"SELECT * FROM users WHERE id = {uid}")\n',
            (
                "src/db/queries.py",
                _HEAD_SHA,
            ): '# Added docstring\ndef get_user(db, uid):\n    return db.execute(f"SELECT * FROM users WHERE id = {uid}")\n',
        },
        check_sequences=[
            ([pending_run], empty_combined),
            ([green_run], empty_combined),
        ],
    )
    automerge_agent = SandboxedFixAgent(
        settings_with_personal_automerge,
        auto_merge_poll_interval_seconds=0.01,
        auto_merge_max_wait_seconds=2.0,
    )
    merged_out = await automerge_agent.handle_fix_request(base_req, automerge_handle)
    assert merged_out.status == "applied"
    assert merged_out.branch_name == "openrabbit/fix-pr-42-501"
    assert "auto-merged Fix PR [#99]" in merged_out.reply_body
    assert automerge_handle.committed_branches[0][2]["src/db/queries.py"] == (
        "# Added docstring\n"
        "def get_user(db, uid):\n"
        '    return db.execute("SELECT * FROM users WHERE id = ?", (uid,))\n'
    )
    assert automerge_handle.merged_calls == [(99, _FIX_COMMIT_SHA, "squash")]
    assert automerge_handle.deleted_branches == ["openrabbit/fix-pr-42-501"]

    # 4. LLM surgical patch fallback when no suggestion block exists, and failing CI withholds merge
    llm_stub = _StubLLMClient(
        json.dumps(
            {
                "start_line": 2,
                "end_line": 2,
                "replacement": '    return db.execute("SELECT id FROM users WHERE id = ?", (uid,))',
                "summary": "Use parameterized tuple in get_user",
            }
        )
    )
    failed_run = CheckRun(
        id=2,
        name="Unit tests",
        head_sha=_FIX_COMMIT_SHA,
        status="completed",
        conclusion="failure",
    )
    llm_handle = _FakeFixHandle(
        files_by_ref={
            (
                "src/db/queries.py",
                _HEAD_SHA,
            ): 'def get_user(db, uid):\n    return db.execute(f"SELECT id FROM users WHERE id = {uid}")\n',
        },
        check_sequences=[([failed_run], empty_combined)],
    )
    llm_req = InlineFixRequest(
        **{
            **base_req.__dict__,
            "commit_id": _HEAD_SHA,
            "extracted_suggestion": None,
            "user_instruction": "select only the id column",
        }
    )
    llm_agent = SandboxedFixAgent(
        Settings.model_validate(
            {"review": {"auto_merge_fix_prs": True}, "quality": {"enabled": False}}
        ),
        llm_client=llm_stub,
        auto_merge_poll_interval_seconds=0.01,
        auto_merge_max_wait_seconds=1.0,
    )
    llm_out = await llm_agent.handle_fix_request(llm_req, llm_handle)
    assert llm_out.status == "fix_pr_opened"
    assert "CI checks failed (`Unit tests`)" in llm_out.reply_body
    assert llm_handle.merged_calls == []
    assert len(llm_stub.prompts) == 1
    assert "select only the id column" in llm_stub.prompts[0]


@pytest.mark.asyncio
async def test_workspace_inline_reply_handler_wires_sandboxed_fix_agent_end_to_end(
    tmp_path: Path,
) -> None:
    posted_replies: list[str] = []
    pr_obj = _make_pr(number=15, head_ref="feature/auth")
    root_comment_body = (
        "🟠 **High** `src/auth.py:3`\n\n"
        "Compare tokens in constant time.\n\n"
        "```suggestion\n"
        "    return hmac.compare_digest(a, b)\n"
        "```\n"
        '<!-- openrabbit-meta: {"kind":"code_review","severity":"high","category":"security",'
        '"file":"src/auth.py","line":3,"title":"Use hmac.compare_digest"} -->'
    )

    def _transport(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.method == "GET" and path.endswith("/pulls/comments/300"):
            return httpx.Response(
                200,
                json={
                    "id": 300,
                    "user": {"login": "openrabbit[bot]", "id": 9},
                    "body": root_comment_body,
                    "path": "src/auth.py",
                    "line": 3,
                    "commit_id": _HEAD_SHA,
                    "html_url": "https://github.com/acme/openrabbit/pull/15#discussion_r300",
                    "created_at": _NOW.isoformat(),
                    "updated_at": _NOW.isoformat(),
                },
            )
        if request.method == "GET" and path.endswith("/pulls/15"):
            return httpx.Response(200, json=json.loads(pr_obj.model_dump_json()))
        if request.method == "GET" and "/collaborators/alice/permission" in path:
            return httpx.Response(200, json={"permission": "write"})
        if request.method == "GET" and "/contents/src/auth.py" in path:
            src_bytes = b"import hmac\ndef check(a: str, b: str) -> bool:\n    return a == b\n"
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "size": len(src_bytes),
                    "content": base64.b64encode(src_bytes).decode("ascii"),
                },
            )
        if request.method == "GET" and path.endswith(f"/git/commits/{_HEAD_SHA}"):
            return httpx.Response(200, json={"sha": _HEAD_SHA, "tree": {"sha": "1" * 40}})
        if request.method == "POST" and path.endswith("/git/blobs"):
            return httpx.Response(201, json={"sha": "2" * 40})
        if request.method == "POST" and path.endswith("/git/trees"):
            return httpx.Response(201, json={"sha": "3" * 40})
        if request.method == "POST" and path.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": _FIX_COMMIT_SHA})
        if request.method == "POST" and path.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "POST" and path.endswith("/pulls"):
            fix_pr = _make_pr(number=101, head_ref=body["head"], base_ref=body["base"])
            return httpx.Response(201, json=json.loads(fix_pr.model_dump_json()))
        if request.method == "POST" and path.endswith("/pulls/15/comments/300/replies"):
            posted_replies.append(body["body"])
            return httpx.Response(
                201,
                json={
                    "id": 302,
                    "user": {"login": "openrabbit[bot]", "id": 9},
                    "body": body["body"],
                    "path": "src/auth.py",
                    "line": 2,
                    "in_reply_to_id": 300,
                    "html_url": "https://github.com/acme/openrabbit/pull/15#discussion_r302",
                    "created_at": _NOW.isoformat(),
                    "updated_at": _NOW.isoformat(),
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"})

    settings = Settings.model_validate(
        {"review": {"auto_merge_fix_prs": False}, "quality": {"enabled": False}}
    )
    async with GitHubClient(
        token="ghp_testtoken1234567890",
        transport=httpx.MockTransport(_transport),
    ) as client:
        handle = RepositoryHandle(client=client, owner="acme", repo="openrabbit")
        processor = build_workspace_inline_reply_handler(
            settings,
            handle=handle,
            workspace=tmp_path,
        )
        result = await processor.process(
            ReviewCommentWebhookEvent(
                event_name="pull_request_review_comment",
                action="created",
                repository="acme/openrabbit",
                pr_number=15,
                comment_id=301,
                author_login="alice",
                body="fix it for me",
                path="src/auth.py",
                line=3,
                in_reply_to_id=300,
                commit_id=_HEAD_SHA,
            )
        )

    assert result.status == "handled"
    assert result.kind == "fix_it"
    assert len(posted_replies) == 1
    assert "Opened stacked Fix PR [#101]" in posted_replies[0]
    assert "`feature/auth`" in posted_replies[0]
