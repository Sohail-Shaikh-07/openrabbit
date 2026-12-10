"""Tests for Approvability Policy Engine and .openrabbit/approvability.md (OP-187)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agents.critic import ConfidenceAssessment
from agents.llm import LLMClient
from agents.models import Finding, Severity
from configs import ApprovabilitySettings, Settings
from github_ import (
    CHECK_NAME_APPROVABILITY,
    CheckRunSpec,
    Label,
    PullRequest,
    PullRequestFile,
    PullRequestPayload,
    parse_patch,
)
from github_.pr import ParsedFile
from quality.models import ToolRunResult, ToolStatus
from review_controls.approvability import (
    ApprovabilityParseError,
    ApprovabilityPolicyEngine,
    discover_approvability_policy,
    parse_approvability_markdown,
    resolve_effective_approvability_policy,
)
from review_controls.check_run_agents import (
    CheckRunAgentExecutionItem,
    CheckRunAgentSuiteResult,
    parse_check_run_agent_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StubLLM(LLMClient):
    def __init__(self, output: str | Exception) -> None:
        self._output = output
        self.prompts: list[str] = []

    async def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if isinstance(self._output, Exception):
            raise self._output
        return self._output


def _make_payload(
    files: list[tuple[str, int, int, str | None]],
    *,
    author: str = "alice",
    draft: bool = False,
    state: str = "open",
    base_ref: str = "main",
    labels: list[str] | None = None,
) -> PullRequestPayload:
    pr = PullRequest.model_validate(
        {
            "number": 88,
            "title": "Low-risk polish",
            "state": state,
            "draft": draft,
            "user": {"login": author, "id": 1},
            "head": {"ref": "feat/polish", "sha": "e" * 40, "label": f"{author}:feat/polish"},
            "base": {"ref": base_ref, "sha": "f" * 40, "label": f"o:{base_ref}"},
            "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "labels": [Label(name=n).model_dump() for n in (labels or [])],
        }
    )
    parsed_files: list[ParsedFile] = []
    patch = "@@ -1,1 +1,2 @@\n old\n+new\n"
    for filename, additions, deletions, prev_name in files:
        raw = PullRequestFile(
            filename=filename,
            status="renamed" if prev_name else "modified",
            additions=additions,
            deletions=deletions,
            changes=additions + deletions,
            patch=patch,
            previous_filename=prev_name,
        )
        parsed_files.append(ParsedFile(file=raw, hunks=parse_patch(patch)))
    return PullRequestPayload(pull_request=pr, files=parsed_files, commits=[], linked_issues=[])


def _finding(severity: Severity, title: str = "Issue") -> Finding:
    return Finding(
        severity=severity,
        category="bug",
        file="src/app.py",
        line=2,
        title=title,
        reason="Potential bug.",
        suggestion="Fix it.",
        confidence=0.9,
    )


def test_discovers_openrabbit_own_macroscope_approvability_policy() -> None:
    res = discover_approvability_policy(REPO_ROOT)
    assert res.error is None
    assert res.policy is not None
    p = res.policy
    assert p.source_namespace == "macroscope"
    assert p.mode == "strict"
    assert p.preview is True
    assert p.conclusion == "neutral"
    assert "docs/**" in p.always_approve
    assert ".github/workflows/**" in p.never_approve
    assert {"mode", "preview", "conclusion"} <= p.explicit_fields
    assert Settings().approvability.invocation == "automatic_with_file"


def test_frontmatter_override_precedence_and_parse_validation() -> None:
    # `approvability.md` sets `mode: strict` and `preview: false` explicitly, leaving
    # `conclusion` and `min_blocking_severity` unset to inherit from ApprovabilitySettings.
    md = parse_approvability_markdown(
        "---\nmode: strict\npreview: false\nonlyApprove: ['src/ui/**']\n---\n"
    )
    ui_settings = ApprovabilitySettings(
        invocation="automatic_with_file",
        mode="permissive",
        preview=True,
        conclusion="failure",
        min_blocking_severity="high",
    )
    effective = resolve_effective_approvability_policy(ui_settings, md)
    assert effective.enabled is True
    assert effective.mode == "strict"
    assert effective.preview is False
    assert effective.conclusion == "failure"
    assert effective.min_blocking_severity == "high"
    assert effective.only_approve == ("src/ui/**",)

    # Without an approvability.md file, `automatic_with_file` stays inactive until manual trigger.
    no_file = resolve_effective_approvability_policy(ui_settings, None)
    assert no_file.enabled is False
    manual_no_file = resolve_effective_approvability_policy(ui_settings, None, manual_trigger=True)
    assert manual_no_file.enabled is True

    with pytest.raises(ApprovabilityParseError, match="empty"):
        parse_approvability_markdown("   \n")

    with pytest.raises(ApprovabilityParseError, match="Conflicting duplicate"):
        parse_approvability_markdown("---\nnever_approve: ['a']\nneverApprove: ['b']\n---\n")


@pytest.mark.asyncio
async def test_broken_openrabbit_policy_fails_closed_unless_invocation_is_off(
    tmp_path: Path,
) -> None:
    or_dir = tmp_path / ".openrabbit"
    ms_dir = tmp_path / ".macroscope"
    or_dir.mkdir()
    ms_dir.mkdir()
    (or_dir / "approvability.md").write_text("---\nmode: invalid_mode\n---\n", encoding="utf-8")
    (ms_dir / "approvability.md").write_text(
        "---\nmode: permissive\nalwaysApprove: ['**']\n---\n",
        encoding="utf-8",
    )

    discovered = discover_approvability_policy(tmp_path)
    assert discovered.policy is None
    assert discovered.error is not None
    assert discovered.error[0] == ".openrabbit/approvability.md"

    engine = ApprovabilityPolicyEngine()
    payload = _make_payload([("docs/readme.md", 2, 0, None)])

    # Active settings with conclusion=failure fails closed on broken `.openrabbit/approvability.md`.
    decision = await engine.evaluate_discovery(
        discovered,
        payload,
        settings=ApprovabilitySettings(conclusion="failure"),
    )
    assert decision.verdict == "needs_human_approval"
    assert decision.should_submit_github_approval is False
    assert decision.check_spec.conclusion == "failure"

    # Explicitly disabled settings (`invocation="off"`) skips cleanly with `conclusion="skipped"`.
    off_decision = await engine.evaluate_discovery(
        discovered,
        payload,
        settings=ApprovabilitySettings(invocation="off", conclusion="failure"),
    )
    assert off_decision.verdict == "skipped"
    assert off_decision.check_spec.conclusion == "skipped"


@pytest.mark.asyncio
async def test_rename_safe_never_approve_only_approve_and_always_approve_fast_path() -> None:
    policy = parse_approvability_markdown(
        "---\n"
        "mode: strict\n"
        "preview: false\n"
        "conclusion: failure\n"
        "alwaysApprove:\n"
        "  - 'docs/**'\n"
        "neverApprove:\n"
        "  - '.github/workflows/**'\n"
        "---\n"
    )
    engine = ApprovabilityPolicyEngine()

    # 1. Docs-only PR matches `alwaysApprove` -> approved in `strict` mode without tests!
    docs_pr = _make_payload([("docs/architecture.md", 15, 2, None)])
    ok_dec = await engine.evaluate(policy, docs_pr)
    assert ok_dec.verdict == "approve"
    assert ok_dec.should_submit_github_approval is True
    assert ok_dec.check_spec.name == CHECK_NAME_APPROVABILITY
    assert ok_dec.check_spec.conclusion == "success"

    # 2. Renaming `.github/workflows/deploy.yml` -> `docs/old-deploy.md` CANNOT bypass `neverApprove`!
    sneaky_rename = _make_payload([("docs/old-deploy.md", 1, 1, ".github/workflows/deploy.yml")])
    blocked = await engine.evaluate(policy, sneaky_rename)
    assert blocked.verdict == "needs_human_approval"
    assert blocked.should_submit_github_approval is False
    assert blocked.check_spec.conclusion == "failure"
    assert any(".github/workflows/deploy.yml" in r for r in blocked.blocking_reasons)

    # 3. `onlyApprove` rejects files outside the allowlist.
    only_policy = parse_approvability_markdown(
        "---\nonlyApprove: ['src/ui/**']\npreview: true\nconclusion: failure\n---\n"
    )
    mixed_pr = _make_payload([("src/ui/button.tsx", 5, 1, None), ("src/db/pool.py", 4, 0, None)])
    only_dec = await engine.evaluate(only_policy, mixed_pr)
    assert only_dec.verdict == "needs_human_approval"
    # Preview Mode NEVER fails the GitHub Check Run even when `conclusion: failure` is set!
    assert only_dec.check_spec.conclusion == "neutral"


@pytest.mark.asyncio
async def test_strict_vs_permissive_threads_findings_quality_and_custom_llm_guidelines() -> None:
    strict_policy = parse_approvability_markdown(
        "---\n"
        "mode: strict\n"
        "preview: true\n"
        "minBlockingSeverity: medium\n"
        "---\n"
        "Approve only well-tested bugfixes that do not add public endpoints.\n"
    )

    # Production code WITHOUT tests fails strict mode deterministically (LLM not even called).
    llm_ok = _StubLLM('Note: {context} -> {"approve": true, "rationale": "Safe internal fix."}')
    engine = ApprovabilityPolicyEngine(llm_client=llm_ok)

    no_test_pr = _make_payload([("src/service.py", 12, 3, None)])
    d_no_test = await engine.evaluate(
        strict_policy,
        no_test_pr,
        confidence=ConfidenceAssessment(
            score=5,
            max_score=5,
            label="High Confidence",
            merge_risk="minimal",
            rationale="Clean",
        ),
    )
    assert d_no_test.verdict == "needs_human_approval"
    assert any("without accompanying test updates" in r for r in d_no_test.blocking_reasons)
    assert llm_ok.prompts == []

    # Production code WITH tests, 5/5 confidence, 1 low non-blocking finding, and 1 open thread:
    # withheld ONLY due to unresolved thread -> `eligible_once_threads_resolved` is True!
    tested_pr = _make_payload(
        [("src/service.py", 12, 3, None), ("tests/test_service.py", 20, 0, None)]
    )
    d_thread = await engine.evaluate(
        strict_policy,
        tested_pr,
        findings=[_finding(Severity.low, "Nit")],
        unresolved_threads=1,
        confidence=ConfidenceAssessment(
            score=5,
            max_score=5,
            label="High Confidence",
            merge_risk="minimal",
            rationale="Clean",
        ),
        quality_results=[
            ToolRunResult(
                tool="pytest",
                command=["pytest"],
                status=ToolStatus.passed,
                exit_code=0,
                duration_ms=120,
                diagnostics=[],
                summary="passed",
            )
        ],
    )
    assert d_thread.verdict == "needs_human_approval"
    assert d_thread.eligible_once_threads_resolved is True
    assert d_thread.custom_guidelines_verified is False

    # Once `unresolved_threads=0`, Stage 6 custom LLM guideline runs and returns `would_approve`!
    d_ready = await engine.evaluate(
        strict_policy,
        tested_pr,
        findings=[_finding(Severity.low, "Nit")],
        unresolved_threads=0,
        confidence=ConfidenceAssessment(
            score=5,
            max_score=5,
            label="High Confidence",
            merge_risk="minimal",
            rationale="Clean",
        ),
    )
    assert d_ready.verdict == "would_approve"
    assert d_ready.should_submit_github_approval is False
    assert d_ready.custom_guidelines_verified is True
    assert d_ready.check_spec.conclusion == "neutral"
    assert len(llm_ok.prompts) == 1

    # Failing Check Run Agent or LLM error fails closed (`needs_human_approval`).
    cra_defn = parse_check_run_agent_markdown(
        "---\nname: Security CRA\nconclusion: failure\n---\nCheck secrets.",
        relative_id="sec.md",
    )
    failing_suite = CheckRunAgentSuiteResult(
        items=(
            CheckRunAgentExecutionItem(
                definition=cra_defn,
                status="executed",
                reason="completed",
                matched_files_count=1,
                findings=(_finding(Severity.high),),
                check_spec=CheckRunSpec(
                    name="OpenRabbit - Security CRA",
                    conclusion="failure",
                    title="1 finding",
                    summary="Failed",
                ),
            ),
        )
    )
    d_cra_fail = await engine.evaluate(strict_policy, tested_pr, check_run_suite=failing_suite)
    assert d_cra_fail.verdict == "needs_human_approval"
    assert d_cra_fail.eligible_once_threads_resolved is False

    err_engine = ApprovabilityPolicyEngine(llm_client=_StubLLM(RuntimeError("LLM down")))
    d_llm_err = await err_engine.evaluate(strict_policy, tested_pr)
    assert d_llm_err.verdict == "needs_human_approval"


@pytest.mark.asyncio
async def test_skipped_verdict_never_emits_failure_conclusion() -> None:
    policy = parse_approvability_markdown(
        "---\nconclusion: failure\nskipAuthors: ['dependabot[bot]']\n---\n"
    )
    engine = ApprovabilityPolicyEngine()
    draft_pr = _make_payload([("src/app.py", 2, 0, None)], draft=True)
    bot_pr = _make_payload([("src/app.py", 2, 0, None)], author="dependabot[bot]")

    for candidate in (draft_pr, bot_pr):
        dec = await engine.evaluate(policy, candidate)
        assert dec.verdict == "skipped"
        assert dec.check_spec.conclusion == "skipped"
        assert dec.should_submit_github_approval is False
