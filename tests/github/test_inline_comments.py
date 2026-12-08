"""Unit and integration tests for inline suggestion blocks and AI Prompt (OP-182)."""

from __future__ import annotations

import json

import httpx
import pytest

from agents.models import Finding, Severity
from github_ import (
    GitHubClient,
    extract_openrabbit_comment_meta,
    format_inline_review_comment,
)
from github_.publisher import GitHubPublisher
from ranking.ranker import RankedFinding


def _finding(
    *,
    severity: Severity = Severity.critical,
    file: str = "src/github_/manifest.py",
    line: int = 42,
    title: str = "World-readable temp secret file",
    fix: str = "        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)",
) -> Finding:
    return Finding(
        severity=severity,
        category="security",
        file=file,
        line=line,
        confidence=0.96,
        title=title,
        reason="Default file mode exposes private keys before chmod runs.",
        suggestion="Open the temporary file exclusively with mode 0o600.",
        fix=fix,
    )


def test_single_line_fix_emits_committable_suggestion_when_verified_preserving_indentation() -> (
    None
):
    # Unverified finding keeps fix in a fenced code block so approximate anchors stay safe.
    unverified = format_inline_review_comment(_finding())
    assert "```suggestion" not in unverified.body
    assert "```python\n" in unverified.body

    # Explicitly verified single-line replacement emits ```suggestion without start_line.
    comment = format_inline_review_comment(_finding(), start_line=42, end_line=42)
    assert comment.path == "src/github_/manifest.py"
    assert comment.start_line is None
    assert comment.line == 42
    assert comment.side == "RIGHT"
    assert "🔴 **Critical** `github_/manifest.py:42`" in comment.body
    assert (
        "```suggestion\n        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n```"
        in comment.body
    )
    assert 'Reply "<strong>fix it for me</strong>"' in comment.body
    assert "In file @src/github_/manifest.py around line 42:" in comment.body

    meta = extract_openrabbit_comment_meta(comment.body)
    assert meta is not None
    assert meta.file == "src/github_/manifest.py"
    assert meta.line == 42
    assert meta.severity == "critical"
    assert meta.category == "security"


def test_multiline_fix_requires_explicit_start_line_or_falls_back_to_code_fence() -> None:
    multiline_fix = "        if token is None:\n            raise ValueError('missing')"
    f = _finding(fix=multiline_fix)

    # Without start_line, multi-line fix must NOT emit ```suggestion (prevents line corruption).
    single_anchor = format_inline_review_comment(f)
    assert "```suggestion" not in single_anchor.body
    assert "```python\n" + multiline_fix + "\n```" in single_anchor.body

    # With verified start_line..end_line span, multi-line ```suggestion IS emitted.
    span_anchor = format_inline_review_comment(f, start_line=40, end_line=42)
    assert span_anchor.start_line == 40
    assert span_anchor.line == 42
    assert "```suggestion\n" + multiline_fix + "\n```" in span_anchor.body
    meta = extract_openrabbit_comment_meta(span_anchor.body)
    assert meta is not None
    assert meta.start_line == 40


def test_metadata_escapes_html_comment_terminators_and_fences_backticks() -> None:
    tricky = Finding(
        severity=Severity.medium,
        category="bug",
        file="src/parser--v2.py",
        line=12,
        confidence=0.8,
        title="Handle --> sequence and ```fences``` safely",
        reason="Raw --> or ``` inside markdown breaks rendering.",
        suggestion="Escape HTML comment markers.",
        fix="x = '```'",
    )
    comment = format_inline_review_comment(tricky)
    meta_line = comment.body.splitlines()[-1]
    assert meta_line.startswith("<!-- openrabbit-meta: ")
    assert meta_line.endswith(" -->")
    assert "-->" not in meta_line[:-4]
    meta = extract_openrabbit_comment_meta(comment.body)
    assert meta is not None
    assert meta.file == "src/parser--v2.py"
    assert "-->" in meta.title
    # Code block with ``` inside fix falls back to ````python fence instead of ```suggestion.
    assert "````python\nx = '```'\n````" in comment.body


@pytest.mark.asyncio
async def test_publisher_supports_injected_client_and_routes_unanchored_findings() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": 501,
                "body": "ok",
                "state": "COMMENTED",
                "html_url": "https://github.com/o/r/pull/9#pullrequestreview-501",
            },
        )

    in_diff = RankedFinding(finding=_finding(file="src/a.py", line=10), score=3.8)
    out_of_diff = RankedFinding(finding=_finding(file="src/b.py", line=99), score=3.5)

    async with GitHubClient(token="ghs_app", transport=httpx.MockTransport(handler)) as client:
        pub = GitHubPublisher(owner="o", repo="r", client=client)
        await pub.publish(
            pr_number=9,
            ranked=[in_diff, out_of_diff],
            head_sha="a" * 40,
            valid_diff_lines={"src/a.py": {9, 10, 11}, "src/b.py": {1, 2}},
        )

    sent = captured["payload"]
    assert isinstance(sent, dict)
    comments = sent["comments"]
    assert isinstance(comments, list)
    assert len(comments) == 1
    assert comments[0]["path"] == "src/a.py"
    assert comments[0]["line"] == 10
    assert "File-Level / Outside-Diff Findings" in str(sent["body"])
    assert "`src/b.py:99`" in str(sent["body"])
    assert "```suggestion" not in str(sent["body"])
