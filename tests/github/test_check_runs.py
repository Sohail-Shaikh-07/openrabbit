"""Unit and integration tests for GitHub Check Runs publisher (OP-179)."""

from __future__ import annotations

import json

import httpx
import pytest

from agents.critic import ConfidenceAssessment
from agents.models import Finding, Severity
from github_ import (
    CHECK_NAME_APPROVABILITY,
    CHECK_NAME_CORRECTNESS,
    CHECK_NAME_SECURITY_QUALITY,
    CheckRunOutput,
    GitHubAPIError,
    GitHubCheckRunPublisher,
    GitHubClient,
    build_approvability_check_spec,
    build_correctness_check_spec,
    build_custom_agent_check_spec,
    build_security_quality_check_spec,
)
from quality.models import ToolDiagnostic, ToolRunResult, ToolStatus
from ranking.ranker import RankedFinding


def _finding(
    *,
    severity: Severity = Severity.high,
    category: str = "bug",
    file: str = "src/service.py",
    line: int = 24,
    title: str = "Unchecked None dereference",
    fix: str = "if user is None:\n    return",
) -> Finding:
    return Finding(
        severity=severity,
        category=category,
        file=file,
        line=line,
        confidence=0.92,
        title=title,
        reason="Calling user.id when user is None raises AttributeError.",
        suggestion="Guard against None before accessing attributes.",
        fix=fix,
    )


def test_correctness_check_spec_conclusions_and_confidence() -> None:
    conf = ConfidenceAssessment(
        score=4,
        max_score=5,
        merge_risk="low",
        label="High Confidence",
        rationale="Small isolated change with unit coverage.",
    )
    clean_spec = build_correctness_check_spec([], confidence=conf)
    assert clean_spec.name == CHECK_NAME_CORRECTNESS
    assert clean_spec.conclusion == "success"
    assert "4/5" in clean_spec.summary

    # Security findings are routed to Security & Quality Gate by default.
    sec_only = build_correctness_check_spec([_finding(category="security")])
    assert sec_only.conclusion == "success"

    # High severity correctness finding -> failure conclusion + failure annotation.
    failing = build_correctness_check_spec(
        [RankedFinding(finding=_finding(severity=Severity.high), score=2.76)]
    )
    assert failing.conclusion == "failure"
    assert len(failing.annotations) == 1
    assert failing.annotations[0].annotation_level == "failure"
    assert failing.annotations[0].start_line == 24
    assert failing.annotations[0].raw_details == "if user is None:\n    return"

    # Medium severity correctness finding -> neutral conclusion + warning annotation.
    advisory = build_correctness_check_spec([_finding(severity=Severity.medium)])
    assert advisory.conclusion == "neutral"
    assert advisory.annotations[0].annotation_level == "warning"


def test_security_quality_check_spec_merges_findings_and_diagnostics() -> None:
    tool_pass = ToolRunResult(
        tool="ruff",
        status=ToolStatus.passed,
        command=("ruff", "check"),
        exit_code=0,
        duration_ms=110.0,
        summary="All checks passed",
    )
    clean = build_security_quality_check_spec([], [tool_pass])
    assert clean.name == CHECK_NAME_SECURITY_QUALITY
    assert clean.conclusion == "success"

    tool_fail = ToolRunResult(
        tool="mypy",
        status=ToolStatus.failed,
        command=("mypy", "src"),
        exit_code=1,
        duration_ms=850.0,
        summary="1 type error",
        diagnostics=(
            ToolDiagnostic(
                severity="error",
                message="Incompatible return value type",
                file=r".\src\api\handler.py",
                line=0,
                column=5,
                code="return-value",
            ),
        ),
    )
    sec_finding = _finding(
        severity=Severity.critical,
        category="security",
        file="/src/auth/jwt.py",
        line=12,
        title="Hardcoded JWT secret",
    )
    failed_spec = build_security_quality_check_spec([sec_finding], [tool_pass, tool_fail])
    assert failed_spec.conclusion == "failure"
    assert len(failed_spec.annotations) == 2
    assert failed_spec.annotations[0].path == "src/auth/jwt.py"
    assert failed_spec.annotations[1].path == "src/api/handler.py"
    assert failed_spec.annotations[1].start_line == 1
    assert failed_spec.annotations[1].start_column == 5


def test_approvability_and_custom_agent_specs() -> None:
    active_approve = build_approvability_check_spec(
        eligible=True,
        preview_mode=False,
        reasons=("Diff <= 100 lines", "0 findings", "All CI checks green"),
    )
    assert active_approve.name == CHECK_NAME_APPROVABILITY
    assert active_approve.conclusion == "success"

    # Unresolved review threads hold auto-approval with neutral conclusion (never failure).
    blocked_threads = build_approvability_check_spec(
        eligible=True,
        preview_mode=False,
        unresolved_threads=2,
    )
    assert blocked_threads.conclusion == "neutral"
    assert "2" in blocked_threads.summary

    # Preview mode always emits neutral even when eligible.
    preview = build_approvability_check_spec(eligible=True, preview_mode=True)
    assert preview.conclusion == "neutral"
    assert "Preview Mode" in preview.title

    custom_neutral = build_custom_agent_check_spec(
        "Migration Safety",
        [_finding(severity=Severity.medium, category="architecture")],
        conclusion_on_findings="neutral",
    )
    assert custom_neutral.name == "OpenRabbit - Migration Safety"
    assert custom_neutral.conclusion == "neutral"


@pytest.mark.asyncio
async def test_publisher_lifecycle_and_120_annotation_batching() -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        calls.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/repos/o/r/check-runs":
            return httpx.Response(
                201,
                json={
                    "id": 7001,
                    "name": body["name"],
                    "head_sha": body["head_sha"],
                    "status": body["status"],
                    "conclusion": body.get("conclusion"),
                    "html_url": "https://github.com/o/r/runs/7001",
                },
            )
        if request.method == "PATCH" and request.url.path == "/repos/o/r/check-runs/7001":
            return httpx.Response(
                200,
                json={
                    "id": 7001,
                    "name": body.get("name", CHECK_NAME_CORRECTNESS),
                    "head_sha": "a" * 40,
                    "status": body.get("status", "completed"),
                    "conclusion": body.get("conclusion", "failure"),
                    "html_url": "https://github.com/o/r/runs/7001",
                },
            )
        if request.method == "GET" and request.url.path.endswith("/check-runs"):
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 7001,
                            "name": CHECK_NAME_CORRECTNESS,
                            "head_sha": "a" * 40,
                            "status": "completed",
                            "conclusion": "failure",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    many_findings = [
        _finding(file=f"src/mod_{idx}.py", line=idx + 1, title=f"Issue {idx}") for idx in range(120)
    ]
    spec = build_correctness_check_spec(many_findings)
    assert len(spec.annotations) == 120

    async with GitHubClient(
        token="ghs_install_tok",
        transport=httpx.MockTransport(handler),
    ) as client:
        publisher = GitHubCheckRunPublisher(client, "o", "r")
        started = await publisher.start_check_run(
            name=CHECK_NAME_CORRECTNESS,
            head_sha="a" * 40,
        )
        assert started is not None
        assert started.id == 7001
        assert started.status == "in_progress"

        completed = await publisher.complete_check_run(
            head_sha="a" * 40,
            spec=spec,
            check_run_id=started.id,
        )
        assert completed is not None
        assert completed.status == "completed"
        assert completed.conclusion == "failure"

        listed = await client.list_check_runs_for_ref("o", "r", "feature/op-179")
        assert len(listed) == 1
        assert listed[0].id == 7001

    # 1 POST (start) + 3 PATCHes (50 + 50 + 20 annotations) + 1 GET (list) = 5 calls.
    assert len(calls) == 5
    patch_batches = [
        len(call[2]["output"]["annotations"]) for call in calls[1:4]  # type: ignore[index,arg-type]
    ]
    assert patch_batches == [50, 50, 20]


@pytest.mark.asyncio
async def test_publisher_gracefully_degrades_on_pat_403_unless_strict() -> None:
    def pat_403_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"message": "Resource not accessible by personal access token"},
        )

    spec = build_correctness_check_spec([])
    async with GitHubClient(
        token="ghp_classic_pat",
        transport=httpx.MockTransport(pat_403_handler),
    ) as client:
        lenient = GitHubCheckRunPublisher(client, "o", "r", strict=False)
        assert await lenient.start_check_run(name=CHECK_NAME_CORRECTNESS, head_sha="b" * 40) is None
        assert await lenient.complete_check_run(head_sha="b" * 40, spec=spec) is None

        strict_pub = GitHubCheckRunPublisher(client, "o", "r", strict=True)
        with pytest.raises(GitHubAPIError) as exc_info:
            await strict_pub.complete_check_run(head_sha="b" * 40, spec=spec)
        assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_client_validates_check_run_status_and_conclusion_invariants() -> None:
    async with GitHubClient(
        token="ghs_tok",
        transport=httpx.MockTransport(lambda _r: httpx.Response(201, json={})),
    ) as client:
        with pytest.raises(ValueError, match="conclusion is required"):
            await client.create_check_run(
                "o", "r", name="Test", head_sha="a" * 40, status="completed"
            )
        with pytest.raises(ValueError, match="only be provided"):
            await client.create_check_run(
                "o",
                "r",
                name="Test",
                head_sha="a" * 40,
                status="in_progress",
                conclusion="success",
            )
        assert CheckRunOutput(title="ok", summary="ok").annotations == []
