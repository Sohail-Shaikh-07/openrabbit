"""Unit and integration tests for analytics.executive_status (OP-204)."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

import analytics
from analytics import (
    COMMIT_FOCUS_CATEGORIES,
    ActivityCommitInput,
    ActivityPullRequestInput,
    ReleaseRefRecord,
    build_executive_status_report,
    classify_commit_focus,
    classify_release_refs,
    estimate_commit_person_minutes,
    infer_workstream_areas,
    matches_release_ref,
    normalize_git_ref,
    partition_by_release_windows,
    refine_executive_report_with_llm,
    render_executive_status_markdown,
    summarize_commits,
)


def test_fresh_process_analytics_import_and_lazy_exports() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import agents, analytics, github_; "
            "assert callable(analytics.build_executive_status_report)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "build_executive_status_report" in dir(analytics)
    with pytest.raises(AttributeError):
        _ = analytics.non_existent_attr  # type: ignore[attr-defined]


def test_normalize_and_matches_release_ref_patterns() -> None:
    assert normalize_git_ref("refs/tags/v2.3.0") == ("v2.3.0", "tag")
    assert normalize_git_ref("refs/heads/release/2.3") == ("release/2.3", "branch")
    assert normalize_git_ref("refs/remotes/origin/release/2.3") == ("release/2.3", "branch")
    assert normalize_git_ref("v2.3.0\nmalicious") == ("", "unknown")

    # Default patterns
    assert matches_release_ref("refs/tags/v2.3.0") is True
    assert matches_release_ref("refs/heads/release/2026/q4") is True
    assert matches_release_ref("refs/heads/feature/op-204") is False

    # Strict provenance when refs/tags/ or refs/heads/ prefix is configured
    assert matches_release_ref("refs/tags/v1.0.0", ["refs/tags/v*"]) is True
    assert matches_release_ref("v1.0.0", ["refs/tags/v*"], ref_kind="tag") is True
    assert matches_release_ref("refs/heads/v1.0.0", ["refs/tags/v*"]) is False
    assert matches_release_ref("v1.0.0", ["refs/tags/v*"], ref_kind="unknown") is False

    assert matches_release_ref("refs/heads/release/1.0", ["refs/heads/release/*"]) is True
    assert matches_release_ref("refs/tags/release/1.0", ["refs/heads/release/*"]) is False


def test_classify_release_refs_orders_chronologically_and_semver_ties() -> None:
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    refs = [
        ReleaseRefRecord(ref_name="refs/tags/v2.10.0", released_at=t1, target_sha="sha210"),
        ReleaseRefRecord(ref_name="refs/tags/v2.2.0", released_at=t1, target_sha="sha22"),
        ReleaseRefRecord(ref_name="refs/heads/feature/wip", released_at=t0, target_sha="shawip"),
        ReleaseRefRecord(ref_name="refs/tags/v2.1.0", released_at=t0, target_sha="sha21"),
    ]
    ordered = classify_release_refs(refs, ["v*"])
    assert [r.short_name for r in ordered] == ["v2.1.0", "v2.2.0", "v2.10.0"]


def test_classify_commit_focus_all_categories() -> None:
    assert classify_commit_focus("feat(analytics): build status engine") == "feature"
    assert classify_commit_focus("fix(github): handle empty diff hunk") == "bugfix"
    assert classify_commit_focus("fix(auth): mitigate CVE-2026-12345 token bypass") == "security"
    assert classify_commit_focus("sec(iac): enforce non-root container check") == "security"
    assert classify_commit_focus("refactor(rag): simplify chunk merging") == "refactor"
    assert classify_commit_focus("test(stacks): cover cyclic PR graphs") == "testing"
    assert classify_commit_focus("docs(readme): add configuration examples") == "docs"
    assert classify_commit_focus("ci(smoke): raise macos-15 timeout") == "infra"

    # File-profile fallbacks (including co-located Go/TS tests under src/)
    assert (
        classify_commit_focus(
            "Update assertions for button states",
            changed_files=("src/components/Button.test.tsx", "src/pkg/handler_test.go"),
        )
        == "testing"
    )
    assert (
        classify_commit_focus(
            "Refresh release overview",
            changed_files=("docs/architecture.md", "README.md"),
        )
        == "docs"
    )
    assert (
        classify_commit_focus(
            "Pin dependencies",
            changed_files=("poetry.lock", "pyproject.toml"),
        )
        == "infra"
    )
    assert set(COMMIT_FOCUS_CATEGORIES) == {
        "feature",
        "bugfix",
        "security",
        "refactor",
        "testing",
        "docs",
        "infra",
    }


def test_estimate_commit_person_minutes_discounts_lockfiles_and_merge_commits() -> None:
    lockfile_mins = estimate_commit_person_minutes(
        additions=15_000,
        deletions=12_000,
        changed_files=("package-lock.json",),
        focus_category="infra",
    )
    source_mins = estimate_commit_person_minutes(
        additions=600,
        deletions=150,
        changed_files=("src/security_engine/iac.py", "src/agents/security.py"),
        focus_category="security",
    )
    merge_mins = estimate_commit_person_minutes(
        additions=400,
        deletions=50,
        changed_files=("src/api/server.py",),
        is_merge_commit=True,
    )
    assert merge_mins == 5
    # A 600-line multi-file security module change should require high effort, while
    # a 27,000-line pure lockfile regeneration stays bounded and discounted.
    assert source_mins >= 150
    assert lockfile_mins < 200


def test_infer_workstream_areas_defaults_and_custom_rules() -> None:
    areas = infer_workstream_areas(
        (
            "src/security_engine/quality_gates.py",
            "src/github_/check_runs.py",
            ".github/workflows/ci.yml",
            ".openrabbit/approvability.md",
        )
    )
    assert areas == ("security_engine", "github", "ci-and-infra", "governance-policies")

    custom = infer_workstream_areas(
        ("src/security_engine/iac.py", "web/src/App.tsx"),
        area_rules={"AppSec": ("src/security_engine/**",), "Dashboard": ("web/**",)},
    )
    assert custom == ("AppSec", "Dashboard")
    assert infer_workstream_areas((), fallback_scope="billing") == ("billing",)
    assert infer_workstream_areas(()) == ("uncategorized",)


def test_build_executive_status_report_squash_dedup_and_shipped_vs_all_modes() -> None:
    base = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    period_start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    period_end = datetime(2026, 12, 30, 0, 0, tzinfo=UTC)

    # Previous period activity (for delta comparison)
    prev_commit = ActivityCommitInput(
        sha="0000prev111",
        message="feat(rag): index symbols (#350)",
        authored_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
        author_login="alice",
        author_name="Alice Chen",
        is_landed=True,
        pull_request_number=350,
        changed_files=("src/rag/code_graph.py",),
        additions=120,
        deletions=20,
    )

    # Current period: PR #375 has 2 unlanded feature-branch commits + 1 landed squash commit on main,
    # plus 1 unmerged WIP commit on another feature branch and 1 dependabot commit.
    commits = [
        prev_commit,
        ActivityCommitInput(
            sha="aaaa1111",
            message="feat(stacks): add stack graph parser",
            authored_at=base,
            author_login="alice",
            author_name="Alice Chen",
            branch="feature/op-203",
            is_landed=False,
            pull_request_number=375,
            changed_files=("src/github_/stacks.py",),
            additions=400,
            deletions=10,
        ),
        ActivityCommitInput(
            sha="bbbb2222",
            message="test(stacks): add cycle tests",
            authored_at=base + timedelta(hours=2),
            author_login="alice",
            author_name="Alice Chen",
            branch="feature/op-203",
            is_landed=False,
            pull_request_number=375,
            changed_files=("tests/github_/test_stacks.py",),
            additions=250,
            deletions=0,
        ),
        ActivityCommitInput(
            sha="cccc3333",
            message="feat(op-203): stacked PR awareness (#375)",
            authored_at=base + timedelta(hours=4),
            author_login="alice",
            author_name="Alice Chen",
            branch="main",
            is_landed=True,
            pull_request_number=375,
            changed_files=("src/github_/stacks.py", "tests/github_/test_stacks.py"),
            additions=650,
            deletions=10,
        ),
        ActivityCommitInput(
            sha="dddd4444",
            message="feat(analytics): draft status prototype",
            authored_at=base + timedelta(days=2),
            author_login="bob",
            author_name="Bob Patel",
            branch="feature/wip",
            is_landed=False,
            changed_files=("src/analytics/executive_status.py",),
            additions=90,
            deletions=5,
        ),
        ActivityCommitInput(
            sha="eeee5555",
            message="chore(deps): bump httpx",
            authored_at=base + timedelta(days=1),
            author_login="dependabot[bot]",
            branch="main",
            is_landed=True,
            changed_files=("poetry.lock",),
            additions=80,
            deletions=80,
        ),
    ]
    prs = [
        ActivityPullRequestInput(
            number=350,
            title="Index symbols",
            author_login="alice",
            created_at=datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
            merged_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            merged=True,
            merge_commit_sha="0000prev111",
            changed_files=("src/rag/code_graph.py",),
            additions=120,
            deletions=20,
        ),
        ActivityPullRequestInput(
            number=375,
            title="Stacked PR awareness",
            author_login="alice",
            created_at=base - timedelta(hours=1),
            merged_at=base + timedelta(hours=4),
            merged=True,
            merge_commit_sha="cccc3333",
            commit_shas=("aaaa1111", "bbbb2222"),
            changed_files=("src/github_/stacks.py", "tests/github_/test_stacks.py"),
            additions=650,
            deletions=10,
        ),
    ]
    releases = [
        ReleaseRefRecord(
            ref_name="refs/tags/v2.2.0",
            released_at=base + timedelta(days=1),
        ),
        # Future release outside [period_start, period_end) must not leak into this report
        ReleaseRefRecord(
            ref_name="refs/tags/v2.3.0",
            released_at=period_end + timedelta(days=2),
        ),
    ]

    all_report = build_executive_status_report(
        repository="Sohail-Shaikh-07/openrabbit",
        commits=commits,
        pull_requests=prs,
        release_refs=releases,
        period_start=period_start,
        period_end=period_end,
        effort_mode="all",
        release_ref_patterns=["v*"],
    )
    shipped_report = build_executive_status_report(
        repository="Sohail-Shaikh-07/openrabbit",
        commits=commits,
        pull_requests=prs,
        release_refs=releases,
        period_start=period_start,
        period_end=period_end,
        effort_mode="shipped",
        release_ref_patterns=["v*"],
    )

    # Dependabot excluded by default; 4 human commits tracked, 1 squash-deduplicated shipped unit!
    assert all_report.total_commits == 4
    assert all_report.shipped_units == 1
    assert shipped_report.shipped_units == 1
    assert shipped_report.merged_pr_count == 1
    assert shipped_report.matched_release_refs == ("v2.2.0",)
    assert shipped_report.estimated_person_minutes < all_report.estimated_person_minutes
    # Bob has only unlanded WIP commits, so Bob appears in "all" contributors but not "shipped"
    assert [c.author_login for c in all_report.contributors] == ["alice", "bob"]
    assert [c.author_login for c in shipped_report.contributors] == ["alice"]
    assert shipped_report.comparison is not None
    assert shipped_report.comparison.previous_merged_prs == 1
    assert shipped_report.comparison.person_minutes_delta_pct is not None

    # Release windows: cccc3333 landed before v2.2.0 -> attributed to v2.2.0, never v2.3.0
    assert len(shipped_report.release_windows) == 1
    assert shipped_report.release_windows[0].short_ref == "v2.2.0"
    assert shipped_report.release_windows[0].commit_shas == ("cccc3333",)

    # Area filtering by UUIDv5 area_id scopes totals cleanly
    github_area = next(a for a in all_report.areas if a.name == "github")
    scoped = build_executive_status_report(
        repository="Sohail-Shaikh-07/openrabbit",
        commits=commits,
        pull_requests=prs,
        release_refs=releases,
        period_start=period_start,
        period_end=period_end,
        effort_mode="shipped",
        area_filter=github_area.area_id,
    )
    assert len(scoped.areas) == 1
    assert scoped.areas[0].name == "github"


def test_shipped_mode_unavailable_yields_zero_without_falling_back_to_all() -> None:
    start = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
    unlanded_only = [
        ActivityCommitInput(
            sha="wip12345",
            message="feat(web): prototype dashboard",
            authored_at=start + timedelta(days=1),
            author_login="dev1",
            branch="feature/web",
            is_landed=False,
            changed_files=("web/src/main.tsx",),
            additions=200,
            deletions=10,
        )
    ]
    report = build_executive_status_report(
        repository="org/repo",
        commits=unlanded_only,
        period_start=start,
        period_end=end,
        effort_mode="shipped",
    )
    assert report.total_commits == 1
    assert report.shipped_units == 0
    assert report.estimated_person_minutes == 0
    assert report.shipped_person_minutes == 0
    assert report.tracked_person_minutes > 0
    assert "0 landed shipped units" in report.executive_summary


def test_pr_only_inputs_and_disabled_status_and_validation_bounds() -> None:
    start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="strictly after"):
        build_executive_status_report(
            repository="org/repo",
            period_start=end,
            period_end=start,
        )
    with pytest.raises(ValueError, match="366 days"):
        build_executive_status_report(
            repository="org/repo",
            period_start=start,
            period_end=start + timedelta(days=367),
        )

    disabled = build_executive_status_report(
        repository="org/repo",
        period_start=start,
        period_end=end,
        status_summaries_enabled=False,
    )
    assert disabled.enabled is False
    assert disabled.total_commits == 0
    assert "disabled" in render_executive_status_markdown(disabled)

    prs = [
        ActivityPullRequestInput(
            number=10,
            title="fix(security): harden token check",
            author_login="secdev",
            created_at=start - timedelta(days=4),
            merged_at=start - timedelta(days=3),
            merged=True,
            changed_files=("src/security_engine/secrets.py",),
            additions=80,
            deletions=15,
        ),
        ActivityPullRequestInput(
            number=11,
            title="feat(security): add quality gate",
            author_login="secdev",
            created_at=start + timedelta(days=1),
            merged_at=start + timedelta(days=2),
            merged=True,
            changed_files=("src/security_engine/quality_gates.py",),
            additions=300,
            deletions=25,
        ),
    ]
    pr_report = build_executive_status_report(
        repository="org/repo",
        pull_requests=prs,
        period_start=start,
        period_end=end,
        effort_mode="all",
    )
    assert pr_report.merged_pr_count == 1
    assert pr_report.comparison is not None
    assert pr_report.comparison.previous_person_minutes > 0
    assert pr_report.comparison.person_minutes_delta_pct is not None


def test_partition_by_release_windows_includes_unreleased_without_duplication() -> None:
    t1 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    releases = classify_release_refs(
        [
            ReleaseRefRecord(ref_name="refs/tags/v1.0.0", released_at=t1),
            ReleaseRefRecord(ref_name="refs/tags/v1.0.0-alias", released_at=t1),
            ReleaseRefRecord(ref_name="refs/tags/v1.1.0", released_at=t2),
        ],
        ["v*"],
    )
    commits = summarize_commits(
        [
            ActivityCommitInput(
                sha="c1",
                message="feat: initial release",
                authored_at=t1 - timedelta(hours=1),
                author_login="alice",
                is_landed=True,
            ),
            ActivityCommitInput(
                sha="c2",
                message="fix: patch after 1.0",
                authored_at=t1 + timedelta(days=2),
                author_login="alice",
                is_landed=True,
            ),
            ActivityCommitInput(
                sha="c3",
                message="feat: post 1.1 trunk work",
                authored_at=t2 + timedelta(days=1),
                author_login="bob",
                is_landed=True,
            ),
        ],
        release_refs=releases,
        release_ref_patterns=["v*"],
    )
    windows = partition_by_release_windows(commits, releases)
    all_window_shas = [sha for w in windows for sha in w.commit_shas]
    assert all_window_shas == ["c1", "c2", "c3"]
    assert windows[-1].is_unreleased is True
    assert windows[-1].short_ref == "unreleased"


@pytest.mark.asyncio
async def test_llm_refinement_and_markdown_sanitization() -> None:
    start = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
    commits = [
        ActivityCommitInput(
            sha="bad12345",
            message="feat: add widget | <script>alert(1)</script> <!-- hidden -->",
            authored_at=start + timedelta(hours=3),
            author_login="mallory|admin",
            is_landed=True,
            changed_files=("src/api/server.py",),
            additions=45,
            deletions=5,
        )
    ]
    report = build_executive_status_report(
        repository="org/repo<script>",
        commits=commits,
        period_start=start,
        period_end=end,
    )
    md = render_executive_status_markdown(report)
    assert "<script>" not in md
    assert "&lt;script&gt;" in md
    assert "mallory\\|admin" in md

    class _StubLLM:
        def __init__(self, reply: str, *, fail: bool = False) -> None:
            self.reply = reply
            self.fail = fail
            self.last_prompt = ""

        async def generate(self, prompt: str) -> str:
            self.last_prompt = prompt
            if self.fail:
                raise RuntimeError("offline")
            return self.reply

    failing_llm = _StubLLM("", fail=True)
    fallback_report = await refine_executive_report_with_llm(report, failing_llm)
    assert fallback_report.llm_refined is False
    assert "<untrusted_activity_data>" in failing_llm.last_prompt

    good_llm = _StubLLM(
        "Shipped 1 API feature commit by 1 contributor (~35 person-minutes) with<b>out</b> regressions."
    )
    refined = await refine_executive_report_with_llm(report, good_llm)
    assert refined.llm_refined is True
    assert "<b>" not in refined.executive_summary
    payload = refined.to_dict()
    assert payload["llm_refined"] is True
    assert payload["total_commits"] == 1
