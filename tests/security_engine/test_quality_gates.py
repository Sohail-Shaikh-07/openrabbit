"""Unit and integration tests for Quality Gates (A-F) and OWASP/CWE/SOC2 Compliance Mapper (OP-201)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from agents.models import Finding, Severity
from configs import QualityGateSettings, Settings
from github_.check_runs import CHECK_NAME_SECURITY_QUALITY, build_security_quality_check_spec
from quality.models import ToolDiagnostic, ToolRunResult, ToolStatus
from security_engine.code_health import CodeHealthConfig, DuplicateBlock, scan_code_health_text
from security_engine.iac import scan_iac_text
from security_engine.quality_gates import (
    OWASP_TOP_10_2021,
    SOC2_CONTROL_TITLES,
    GradeRating,
    QualityGatePolicy,
    build_compliance_report,
    evaluate_quality_gate,
    lookup_security_rule,
    map_finding_compliance,
)
from security_engine.secrets import scan_text_secrets


def _make_finding(
    *,
    severity: Severity = Severity.high,
    category: str = "security",
    file: str = "src/app.py",
    line: int = 10,
    title: str = "SQL injection in user search",
    reason: str = "Interpolated SQL query executes unsanitized user parameter.",
    suggestion: str = "Use parameterized SQL queries.",
) -> Finding:
    return Finding(
        severity=severity,
        category=category,
        file=file,
        line=line,
        confidence=0.92,
        title=title,
        reason=reason,
        suggestion=suggestion,
        fix="",
    )


def test_grade_rating_ordering_and_validation() -> None:
    assert GradeRating.A.meets_minimum(GradeRating.C) is True
    assert GradeRating.C.meets_minimum(GradeRating.C) is True
    assert GradeRating.D.meets_minimum(GradeRating.C) is False
    assert GradeRating.F.is_worse_than(GradeRating.E) is True
    assert GradeRating.from_letter("b") is GradeRating.B

    with pytest.raises(ValueError, match="Unsupported quality gate grade"):
        GradeRating.from_letter("G")
    with pytest.raises(ValueError, match="max_duplication_pct"):
        QualityGatePolicy(max_duplication_pct=120.0)
    with pytest.raises(ValueError, match="max_critical_findings"):
        QualityGatePolicy(max_critical_findings=-1)


def test_lookup_security_rule_covers_all_four_deterministic_families() -> None:
    assert lookup_security_rule("SEC001") is not None
    assert lookup_security_rule("SCA001") is not None
    assert lookup_security_rule("IAC001") is not None
    assert lookup_security_rule("HLTH002") is not None
    assert lookup_security_rule("UNKNOWN999") is None


def test_clean_pr_achieves_all_a_grades_and_passes_gate() -> None:
    eval_res = evaluate_quality_gate(total_changed_lines=120)
    assert eval_res.passed is True
    assert eval_res.status == "passed"
    assert eval_res.overall_grade is GradeRating.A
    assert eval_res.check_conclusion == "success"
    for dim_name in ("security", "reliability", "maintainability", "duplication"):
        assert eval_res.dimensions[dim_name].grade is GradeRating.A
    assert eval_res.compliance.compliant is True
    assert len(eval_res.compliance.owasp_top_10) == 10
    assert len(eval_res.compliance.soc2_controls) == len(SOC2_CONTROL_TITLES)


def test_deterministic_secret_and_iac_drop_security_grade_to_f_without_double_counting() -> None:
    # Construct synthetic GitHub PAT dynamically so push protection never sees a literal token
    tok = "".join(["gh", "p_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"])
    sec_dets = scan_text_secrets("src/config.py", f'GITHUB_TOKEN = "{tok}"\n')
    assert len(sec_dets) == 1

    iac_dets = scan_iac_text(
        ".github/workflows/pr.yml",
        "name: PR\non: pull_request_target\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ${{ github.event.pull_request.title }}\n",
    )
    assert len(iac_dets) == 1

    # Pass BOTH raw detections AND their converted Findings (simulating SecurityAgent output)
    duplicate_findings = [sec_dets[0].to_finding(), iac_dets[0].to_finding()]
    eval_res = evaluate_quality_gate(
        findings=duplicate_findings,
        secret_detections=sec_dets,
        iac_detections=iac_dets,
        total_changed_lines=40,
    )

    # Anti-double-counting: exactly 2 unique issues, NOT 4!
    assert len(eval_res.findings) == 2
    assert eval_res.dimensions["security"].issue_count == 2
    assert eval_res.dimensions["security"].grade is GradeRating.F
    assert eval_res.overall_grade is GradeRating.F
    assert eval_res.passed is False
    assert eval_res.check_conclusion == "failure"

    # Verify OWASP, CWE Top 25, and SOC2 compliance mapping
    cwe_ids = {c.control_id for c in eval_res.compliance.cwe_summary}
    assert {"CWE-798", "CWE-78", "CWE-94"}.issubset(cwe_ids)
    assert eval_res.compliance.cwe_top_25_violation_count >= 2
    assert "CC6.1" in eval_res.compliance.soc2_impacted_controls
    assert "CC7.1" in eval_res.compliance.soc2_impacted_controls


def test_compliance_mapper_heuristics_and_word_boundary_precision() -> None:
    sqli = _make_finding(
        title="SQL injection in report filter",
        reason="Raw SQL string built with f-string parameter.",
    )
    sqli_map = map_finding_compliance(sqli)
    assert "CWE-89" in sqli_map.cwe_ids
    assert "A03:2021-Injection" in sqli_map.owasp_categories
    assert "CWE-89" in sqli_map.cwe_top_25_ids

    ssrf = _make_finding(
        title="Unvalidated webhook URL allows SSRF",
        reason="User-controlled URL fetched directly by backend HTTP client.",
    )
    ssrf_map = map_finding_compliance(ssrf)
    assert "CWE-918" in ssrf_map.cwe_ids
    assert "A10:2021-Server-Side Request Forgery" in ssrf_map.owasp_categories

    # Word-boundary precision: "express" / "class" must NOT match "xss"
    benign_arch = _make_finding(
        severity=Severity.medium,
        category="architecture",
        title="Express router class bypasses service layer",
        reason="Controller class calls repository directly.",
    )
    benign_map = map_finding_compliance(benign_arch)
    assert "CWE-79" not in benign_map.cwe_ids
    assert benign_map.owasp_categories == ()
    assert benign_map.soc2_controls == ("CC8.1",)

    report = build_compliance_report([sqli, ssrf, benign_arch])
    assert report.compliant is False
    assert report.owasp_violation_count == 2
    assert len(OWASP_TOP_10_2021) == 10
    md = report.to_markdown()
    assert "CWE-89" in md
    assert "A10:2021" in md


def test_duplication_reliability_maintainability_and_advisory_policy_modes() -> None:
    complex_src = (
        "def big(a, b, c, d):\n"
        "    if a:\n"
        "        if b:\n"
        "            if c:\n"
        "                if d:\n"
        "                    return 1\n"
        "    return 0\n"
    )
    hlth_dets = scan_code_health_text(
        "src/big.py",
        complex_src,
        config=CodeHealthConfig(max_cyclomatic=2, max_cognitive=3),
    )
    dup_block = DuplicateBlock(
        file="src/big.py",
        start_line=1,
        end_line=15,
        other_file="src/old.py",
        other_start_line=10,
        other_end_line=24,
        token_count=90,
    )
    failed_mypy = ToolRunResult(
        tool="mypy",
        status=ToolStatus.failed,
        command=("mypy", "src"),
        exit_code=1,
        duration_ms=220.0,
        summary="1 error",
        diagnostics=(
            ToolDiagnostic(
                severity="error",
                message="Incompatible types",
                file="src/big.py",
                line=2,
                column=1,
                code="assignment",
            ),
        ),
    )

    advisory_settings = QualityGateSettings(
        enabled=True,
        blocking=False,
        min_overall_grade="B",
        max_duplication_pct=10.0,
    )
    settings = Settings(quality_gates=advisory_settings)
    eval_res = evaluate_quality_gate(
        policy=settings.quality_gates,
        code_health_detections=hlth_dets,
        duplicate_blocks=[dup_block],
        quality_results=[failed_mypy],
        total_changed_lines=100,  # 15 duplicated lines -> 15.0% > 10.0%
    )

    assert eval_res.passed is False
    assert eval_res.status == "advisory_failed"
    assert eval_res.check_conclusion == "neutral"
    assert eval_res.duplication_pct == 15.0
    assert eval_res.dimensions["duplication"].grade is GradeRating.D
    assert eval_res.dimensions["reliability"].grade is GradeRating.D

    failed_metric_names = {c.metric for c in eval_res.failed_conditions}
    assert {"overall_grade", "duplication_pct", "quality_tools"}.issubset(failed_metric_names)

    # Check Run publisher integration in advisory vs blocking mode
    advisory_spec = build_security_quality_check_spec(
        [],
        [failed_mypy],
        quality_gate=eval_res,
    )
    assert advisory_spec.name == CHECK_NAME_SECURITY_QUALITY
    assert advisory_spec.conclusion == "neutral"
    assert "(Advisory)" in advisory_spec.title
    assert "OpenRabbit Quality Gate" in advisory_spec.summary
    assert "Compliance Posture" in advisory_spec.summary

    blocking_eval = evaluate_quality_gate(
        policy=QualityGatePolicy(blocking=True, max_duplication_pct=10.0),
        duplicate_blocks=[dup_block],
        total_changed_lines=100,
    )
    blocking_spec = build_security_quality_check_spec([], quality_gate=blocking_eval)
    assert blocking_spec.conclusion == "failure"
    assert "duplication_pct" in blocking_spec.title


def test_fresh_process_quality_gates_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import security_engine; assert hasattr(security_engine, 'evaluate_quality_gate')",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
