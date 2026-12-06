"""Unit tests for Walkthrough v2: Mermaid diagrams, effort score, and ticket compliance (OP-181)."""

from __future__ import annotations

from agents.critic import ConfidenceAssessment
from cli.commands.pr_summary import format_pr_walkthrough_summary
from github_ import (
    LinkedIssue,
    ParsedFile,
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestPayload,
    build_walkthrough_v2,
    estimate_review_effort,
    evaluate_ticket_compliance,
    generate_mermaid_sequence_diagram,
)
from github_.diff import parse_patch


def _make_payload(
    files: list[tuple[str, int, int, str | None]],
    *,
    linked_issues: list[LinkedIssue] | None = None,
    commit_msg: str = "feat: implement check runs and webhook dispatch",
) -> PullRequestPayload:
    pr = PullRequest.model_validate(
        {
            "number": 77,
            "title": "Add Check Runs and webhook routing",
            "state": "open",
            "draft": False,
            "user": {"login": "alice", "id": 1},
            "head": {"ref": "feat/checks", "sha": "a" * 40, "label": "alice:feat/checks"},
            "base": {"ref": "main", "sha": "b" * 40, "label": "o:main"},
            "created_at": "2026-08-01T00:00:00Z",
            "updated_at": "2026-08-01T01:00:00Z",
            "labels": [],
            "body": "Closes #10",
            "merged": False,
        }
    )
    parsed_files: list[ParsedFile] = []
    for path, adds, dels, patch in files:
        pf = PullRequestFile(
            filename=path,
            status="modified",
            additions=adds,
            deletions=dels,
            changes=adds + dels,
            patch=patch,
        )
        parsed_files.append(
            ParsedFile(file=pf, hunks=parse_patch(patch) if patch is not None else [])
        )
    commits = [
        PullRequestCommit.model_validate({"sha": "c" * 40, "commit": {"message": commit_msg}})
    ]
    return PullRequestPayload(
        pull_request=pr,
        files=parsed_files,
        commits=commits,
        linked_issues=linked_issues or [],
    )


def test_estimate_review_effort_scales_from_trivial_to_deep() -> None:
    tiny = _make_payload([("src/utils/math.py", 8, 2, "@@ -1,1 +1,2 @@\n+x = 1\n")])
    e1 = estimate_review_effort(tiny)
    assert e1.score == 1
    assert e1.label == "Trivial"

    auth_heavy = _make_payload(
        [
            ("src/api/webhook_handler.py", 120, 30, "@@ -1,1 +1,2 @@\n+verify()\n"),
            ("src/github_/auth_token.py", 160, 20, "@@ -1,1 +1,2 @@\n+mint()\n"),
            ("src/agents/security.py", 90, 10, "@@ -1,1 +1,2 @@\n+audit()\n"),
        ]
    )
    e4 = estimate_review_effort(auth_heavy)
    assert e4.score == 4
    assert e4.sensitive_files >= 2

    massive = _make_payload(
        [(f"src/mod_{i}/file.py", 60, 20, "@@ -1,1 +1,2 @@\n+y = 2\n") for i in range(15)]
    )
    e5 = estimate_review_effort(massive)
    assert e5.score == 5
    assert e5.label == "Deep"


def test_mermaid_sequence_diagram_syntax_safety_and_docs_skip() -> None:
    docs_only = _make_payload([("docs/guide.md", 20, 5, "@@ -1,1 +1,2 @@\n+# Guide\n")])
    assert generate_mermaid_sequence_diagram(docs_only) is None

    multi_layer = _make_payload(
        [
            ("src/api/server.py", 40, 5, "@@ -1,1 +1,2 @@\n+dispatch()\n"),
            ("src/agents/critic.py", 35, 4, "@@ -1,1 +1,2 @@\n+verify()\n"),
            ("src/github_/check_runs.py", 50, 0, "@@ -1,1 +1,2 @@\n+create_check_run()\n"),
        ]
    )
    diagram = generate_mermaid_sequence_diagram(
        multi_layer,
        walkthrough_notes={
            "src/api/server.py": 'Validate <script> & "quoted" [webhook] {input}; run!',
        },
    )
    assert diagram is not None
    assert diagram.startswith("sequenceDiagram\n")
    assert "<script>" not in diagram
    assert '"quoted"' not in diagram
    assert "L0->>L1:" in diagram
    assert "L1->>L2:" in diagram


def test_ticket_compliance_verification_and_markdown_rendering() -> None:
    issue = LinkedIssue(
        owner="o",
        repo="r",
        number=10,
        title="Add Check Runs publisher and webhook dispatch",
        state="open",
        labels=["enhancement"],
        body_preview=(
            "What needs to be done\n"
            "* Add `src/github_/check_runs.py` publisher with batching\n"
            "* Wire `server.py` webhook dispatch for check runs\n"
        ),
        url="https://github.com/o/r/issues/10",
        source="closing_keyword",
    )
    payload = _make_payload(
        [
            (
                "src/github_/check_runs.py",
                80,
                0,
                "@@ -0,0 +1,2 @@\n+def batching_publisher():\n+    pass\n",
            ),
            (
                "src/api/server.py",
                25,
                3,
                "@@ -1,1 +1,2 @@\n+webhook_dispatch_check_runs()\n",
            ),
        ],
        linked_issues=[issue],
    )
    report = evaluate_ticket_compliance(payload)
    assert report.overall_status == "compliant"
    assert len(report.items) == 1
    assert report.items[0].status == "compliant"

    unmatched_issue = LinkedIssue(
        owner="o",
        repo="r",
        number=99,
        title="Implement Billing Stripe OAuth Portal",
        state="open",
        labels=[],
        body_preview="* Create `src/billing/stripe_portal.py` checkout endpoint",
        url="https://github.com/o/r/issues/99",
        source="body",
    )
    unverified = evaluate_ticket_compliance(
        _make_payload(
            [("src/rag/chunker.py", 10, 2, "@@ -1,1 +1,2 @@\n+chunk()\n")],
            linked_issues=[unmatched_issue],
            commit_msg="chore: tweak chunker",
        )
    )
    assert unverified.overall_status == "unverified"

    conf = ConfidenceAssessment(
        score=5,
        max_score=5,
        merge_risk="minimal",
        label="High Confidence",
        rationale="Well tested.",
    )
    wv2 = build_walkthrough_v2(
        payload,
        walkthrough_entries=[{"file": "src/github_/check_runs.py", "notes": "Adds batching."}],
        confidence=conf,
    )
    rendered = format_pr_walkthrough_summary(
        {
            "state": "open",
            "head_sha": "abcdef123456",
            "files_changed": 2,
            "context_loaded": True,
            "description": {
                "summary": "Adds Check Runs and webhook routing.",
                "walkthrough": [{"file": "src/github_/check_runs.py", "notes": "Adds batching."}],
            },
            "walkthrough_v2": wv2.as_dict(),
        }
    )
    assert "**Review Effort**:" in rendered
    assert "**Merge Confidence**: `5/5`" in rendered
    assert "```mermaid\nsequenceDiagram" in rendered
    assert "### Ticket Compliance" in rendered
    assert "[#10](https://github.com/o/r/issues/10)" in rendered
    assert "**Compliant**" in rendered


def test_macroscope_regressions_patchless_large_file_code_spans_and_truncation() -> None:
    # 1. Large text file with patch=None still counts changed lines toward effort.
    large_no_patch = _make_payload([("src/core/huge.py", 800, 300, None)])
    effort = estimate_review_effort(large_no_patch)
    assert effort.changed_lines == 1100
    assert effort.score == 5

    # 2. Missing backticked file span cannot be marked compliant via generic keywords.
    issue = LinkedIssue(
        owner="o",
        repo="r",
        number=55,
        title="Add billing webhook",
        state="open",
        labels=[],
        body_preview="* Add `src/billing/webhook.py` handler for billing events",
        url="https://github.com/o/r/issues/55",
        source="body",
    )
    partial_pr = _make_payload(
        [("src/other/events.py", 15, 0, "@@ -0,0 +1,2 @@\n+def handler_events():\n+    pass\n")],
        linked_issues=[issue],
        commit_msg="feat: billing handler events",
    )
    rep = evaluate_ticket_compliance(partial_pr)
    assert rep.overall_status == "partial"
    assert rep.items[0].requirements[0].status == "partial"

    # 3. >30 files reports real total_files and renders explicit truncation notice.
    many_files = _make_payload(
        [(f"src/pkg/f_{i}.py", 5, 1, "@@ -1,1 +1,2 @@\n+x = 1\n") for i in range(45)]
    )
    wv2 = build_walkthrough_v2(many_files)
    assert wv2.total_files == 45
    md = format_pr_walkthrough_summary(
        {
            "state": "open",
            "head_sha": "12345678",
            "files_changed": 45,
            "description": {"summary": "Bulk update"},
            "walkthrough_v2": wv2.as_dict(),
        }
    )
    assert "Changes by File (45)" in md
    assert "15 additional changed file(s) omitted" in md
