"""Tests for CLI ``--agent`` coding-agent handoff mode (OP-222)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from cli import exit_codes
from cli.commands.agent_handoff import (
    AgentGateMode,
    AgentMinSeverity,
    build_agent_handoff_report,
    should_fail_agent_gate,
)
from cli.main import app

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


def _sample_action_summary(*, raw_secret: str) -> dict[str, object]:
    return {
        "local_review": True,
        "target_kind": "branch",
        "branch": "feature/auth",
        "base_ref": "main",
        "repo": "acme/auth",
        "number": 0,
        "head_sha": "123456abcdef",
        "budget_skipped": False,
        "confidence_score": {
            "score": 2,
            "display": "2/5",
            "label": "Low confidence",
            "merge_risk": "high",
        },
        "quality_gate_evaluation": {
            "overall_grade": "D",
            "passed": False,
            "status": "failed",
            "conditions": [
                {
                    "metric": "min_security_grade",
                    "expected": ">= B",
                    "actual": "D",
                    "passed": False,
                    "message": "Security grade D is below required B.",
                },
                {
                    "metric": "min_duplication_grade",
                    "expected": ">= C",
                    "actual": "A",
                    "passed": True,
                    "message": "Duplication grade A meets C.",
                },
            ],
        },
        "findings": [
            {
                "file": "src/style.py",
                "line": 8,
                "severity": "low",
                "category": "style",
                "title": "Minor naming nit",
                "reason": "Helper variable name could be clearer.",
                "suggestion": "Rename tmp to token_count.",
                "confidence": 0.72,
            },
            {
                "file": "src/auth.py",
                "line": 24,
                "severity": "critical",
                "category": "security",
                "title": "[SEC001] Hardcoded GitHub token",
                "reason": f"Found inline credential {raw_secret} in source.",
                "suggestion": f"Remove {raw_secret} and read GITHUB_TOKEN from env.",
                "confidence": 0.99,
            },
        ],
        "quality_gates": [
            {
                "tool": "ruff",
                "status": "failed",
                "summary": "1 lint violation",
                "diagnostics": [
                    {
                        "severity": "error",
                        "file": "src/auth.py",
                        "line": 3,
                        "code": "F401",
                        "message": "os imported but unused",
                    }
                ],
            }
        ],
    }


def test_build_agent_handoff_report_sorts_redacts_secrets_and_evaluates_gates() -> None:
    # Runtime-assembled fake GitHub token so push protection never trips
    fake_gh_token = "ghp_" + ("A1b2C3d4E5f6" * 3)
    summary = _sample_action_summary(raw_secret=fake_gh_token)

    report = build_agent_handoff_report(
        summary,
        fail_on=AgentGateMode.QUALITY_GATE,
    )
    assert report.status == "action_required"
    assert report.should_continue_loop is True
    assert report.total_tasks == 2
    assert report.blocking_tasks == 1
    assert report.tasks[0].task_id == "OR-FIX-001"
    assert report.tasks[0].severity == "critical"
    assert report.tasks[0].rule_id == "SEC001"
    assert report.tasks[0].blocking is True
    assert report.tasks[1].task_id == "OR-FIX-002"
    assert report.tasks[1].severity == "low"
    assert len(report.tool_failures) == 1
    assert report.tool_failures[0].tool == "ruff"
    assert report.tool_failures[0].code == "F401"
    assert len(report.failed_gate_conditions) == 1

    # Verify raw secret is never leaked into tasks, AI prompts, or combined prompt
    serialized = json.dumps(report.as_dict())
    assert fake_gh_token not in serialized
    assert fake_gh_token not in report.combined_prompt
    assert "openrabbit review --branch main --agent --fail-on quality-gate" in (
        report.verification_command
    )

    assert should_fail_agent_gate(report, fail_on=AgentGateMode.NONE) is False
    assert should_fail_agent_gate(report, fail_on=AgentGateMode.QUALITY_GATE) is True
    assert should_fail_agent_gate(report, fail_on=AgentGateMode.FINDINGS) is True

    # Filter to high+ only
    high_only = build_agent_handoff_report(
        summary,
        min_severity=AgentMinSeverity.HIGH,
    )
    assert high_only.total_tasks == 1
    assert high_only.tasks[0].severity == "critical"


def test_build_agent_handoff_report_clean_and_budget_skipped_states() -> None:
    clean_summary: dict[str, object] = {
        "local_review": True,
        "target_kind": "local",
        "repo": "acme/clean",
        "number": 0,
        "branch": "main",
        "base_ref": "HEAD",
        "head_sha": "abcdef123456",
        "findings": [],
        "quality_gate_evaluation": {"overall_grade": "A", "passed": True, "status": "passed"},
        "confidence_score": {"display": "5/5", "merge_risk": "minimal"},
    }
    clean_report = build_agent_handoff_report(clean_summary)
    assert clean_report.status == "clean"
    assert clean_report.should_continue_loop is False
    assert "Ready to ship." in clean_report.combined_prompt
    assert should_fail_agent_gate(clean_report, fail_on=AgentGateMode.QUALITY_GATE) is False
    assert should_fail_agent_gate(clean_report, fail_on=AgentGateMode.FINDINGS) is False

    budget_summary = dict(clean_summary)
    budget_summary["budget_skipped"] = True
    budget_summary["budget_skip_reason"] = "Estimated 90000 tokens exceeds limit 50000."
    budget_report = build_agent_handoff_report(budget_summary)
    assert budget_report.status == "budget_skipped"
    assert budget_report.should_continue_loop is False
    assert "Estimated 90000 tokens" in budget_report.combined_prompt


def test_cli_review_agent_mode_text_json_dry_run_and_exit_codes(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.name", "Agent Loop")
    _git(tmp_path, "config", "user.email", "agent@example.com")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "init")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    # 1. Clean repo --local --agent --fail-on findings exits 0
    clean_res = _RUNNER.invoke(
        app,
        [
            "review",
            "--local",
            "--agent",
            "--fail-on",
            "findings",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert clean_res.exit_code == exit_codes.OK, clean_res.stderr
    assert "# OpenRabbit Agent Handoff (CLEAN)" in clean_res.stdout

    # 2. Stubbed local review with blocking findings exits 4 (FINDINGS_DETECTED) and outputs JSON
    fake_secret = "ghp_" + ("Z9y8X7w6V5u4" * 3)

    def _stub_local(*args: Any, **kwargs: Any) -> dict[str, object]:
        del args, kwargs
        return _sample_action_summary(raw_secret=fake_secret)

    monkeypatch.setattr("cli.main.run_local_review_blocking", _stub_local)
    failing_json = _RUNNER.invoke(
        app,
        [
            "review",
            "--branch",
            "main",
            "--agent",
            "--min-severity",
            "high",
            "--fail-on",
            "quality-gate",
            "--format",
            "json",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert failing_json.exit_code == exit_codes.FINDINGS_DETECTED
    payload = json.loads(failing_json.stdout)
    assert payload["status"] == "action_required"
    assert payload["total_tasks"] == 1
    assert payload["tasks"][0]["task_id"] == "OR-FIX-001"
    assert fake_secret not in failing_json.stdout

    # 3. --pr N --agent forces dry_run=True so agent loops never spam GitHub PR comments
    (tmp_path / ".openrabbit").mkdir()
    (tmp_path / ".openrabbit" / "config.yml").write_text(
        "repository:\n  target: acme/auth\n",
        encoding="utf-8",
    )
    observed_dry_run: list[bool] = []

    def _stub_pr_review(
        settings: Any,
        *,
        number: int,
        repo: str | None = None,
        dry_run: bool = False,
        mode: Any = None,
    ) -> dict[str, object]:
        del settings, repo, mode
        observed_dry_run.append(dry_run)
        return {
            "repo": "acme/auth",
            "number": number,
            "head_sha": "deadbeef1234",
            "findings": [],
            "quality_gate_evaluation": {"overall_grade": "A", "passed": True, "status": "passed"},
            "confidence_score": {"display": "5/5", "merge_risk": "minimal"},
        }

    monkeypatch.setattr("cli.main.run_review_blocking", _stub_pr_review)
    pr_res = _RUNNER.invoke(
        app,
        ["review", "--pr", "77", "--prompt-only", "--workspace", str(tmp_path)],
    )
    assert pr_res.exit_code == exit_codes.OK, pr_res.stderr
    assert observed_dry_run == [True]
    assert "Target: PR #77 on acme/auth" in pr_res.stdout
