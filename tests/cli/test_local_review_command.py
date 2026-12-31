"""Tests for Pre-PR local CLI review modes (``--local``, ``--staged``, ``--branch``, OP-221)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from agents.models import AgentResult, Finding, Severity
from cli import exit_codes
from cli.commands.review import run_local_review
from cli.commands.review_pipeline import ReviewPipelineResult
from cli.main import app
from configs.schema import AstInstruction
from configs.settings import Settings
from github_.local_diff import LocalDiffMode
from memory.store import SQLitePullRequestMemory
from ranking.ranker import RankedFinding

_RUNNER = CliRunner()


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        shell=False,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


def _init_repo(repo_dir: Path) -> None:
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Bob Dev")
    _git(repo_dir, "config", "user.email", "bob@example.com")
    _git(repo_dir, "config", "commit.gpgsign", "false")
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "service.py").write_text(
        "def fetch_user(user_id: int) -> dict[str, int]:\n    return {'id': user_id}\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", "src/service.py")
    _git(repo_dir, "commit", "-m", "initial service")


def test_run_local_review_skips_llm_on_clean_worktree(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    called = False

    async def _unexpected_runner(*args: Any, **kwargs: Any) -> ReviewPipelineResult:
        nonlocal called
        del args, kwargs
        called = True
        raise AssertionError("agent_runner should not run when no diff hunks exist")

    settings = Settings()
    settings._workspace_root = tmp_path
    settings.memory.enabled = False

    summary = asyncio.run(
        run_local_review(
            settings,
            local_mode=LocalDiffMode.LOCAL,
            workspace=tmp_path,
            agent_runner=_unexpected_runner,
        )
    )
    assert not called
    assert summary["local_review"] is True
    assert summary["target_kind"] == "local"
    assert summary["files_changed"] == 0
    assert summary["findings_count"] == 0
    assert summary["publish_status"] == "local"
    gate = summary["quality_gate_evaluation"]
    assert isinstance(gate, dict)
    assert gate["overall_grade"] == "A"
    assert gate["passed"] is True


def test_run_local_review_applies_offline_ast_rules_exclusions_and_learnings(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ignored.py").write_text("IGNORED = 1\n", encoding="utf-8")
    (tmp_path / "src" / "service.py").write_text(
        "def fetch_user(user_id: int, raw_filter: str) -> dict[str, object]:\n"
        "    return {'id': user_id, 'filter': raw_filter}\n",
        encoding="utf-8",
    )

    memory_db = tmp_path / ".openrabbit" / "state" / "openrabbit.db"
    memory_db.parent.mkdir(parents=True)
    mem_store = SQLitePullRequestMemory(memory_db)
    mem_store.add_learning(
        repo="acme/service",
        instruction="Always validate raw_filter parameters before querying.",
    )

    captured_payloads: list[Any] = []
    captured_histories: list[Any] = []

    async def _fake_runner(
        pr_payload: Any,
        *,
        settings: Settings,
        retrieval_result: Any,
        pr_history: Any,
        quality_results: list[Any],
        env: dict[str, str] | None = None,
    ) -> ReviewPipelineResult:
        del settings, retrieval_result, quality_results, env
        captured_payloads.append(pr_payload)
        captured_histories.append(pr_history)
        finding = Finding(
            file="src/service.py",
            line=1,
            severity=Severity.high,
            category="security",
            title="Unvalidated raw_filter input",
            reason="raw_filter is returned directly without validation.",
            suggestion="Validate raw_filter against an allowlist.",
            confidence=0.92,
        )
        return ReviewPipelineResult(
            agent_results=[
                AgentResult(
                    agent="security", findings=[finding], confidence=0.92, execution_time=0.01
                )
            ],
            ranked_findings=[RankedFinding(finding=finding, score=0.92)],
        )

    async def _empty_context(_payload: Any) -> None:
        return None

    settings = Settings()
    settings._workspace_root = tmp_path
    settings._config_dir = tmp_path / ".openrabbit"
    settings.repository.target = "acme/service"
    settings.review.path_exclude = ["docs/**"]
    settings.review.ast_instructions = [
        AstInstruction(
            path="src/**/*.py",
            symbols=["function"],
            name_pattern="fetch_*",
            instructions="Ensure query filters are sanitized.",
        )
    ]

    summary = asyncio.run(
        run_local_review(
            settings,
            local_mode=LocalDiffMode.LOCAL,
            workspace=tmp_path,
            memory_store=mem_store,
            context_loader=_empty_context,
            agent_runner=_fake_runner,
        )
    )
    assert len(captured_payloads) == 1
    assert len(captured_histories) == 1
    assert captured_histories[0] is not None
    assert len(captured_histories[0].learnings) == 1
    assert summary["ast_instruction_count"] == 1
    assert summary["skipped_paths_count"] == 1
    assert summary["learning_count"] == 1
    assert summary["findings_count"] == 1
    gate = summary["quality_gate_evaluation"]
    assert isinstance(gate, dict)
    assert gate["passed"] is False


def test_cli_review_validates_target_flags_and_runs_zero_config_local_json(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    _init_repo(tmp_path)

    # 1. Missing target flag
    no_target = _RUNNER.invoke(app, ["review", "--workspace", str(tmp_path)])
    assert no_target.exit_code == exit_codes.USER_ERROR
    assert "Specify a review target" in no_target.stderr

    # 2. Conflicting target flags
    both_targets = _RUNNER.invoke(
        app,
        ["review", "--pr", "12", "--local", "--workspace", str(tmp_path)],
    )
    assert both_targets.exit_code == exit_codes.USER_ERROR
    assert "Choose only one review target" in both_targets.stderr

    # 3. Unsafe --branch revision
    bad_branch = _RUNNER.invoke(
        app,
        ["review", "--branch", "main..HEAD", "--workspace", str(tmp_path)],
    )
    assert bad_branch.exit_code == exit_codes.USER_ERROR
    assert "Invalid Git base reference" in bad_branch.stderr

    # 4. Zero-config --local --format json on clean repo (zero network / zero .openrabbit/ needed)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    clean_json = _RUNNER.invoke(
        app,
        ["review", "--local", "--workspace", str(tmp_path), "--format", "json"],
    )
    assert clean_json.exit_code == 0, clean_json.stderr
    parsed = json.loads(clean_json.stdout)
    assert parsed["local_review"] is True
    assert parsed["target_kind"] == "local"
    assert parsed["publish_status"] == "local"
    assert parsed["quality_gate_evaluation"]["overall_grade"] == "A"

    # 5. Text output mode on staged diff with stubbed blocking runner
    def _stub_local_blocking(*args: Any, **kwargs: Any) -> dict[str, object]:
        del args, kwargs
        return {
            "local_review": True,
            "target_kind": "staged",
            "branch": "main",
            "base_ref": "HEAD",
            "repo": "local/demo",
            "number": 0,
            "title": "Staged changes on main",
            "state": "local",
            "head_sha": "abcdef123456",
            "files_changed": 1,
            "binary_files": 0,
            "hunks": 1,
            "commits": 0,
            "dry_run": True,
            "mode": "full",
            "findings": [],
            "confidence_score": {
                "score": 5,
                "display": "5/5",
                "label": "High confidence",
                "merge_risk": "minimal",
            },
            "quality_gate_evaluation": {
                "overall_grade": "A",
                "status": "passed",
                "passed": True,
            },
            "context_loaded": False,
            "publish_status": "local",
            "memory_enabled": False,
        }

    monkeypatch.setattr("cli.main.run_local_review_blocking", _stub_local_blocking)
    text_res = _RUNNER.invoke(
        app,
        ["review", "--staged", "--workspace", str(tmp_path)],
    )
    assert text_res.exit_code == 0, text_res.stderr
    assert "Local review (staged) on local/demo" in text_res.stdout
    assert "Branch:       main (base: HEAD)" in text_res.stdout
    assert "Quality Gate: A (passed)" in text_res.stdout
    assert "Published:    no (local pre-PR review)" in text_res.stdout
