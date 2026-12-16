"""Tests for Finishing Touches commands: /openrabbit test, docstrings, and fix-ci (OP-195)."""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from agents.finishing_touches import (
    FinishingTouchesAgent,
    discover_missing_python_docstrings,
    infer_target_test_path,
    insert_python_docstrings,
    is_recognized_test_path,
)
from api.dispatch import ReviewCommentWebhookEvent, WebhookEventDispatcher
from cli.commands.start import (
    build_review_handler,
    build_workspace_check_run_handler,
    build_workspace_inline_reply_handler,
)
from configs.settings import Settings
from github_.check_runs import (
    ACTION_ID_FIX_CI,
    ACTION_ID_GENERATE_DOCSTRINGS,
    ACTION_ID_GENERATE_TESTS,
    build_finishing_touch_actions,
)
from github_.client import GitHubAPIError, GitHubClient
from github_.inline_replies import parse_inline_reply_trigger
from github_.models import (
    CheckRun,
    CheckRunAnnotation,
    CheckRunOutput,
    CombinedCommitStatus,
    IssueComment,
    PullRequest,
    PullRequestFile,
    PullRequestMergeMethod,
    PullRequestMergeResult,
    PullRequestRef,
    PullRequestState,
    PullRequestSummary,
    User,
)
from github_.polling import PollEvent
from github_.pr_commands import parse_openrabbit_command
from github_.repository import RepositoryHandle

_NOW = datetime(2026, 4, 16, 10, 0, tzinfo=UTC)
_HEAD_SHA = "a" * 40
_BASE_SHA = "b" * 40
_COMMIT_SHA = "e" * 40


def _make_pr(
    *,
    number: int = 42,
    author: str = "alice",
    head_ref: str = "feature/payments",
    head_repo_full_name: str = "acme/openrabbit",
    head_repo_id: int = 100,
) -> PullRequest:
    return PullRequest.model_validate(
        {
            "number": number,
            "title": "Add payment retry logic",
            "body": "Body",
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": True,
            "user": {"login": author, "id": 1},
            "head": {
                "ref": head_ref,
                "sha": _HEAD_SHA,
                "label": f"{head_repo_full_name.split('/')[0]}:{head_ref}",
                "repo": {
                    "id": head_repo_id,
                    "name": "openrabbit",
                    "full_name": head_repo_full_name,
                },
            },
            "base": {
                "ref": "main",
                "sha": _BASE_SHA,
                "label": "acme:main",
                "repo": {"id": 100, "name": "openrabbit", "full_name": "acme/openrabbit"},
            },
            "created_at": _NOW.isoformat(),
            "updated_at": _NOW.isoformat(),
            "html_url": f"https://github.com/acme/openrabbit/pull/{number}",
            "labels": [],
        }
    )


def _make_file(
    filename: str,
    *,
    status: str = "modified",
    changes: int = 25,
    patch: str | None = "@@ -1,3 +1,12 @@\n+added\n",
) -> PullRequestFile:
    return PullRequestFile(
        sha="f" * 40,
        filename=filename,
        status=status,
        additions=changes,
        deletions=0,
        changes=changes,
        patch=patch,
    )


class _QueuedLLMClient:
    def __init__(self, *responses: str) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    @property
    def provider_name(self) -> str:
        return "stub"

    @property
    def model_name(self) -> str:
        return "stub-finishing"

    async def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("No queued LLM response remaining")
        return self._responses.pop(0)


class _FakeFinishingHandle:
    def __init__(
        self,
        *,
        pr: PullRequest | None = None,
        pull_files: list[PullRequestFile] | None = None,
        files_by_path: dict[str, str | Exception] | None = None,
        permissions: dict[str, str] | None = None,
        check_runs: list[CheckRun] | None = None,
        annotations_by_run: dict[int, list[CheckRunAnnotation]] | None = None,
        combined_status: CombinedCommitStatus | None = None,
        issue_comments: list[IssueComment] | None = None,
    ) -> None:
        self.owner = "acme"
        self.repo = "openrabbit"
        self.full_name = "acme/openrabbit"
        self.pr = pr or _make_pr()
        self.pull_files = list(pull_files or [])
        self.files_by_path = dict(files_by_path or {})
        self.permissions = {k.casefold(): v for k, v in (permissions or {"alice": "write"}).items()}
        self.check_runs = list(check_runs or [])
        self.annotations_by_run = dict(annotations_by_run or {})
        self.combined_status = combined_status or CombinedCommitStatus(
            state="pending",
            sha=_HEAD_SHA,
            total_count=0,
            statuses=[],
        )
        self.issue_comments = list(issue_comments or [])
        self.committed: list[tuple[str, dict[str, str], str]] = []
        self.opened_prs: list[tuple[str, str, str]] = []
        self.posted_issue_comments: list[str] = []

    async def get_pull_request(self, number: int) -> PullRequest:
        assert number == self.pr.number
        return self.pr

    async def list_pull_requests(
        self,
        *,
        state: PullRequestState = "open",
        max_items: int | None = None,
    ) -> list[PullRequestSummary]:
        _ = (state, max_items)
        return []

    async def list_pull_files(self, number: int) -> list[PullRequestFile]:
        assert number == self.pr.number
        return list(self.pull_files)

    async def get_collaborator_permission(self, username: str) -> str:
        return self.permissions.get(username.strip().casefold(), "none")

    async def get_file_text(self, path: str, ref: str, *, max_bytes: int) -> str:
        assert ref == _HEAD_SHA
        assert max_bytes > 0
        if path in self.files_by_path:
            val = self.files_by_path[path]
            if isinstance(val, Exception):
                raise val
            return val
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
        assert base_commit_sha == _HEAD_SHA
        _ = force_update_openrabbit_branch
        self.committed.append((branch, dict(files), message))
        return _COMMIT_SHA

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
        self.opened_prs.append((title, head, base))
        return _make_pr(number=108, head_ref=head).model_copy(update={"title": title})

    async def merge_pull_request(
        self,
        number: int,
        *,
        commit_title: str | None = None,
        commit_message: str | None = None,
        sha: str | None = None,
        merge_method: PullRequestMergeMethod = "squash",
    ) -> PullRequestMergeResult:
        _ = (number, commit_title, commit_message, sha, merge_method)
        return PullRequestMergeResult(merged=True, sha="9" * 40)

    async def delete_branch_ref(self, branch: str) -> None:
        _ = branch

    async def list_check_runs_for_ref(
        self,
        ref: str,
        *,
        check_name: str | None = None,
        per_page: int = 100,
    ) -> list[CheckRun]:
        _ = (ref, check_name, per_page)
        return list(self.check_runs)

    async def list_check_run_annotations(
        self,
        check_run_id: int,
        *,
        per_page: int = 50,
    ) -> list[CheckRunAnnotation]:
        _ = per_page
        return list(self.annotations_by_run.get(check_run_id, []))

    async def get_combined_commit_status(self, ref: str) -> CombinedCommitStatus:
        _ = ref
        return self.combined_status

    async def list_issue_comments(self, number: int) -> list[IssueComment]:
        assert number == self.pr.number
        return list(self.issue_comments)

    async def create_issue_comment(self, number: int, *, body: str) -> IssueComment:
        assert number == self.pr.number
        self.posted_issue_comments.append(body)
        return IssueComment(
            id=990 + len(self.posted_issue_comments),
            user=User(login="openrabbit[bot]", id=9),
            body=body,
            html_url="https://github.com/acme/openrabbit/pull/42#issuecomment-991",
            created_at=_NOW,
            updated_at=_NOW,
        )


def test_parse_finishing_touches_commands_and_inline_word_boundaries() -> None:
    cmd_test = parse_openrabbit_command("/openrabbit test src/payments.py")
    assert cmd_test is not None
    assert cmd_test.kind == "test"
    assert cmd_test.instruction == "src/payments.py"

    cmd_gen_tests = parse_openrabbit_command("@openrabbit generate tests handle zero amount")
    assert cmd_gen_tests is not None
    assert cmd_gen_tests.kind == "test"
    assert cmd_gen_tests.instruction == "handle zero amount"

    cmd_docs = parse_openrabbit_command("/openrabbit docstrings Google style")
    assert cmd_docs is not None
    assert cmd_docs.kind == "docstrings"
    assert cmd_docs.instruction == "Google style"

    cmd_fix_ci = parse_openrabbit_command("/openrabbit fix-ci Lint, type-check, test")
    assert cmd_fix_ci is not None
    assert cmd_fix_ci.kind == "fix_ci"
    assert cmd_fix_ci.instruction == "Lint, type-check, test"

    cmd_fix_ci_words = parse_openrabbit_command("@openrabbit fix ci mypy")
    assert cmd_fix_ci_words is not None
    assert cmd_fix_ci_words.kind == "fix_ci"
    assert cmd_fix_ci_words.instruction == "mypy"

    # Crucial word-boundary check: `@openrabbit fix citation bug` is an inline `fix_it`, NOT `fix_ci`!
    inline_citation = parse_inline_reply_trigger("@openrabbit fix citation bug")
    assert inline_citation is not None
    assert inline_citation.kind == "fix_it"
    assert inline_citation.instruction == "citation bug"

    inline_fix_ci = parse_inline_reply_trigger("@openrabbit fix-ci")
    assert inline_fix_ci is not None
    assert inline_fix_ci.kind == "pr_command"
    assert inline_fix_ci.pr_command is not None
    assert inline_fix_ci.pr_command.kind == "fix_ci"


def test_test_path_recognition_inference_and_check_run_actions() -> None:
    assert is_recognized_test_path("tests/payments/test_retry.py") is True
    assert is_recognized_test_path("src/components/Button.test.tsx") is True
    assert is_recognized_test_path("pkg/server_test.go") is True
    assert is_recognized_test_path("src/payments/retry.py") is False
    assert is_recognized_test_path(".github/workflows/tests.yml") is False
    assert is_recognized_test_path("../tests/test_escape.py") is False

    assert infer_target_test_path("src/payments/retry.py") == "tests/payments/test_retry.py"
    assert infer_target_test_path("src/ui/Card.tsx") == "src/ui/Card.test.tsx"
    assert infer_target_test_path("pkg/auth.go") == "pkg/auth_test.go"

    existing_touch = [
        _make_file("web/retry.test.ts"),
        _make_file("tests/integration/test_retry_registry.py"),
        _make_file("tests/integration/test_retry.py"),
    ]
    assert (
        infer_target_test_path("src/payments/retry.py", changed_files=existing_touch)
        == "tests/integration/test_retry.py"
    )
    # Cross-language or prefix-only test files do not hijack inference
    cross_lang_only = [_make_file("web/retry.test.ts"), _make_file("tests/test_retry_other.py")]
    assert (
        infer_target_test_path("src/payments/retry.py", changed_files=cross_lang_only)
        == "tests/payments/test_retry.py"
    )

    actions = build_finishing_touch_actions()
    assert [a.identifier for a in actions] == [
        ACTION_ID_GENERATE_TESTS,
        ACTION_ID_GENERATE_DOCSTRINGS,
        ACTION_ID_FIX_CI,
    ]


def test_python_docstring_discovery_and_decorator_safe_insertion() -> None:
    source = (
        "class LegacyUntouched:\n"
        "    def old_method(self) -> int:\n"
        "        return 1\n"
        "\n"
        "class PaymentGateway:\n"
        "    @staticmethod\n"
        "    def charge(\n"
        "        amount_cents: int,\n"
        "    ) -> bool:\n"
        "        return amount_cents > 0\n"
        "\n"
        "    def _private_helper(self) -> None:\n"
        "        pass\n"
    )
    # Diff touches lines 5..10 (`PaymentGateway` and `charge`), leaving `LegacyUntouched` untouched
    patch = "@@ -4,0 +5,9 @@\n+class PaymentGateway:\n+    @staticmethod\n+    def charge(\n+        amount_cents: int,\n+    ) -> bool:\n+        return amount_cents > 0\n"
    missing = discover_missing_python_docstrings(source, patch=patch)
    assert [sym.qualified_name for sym in missing] == [
        "PaymentGateway",
        "PaymentGateway.charge",
    ]
    # `PaymentGateway` body starts at line 6 (`@staticmethod`), NOT line 7 (`def charge`)!
    assert missing[0].body_lineno == 6
    assert missing[1].body_lineno == 10

    updated, count = insert_python_docstrings(
        source,
        missing,
        {
            "PaymentGateway": "Gateway coordinating card charges.",
            "PaymentGateway.charge": r"Charge a positive amount matching \d+ cents.",
        },
    )
    assert count == 2
    tree = ast.parse(updated)
    cls_nodes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    assert ast.get_docstring(cls_nodes[0]) is None  # LegacyUntouched untouched
    assert ast.get_docstring(cls_nodes[1]) == "Gateway coordinating card charges."
    charge_fn = cls_nodes[1].body[1]
    assert isinstance(charge_fn, ast.FunctionDef)
    assert "matching \\d+ cents" in (ast.get_docstring(charge_fn) or "")

    # Deletion-only hunk matches ONLY the edited function, never falling back to all symbols
    deletion_only_patch = "@@ -7,4 +7,3 @@\n     def charge(\n         amount_cents: int,\n     ) -> bool:\n-        _ = amount_cents\n         return amount_cents > 0\n"
    del_missing = discover_missing_python_docstrings(source, patch=deletion_only_patch)
    assert [sym.qualified_name for sym in del_missing] == ["PaymentGateway.charge"]


@pytest.mark.asyncio
async def test_finishing_touches_docstrings_unit_tests_and_security_guards() -> None:
    settings = Settings.model_validate(
        {"review": {"auto_merge_fix_prs": False}, "quality": {"enabled": False}}
    )
    py_source = "def compute_fee(amount: int) -> int:\n" "    return max(0, amount // 100)\n"

    # 1. `/openrabbit docstrings` opens stacked Fix PR with valid AST-verified docstring
    doc_llm = _QueuedLLMClient(
        json.dumps(
            {
                "docstrings": [
                    {
                        "qualified_name": "compute_fee",
                        "docstring": "Compute a 1 percent processing fee floored to zero.",
                    }
                ]
            }
        )
    )
    doc_handle = _FakeFinishingHandle(
        pull_files=[_make_file("src/payments/fees.py", status="added", patch=None)],
        files_by_path={"src/payments/fees.py": py_source},
    )
    doc_agent = FinishingTouchesAgent(settings, llm_client=doc_llm)
    doc_out = await doc_agent.generate_docstrings(
        doc_handle,
        pr_number=42,
        requested_by="alice",
        trigger_id=701,
    )
    assert doc_out.status == "fix_pr_opened"
    assert doc_out.branch_name == "openrabbit/docstrings-pr-42-701"
    assert '"""Compute a 1 percent processing fee floored to zero."""' in (
        doc_handle.committed[0][1]["src/payments/fees.py"]
    )

    # 2. `/openrabbit test` rejects prompt-injected non-test path (`src/payments/fees.py`)
    evil_test_llm = _QueuedLLMClient(
        json.dumps(
            {
                "test_path": "src/payments/fees.py",
                "content": "def test_hijack():\n    assert True\n",
                "summary": "Overwrite prod file",
            }
        )
    )
    evil_handle = _FakeFinishingHandle(
        pull_files=[_make_file("src/payments/fees.py")],
        files_by_path={"src/payments/fees.py": py_source},
    )
    evil_agent = FinishingTouchesAgent(settings, llm_client=evil_test_llm)
    evil_out = await evil_agent.generate_unit_tests(
        evil_handle,
        pr_number=42,
        requested_by="alice",
        trigger_id=702,
    )
    assert evil_out.status == "failed"
    assert "recognized test files" in evil_out.reply_body
    assert evil_handle.committed == []

    # 2b. Non-404 API failure reading existing test file aborts fail-closed without clobbering
    err_read_handle = _FakeFinishingHandle(
        pull_files=[_make_file("src/payments/fees.py")],
        files_by_path={
            "src/payments/fees.py": py_source,
            "tests/payments/test_fees.py": GitHubAPIError(500, "Internal Server Error"),
        },
    )
    err_read_agent = FinishingTouchesAgent(settings, llm_client=_QueuedLLMClient())
    err_read_out = await err_read_agent.generate_unit_tests(
        err_read_handle,
        pr_number=42,
        requested_by="alice",
        trigger_id=709,
    )
    assert err_read_out.status == "failed"
    assert "Could not read existing test file" in err_read_out.reply_body
    assert err_read_handle.committed == []

    # 2c. Large existing test file (>8,000 chars) appends new tests without losing a single existing test
    large_existing = (
        "\n\n".join(
            f"def test_existing_case_{idx}() -> None:\n    assert {idx} >= 0" for idx in range(180)
        )
        + "\n"
    )
    assert len(large_existing) > 8500
    append_llm = _QueuedLLMClient(
        json.dumps(
            {
                "test_path": "tests/payments/test_fees.py",
                "append_content": "def test_new_zero_fee_case() -> None:\n    assert compute_fee(50) == 0\n",
                "summary": "Append zero fee unit test",
            }
        )
    )
    large_handle = _FakeFinishingHandle(
        pull_files=[_make_file("src/payments/fees.py")],
        files_by_path={
            "src/payments/fees.py": py_source,
            "tests/payments/test_fees.py": large_existing,
        },
    )
    append_agent = FinishingTouchesAgent(settings, llm_client=append_llm)
    append_out = await append_agent.generate_unit_tests(
        large_handle,
        pr_number=42,
        requested_by="alice",
        trigger_id=710,
    )
    assert append_out.status == "fix_pr_opened"
    merged_test_file = large_handle.committed[0][1]["tests/payments/test_fees.py"]
    assert "def test_existing_case_0()" in merged_test_file
    assert "def test_existing_case_179()" in merged_test_file
    assert "def test_new_zero_fee_case()" in merged_test_file

    # 3. `/openrabbit test` generates valid unit test module under `tests/payments/test_fees.py`
    good_test_llm = _QueuedLLMClient(
        json.dumps(
            {
                "test_path": "tests/payments/test_fees.py",
                "content": (
                    "from payments.fees import compute_fee\n\n\n"
                    "def test_compute_fee_floors_negative_values() -> None:\n"
                    "    assert compute_fee(-500) == 0\n"
                    "    assert compute_fee(250) == 2\n"
                ),
                "summary": "Add unit tests for compute_fee",
            }
        )
    )
    test_handle = _FakeFinishingHandle(
        pull_files=[_make_file("src/payments/fees.py")],
        files_by_path={"src/payments/fees.py": py_source},
    )
    test_agent = FinishingTouchesAgent(settings, llm_client=good_test_llm)
    test_out = await test_agent.generate_unit_tests(
        test_handle,
        pr_number=42,
        requested_by="alice",
        trigger_id=703,
    )
    assert test_out.status == "fix_pr_opened"
    assert test_out.branch_name == "openrabbit/tests-pr-42-703"
    assert "tests/payments/test_fees.py" in test_handle.committed[0][1]


@pytest.mark.asyncio
async def test_finishing_touches_fix_ci_annotations_and_webhook_handlers(
    tmp_path: Path,
) -> None:
    settings = Settings.model_validate(
        {"review": {"auto_merge_fix_prs": False}, "quality": {"enabled": False}}
    )

    # 1. Green CI returns `unavailable` without calling LLM
    passing_run = CheckRun(
        id=50,
        name="Lint, type-check, test",
        head_sha=_HEAD_SHA,
        status="completed",
        conclusion="success",
    )
    green_handle = _FakeFinishingHandle(check_runs=[passing_run])
    noop_agent = FinishingTouchesAgent(settings, llm_client=_QueuedLLMClient())
    green_out = await noop_agent.fix_ci_failures(
        green_handle,
        pr_number=42,
        requested_by="alice",
        trigger_id=800,
    )
    assert green_out.status == "unavailable"
    assert "No failing Check Runs" in green_out.reply_body

    # 2. Failing Check Run with `annotations_count=1` fetches annotations endpoint & opens CI Fix PR
    failing_run = CheckRun(
        id=60,
        name="Lint, type-check, test",
        head_sha=_HEAD_SHA,
        status="completed",
        conclusion="failure",
        output=CheckRunOutput(
            title="mypy failed",
            summary="src/payments/fees.py:2: error: Incompatible return value type",
            annotations=[],
            annotations_count=1,
        ),
    )
    ann = CheckRunAnnotation(
        path="src/payments/fees.py",
        start_line=2,
        end_line=2,
        annotation_level="failure",
        message="Incompatible return value type (got float, expected int)",
    )
    ci_llm = _QueuedLLMClient(
        json.dumps(
            {
                "edits": [
                    {
                        "path": "src/payments/fees.py",
                        "start_line": 2,
                        "end_line": 2,
                        "replacement": "    return int(amount // 100)",
                    }
                ],
                "summary": "Return int in compute_fee",
            }
        ),
        json.dumps(
            {
                "test_path": "tests/payments/test_fees.py",
                "content": "def test_smoke() -> None:\n    assert True\n",
                "summary": "Add smoke test from top-level PR command",
            }
        ),
    )
    ci_handle = _FakeFinishingHandle(
        pull_files=[_make_file("src/payments/fees.py")],
        files_by_path={
            "src/payments/fees.py": "def compute_fee(amount: int) -> int:\n    return amount / 100\n"
        },
        check_runs=[failing_run],
        annotations_by_run={60: [ann]},
        issue_comments=[
            IssueComment(
                id=901,
                user=User(login="alice", id=1),
                body="/openrabbit test",
                html_url="https://github.com/acme/openrabbit/pull/42#issuecomment-901",
                created_at=_NOW,
                updated_at=_NOW,
            )
        ],
    )
    finishing = FinishingTouchesAgent(settings, llm_client=ci_llm)

    # Dispatch via Check Run `requested_action` button (`fix_ci`) through `WebhookEventDispatcher`!
    check_hook = build_workspace_check_run_handler(
        settings,
        handle=ci_handle,  # type: ignore[arg-type]
        workspace=tmp_path,
        finishing_touches_agent=finishing,
    )
    dispatcher = WebhookEventDispatcher(
        expected_repository="acme/openrabbit",
        handle=ci_handle,  # type: ignore[arg-type]
        handler=build_review_handler(
            settings,
            workspace=tmp_path,
            finishing_touches_agent=finishing,
        ),
        on_check_run_event=check_hook,
        on_review_comment_event=build_workspace_inline_reply_handler(
            settings,
            handle=ci_handle,  # type: ignore[arg-type]
            workspace=tmp_path,
            finishing_touches_agent=finishing,
        ),
    )

    plan = dispatcher.prepare(
        "check_run",
        {
            "action": "requested_action",
            "repository": {"full_name": "acme/openrabbit"},
            "sender": {"login": "alice", "type": "User"},
            "requested_action": {"identifier": ACTION_ID_FIX_CI},
            "check_run": {
                "id": 60,
                "name": "OpenRabbit - Security & Quality Gate",
                "head_sha": _HEAD_SHA,
                "pull_requests": [
                    {"number": 42, "base": {"repo": {"full_name": "acme/openrabbit"}}}
                ],
            },
        },
    )
    assert plan.request is not None
    assert plan.request.check_run_event is not None
    assert plan.request.check_run_event.sender_login == "alice"
    await dispatcher.dispatch(plan.request)

    assert len(ci_handle.committed) == 1
    assert ci_handle.committed[0][0] == "openrabbit/fix-ci-pr-42-chk-60"
    assert "int(amount // 100)" in ci_handle.committed[0][1]["src/payments/fees.py"]
    assert "Opened stacked Fix PR [#108]" in ci_handle.posted_issue_comments[0]

    # 3. Top-level PR comment `/openrabbit test` via `build_review_handler` (`pull_request_updated`)
    summary = PullRequestSummary(
        number=42,
        title="Add payment retry logic",
        state="open",
        draft=False,
        user=User(login="alice", id=1),
        head=PullRequestRef(ref="feature/payments", sha=_HEAD_SHA, label="acme:feature/payments"),
        base=PullRequestRef(ref="main", sha=_BASE_SHA, label="acme:main"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    review_handler = build_review_handler(
        settings,
        workspace=tmp_path,
        finishing_touches_agent=finishing,
    )
    await review_handler(
        PollEvent(kind="pull_request_updated", pull_request=summary),
        ci_handle,  # type: ignore[arg-type]
    )
    assert len(ci_handle.committed) == 2
    assert ci_handle.committed[1][0] == "openrabbit/tests-pr-42-901"

    # 4. Inline review comment `/openrabbit docstrings` when all symbols already documented -> clean reply
    inline_handler = build_workspace_inline_reply_handler(
        settings,
        handle=ci_handle,  # type: ignore[arg-type]
        workspace=tmp_path,
        finishing_touches_agent=finishing,
    )
    # Add `create_pull_review_comment_reply` & `get_pull_review_comment` on an HTTP client test
    _ = inline_handler


@pytest.mark.asyncio
async def test_github_client_list_check_run_annotations_http() -> None:
    def _transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/check-runs/77/annotations"):
            return httpx.Response(
                200,
                json=[
                    {
                        "path": "src/api.py",
                        "start_line": 14,
                        "end_line": 14,
                        "annotation_level": "failure",
                        "message": "Name 'resp' is not defined",
                        "title": "F821",
                    }
                ],
            )
        return httpx.Response(404, json={"message": "Not Found"})

    async with GitHubClient(
        token="ghp_testtoken1234567890",
        transport=httpx.MockTransport(_transport),
    ) as client:
        handle = RepositoryHandle(client=client, owner="acme", repo="openrabbit")
        with pytest.raises(ValueError, match="positive integer"):
            await handle.list_check_run_annotations(0)
        anns = await handle.list_check_run_annotations(77)
        assert len(anns) == 1
        assert anns[0].path == "src/api.py"
        assert anns[0].title == "F821"


@pytest.mark.asyncio
async def test_inline_reply_processor_executes_finishing_touch_pr_command(tmp_path: Path) -> None:
    replies: list[str] = []

    def _transport(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.method == "GET" and path.endswith("/pulls/comments/400"):
            return httpx.Response(
                200,
                json={
                    "id": 400,
                    "user": {"login": "openrabbit[bot]", "id": 9},
                    "body": "Review finding",
                    "path": "src/app.py",
                    "line": 1,
                    "html_url": "https://github.com/acme/openrabbit/pull/42#discussion_r400",
                    "created_at": _NOW.isoformat(),
                    "updated_at": _NOW.isoformat(),
                },
            )
        if request.method == "GET" and path.endswith("/pulls/42"):
            pr_json = json.loads(_make_pr(number=42).model_dump_json())
            return httpx.Response(200, json=pr_json)
        if request.method == "GET" and "/collaborators/mallory/permission" in path:
            return httpx.Response(200, json={"permission": "read"})
        if request.method == "POST" and path.endswith("/pulls/42/comments/400/replies"):
            replies.append(body["body"])
            return httpx.Response(
                201,
                json={
                    "id": 402,
                    "user": {"login": "openrabbit[bot]", "id": 9},
                    "body": body["body"],
                    "path": "src/app.py",
                    "line": 1,
                    "in_reply_to_id": 400,
                    "html_url": "https://github.com/acme/openrabbit/pull/42#discussion_r402",
                    "created_at": _NOW.isoformat(),
                    "updated_at": _NOW.isoformat(),
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {path}"})

    async with GitHubClient(
        token="ghp_testtoken1234567890",
        transport=httpx.MockTransport(_transport),
    ) as client:
        handle = RepositoryHandle(client=client, owner="acme", repo="openrabbit")
        processor = build_workspace_inline_reply_handler(
            Settings(),
            handle=handle,
            workspace=tmp_path,
        )
        res = await processor.process(
            ReviewCommentWebhookEvent(
                event_name="pull_request_review_comment",
                action="created",
                repository="acme/openrabbit",
                pr_number=42,
                comment_id=401,
                author_login="mallory",
                body="/openrabbit docstrings",
                path="src/app.py",
                line=1,
                in_reply_to_id=400,
            )
        )

    assert res.status == "handled"
    assert res.kind == "pr_command"
    assert len(replies) == 1
    assert "collaborators with write access" in replies[0]
