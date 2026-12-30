"""Unit and integration tests for Graphite-style Stacked PR detection & slice diffing (OP-203)."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime

from github_.diff import parse_patch
from github_.models import (
    CommitInfo,
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestRef,
    PullRequestSummary,
    User,
)
from github_.pr import ParsedFile, PullRequestPayload
from github_.stacks import (
    build_stack_graph,
    compute_incremental_pr_slice,
    detect_pr_stack,
    render_stack_markdown,
    render_stack_mermaid,
)
from github_.walkthrough import build_walkthrough_v2, render_walkthrough_v2_sections


def _make_ref(
    ref: str,
    sha: str,
    *,
    repo_id: int = 100,
    repo_full_name: str = "acme/api",
) -> PullRequestRef:
    return PullRequestRef.model_validate(
        {
            "label": f"{repo_full_name.split('/', 1)[0]}:{ref}",
            "ref": ref,
            "sha": sha,
            "repo": {"id": repo_id, "full_name": repo_full_name},
        }
    )


def _make_pr_summary(
    number: int,
    *,
    title: str,
    base_ref: str,
    head_ref: str,
    base_sha: str = "aaa0000",
    head_sha: str = "bbb1111",
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    head_repo_id: int = 100,
    head_repo_name: str = "acme/api",
) -> PullRequest:
    now = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
    return PullRequest(
        number=number,
        title=title,
        state="closed" if (state == "closed" or merged) else "open",
        draft=draft,
        merged=merged,
        merged_at=now if merged else None,
        user=User(id=1, login="alice"),
        head=_make_ref(head_ref, head_sha, repo_id=head_repo_id, repo_full_name=head_repo_name),
        base=_make_ref(base_ref, base_sha, repo_id=100, repo_full_name="acme/api"),
        created_at=now,
        updated_at=now,
        html_url=f"https://github.com/acme/api/pull/{number}",
    )


def test_linear_and_fanout_stack_detection_markdown_and_mermaid() -> None:
    pr_101 = _make_pr_summary(
        101,
        title="Part 1: Database schema",
        base_ref="main",
        head_ref="feat/db",
        head_sha="sha101",
    )
    pr_102 = _make_pr_summary(
        102,
        title="Part 2: Repository layer",
        base_ref="feat/db",
        head_ref="feat/repo",
        base_sha="sha101",
        head_sha="sha102",
    )
    pr_103 = _make_pr_summary(
        103,
        title="Part 3A: REST endpoints",
        base_ref="feat/repo",
        head_ref="feat/rest",
        base_sha="sha102",
        head_sha="sha103",
    )
    pr_104 = _make_pr_summary(
        104,
        title="Part 3B: GraphQL resolvers",
        base_ref="feat/repo",
        head_ref="feat/graphql",
        base_sha="sha102",
        head_sha="sha104",
    )
    standalone = _make_pr_summary(
        105,
        title="Unrelated docs fix",
        base_ref="main",
        head_ref="docs/readme",
    )

    all_prs: list[PullRequestSummary] = [pr_101, pr_102, pr_103, pr_104, standalone]
    graph = build_stack_graph(all_prs, default_branch="main", default_repo="acme/api")

    ctx_101 = graph.context_for(101)
    assert ctx_101 is not None
    assert ctx_101.is_stacked is True
    assert ctx_101.readiness == "ready_in_stack"
    assert ctx_101.position_in_chain == 1
    assert ctx_101.chain_depth == 3
    assert [d.number for d in ctx_101.descendants] == [102, 103, 104]

    ctx_102 = detect_pr_stack(pr_102, all_prs, default_repo="acme/api")
    assert ctx_102.readiness == "blocked_by_parent"
    assert ctx_102.position_in_chain == 2
    assert ctx_102.chain_depth == 3
    assert ctx_102.blocking_ancestors == (101,)
    assert [a.number for a in ctx_102.ancestors] == [101]
    assert [d.number for d in ctx_102.descendants] == [103, 104]

    md = render_stack_markdown(ctx_102, include_mermaid=True)
    assert "### Stacked PRs (2/3 in stack)" in md
    assert "👉 **[#102]" in md
    assert "*(this PR)*" in md
    assert "```mermaid" in md

    mermaid = render_stack_mermaid(ctx_102)
    assert mermaid is not None
    assert "TRUNK --> PR101" in mermaid
    assert "PR101 --> PR102" in mermaid
    assert "PR102 --> PR103" in mermaid
    assert "PR102 --> PR104" in mermaid

    ctx_standalone = graph.context_for(105)
    assert ctx_standalone is not None
    assert ctx_standalone.is_stacked is False
    assert ctx_standalone.readiness == "standalone"
    assert render_stack_markdown(ctx_standalone) == ""


def test_draft_parent_merged_parent_closed_unmerged_cross_fork_spoof_and_cycles() -> None:
    # 1. Closed-without-merge PR #90 on `feat/base` must lose to active draft PR #91
    abandoned = _make_pr_summary(
        90,
        title="Abandoned attempt",
        base_ref="main",
        head_ref="feat/base",
        state="closed",
        merged=False,
    )
    # 2. Cross-fork attacker PR #92 with same branch name `feat/base` must NOT link as parent!
    fork_spoof = _make_pr_summary(
        92,
        title="Fork spoof",
        base_ref="main",
        head_ref="feat/base",
        head_repo_id=999,
        head_repo_name="attacker/api",
    )
    draft_parent = _make_pr_summary(
        91,
        title="Active draft parent",
        base_ref="main",
        head_ref="feat/base",
        draft=True,
    )
    child = _make_pr_summary(
        93,
        title="Child of draft",
        base_ref="feat/base",
        head_ref="feat/child",
    )

    ctx_child = detect_pr_stack(
        child,
        [abandoned, fork_spoof, draft_parent, child],
        default_repo="acme/api",
    )
    assert ctx_child.parent_pr_number == 91
    assert ctx_child.readiness == "parent_draft"

    # If ONLY the fork spoof exists on `feat/base`, child must NOT link to the fork PR
    ctx_no_spoof = detect_pr_stack(child, [fork_spoof, child], default_repo="acme/api")
    assert ctx_no_spoof.parent_pr_number is None
    assert ctx_no_spoof.untracked_base_branch == "feat/base"

    # 3. Merged parent signals retarget needed
    merged_parent = _make_pr_summary(
        94,
        title="Merged parent",
        base_ref="main",
        head_ref="feat/merged",
        merged=True,
    )
    after_merge_child = _make_pr_summary(
        95,
        title="Needs retarget",
        base_ref="feat/merged",
        head_ref="feat/next",
    )
    ctx_retarget = detect_pr_stack(
        after_merge_child,
        [merged_parent, after_merge_child],
        default_repo="acme/api",
    )
    assert ctx_retarget.readiness == "parent_merged_retarget_needed"
    assert "retarget" in ctx_retarget.to_markdown().lower()

    # 4. Circular base/head cycle terminates cleanly
    cyc_a = _make_pr_summary(201, title="Cycle A", base_ref="branch-b", head_ref="branch-a")
    cyc_b = _make_pr_summary(202, title="Cycle B", base_ref="branch-a", head_ref="branch-b")
    ctx_cycle = detect_pr_stack(cyc_a, [cyc_a, cyc_b], default_repo="acme/api")
    assert ctx_cycle.has_cycle is True
    assert ctx_cycle.readiness == "cycle_detected"
    assert "Cycle detected" in ctx_cycle.to_markdown()


def test_compute_incremental_pr_slice_strips_inherited_commits_files_and_hunks() -> None:
    parent_pr = _make_pr_summary(
        301,
        title="Parent PR",
        base_ref="main",
        head_ref="feat/p1",
        head_sha="sha_p1",
    )
    # Child PR was opened targeting `main` while carrying Parent PR's commits and files
    child_pr = _make_pr_summary(
        302,
        title="Child PR",
        base_ref="main",
        head_ref="feat/p2",
        head_sha="sha_p2",
    )

    c1 = PullRequestCommit(sha="c_parent_1", commit=CommitInfo(message="feat: add schema"))
    c2 = PullRequestCommit(sha="c_child_2", commit=CommitInfo(message="feat: add endpoint"))

    inherited_patch = "@@ -0,0 +1,2 @@\n+class Schema:\n+    id: int\n"
    parent_schema = ParsedFile(
        file=PullRequestFile(
            sha="blob_schema",
            filename="src/schema.py",
            status="added",
            additions=2,
            deletions=0,
            changes=2,
            patch=inherited_patch,
        ),
        hunks=parse_patch(inherited_patch),
        source_text="class Schema:\n    id: int\n",
    )

    parent_service_patch = "@@ -0,0 +1,3 @@\n+def get_item():\n+    return 1\n+\n"
    parent_service = ParsedFile(
        file=PullRequestFile(
            sha="blob_svc_v1",
            filename="src/service.py",
            status="added",
            additions=3,
            deletions=0,
            changes=3,
            patch=parent_service_patch,
        ),
        hunks=parse_patch(parent_service_patch),
        source_text="def get_item():\n    return 1\n\n",
    )

    # Child inherits src/schema.py unchanged, extends src/service.py with create_item(), and adds src/api.py
    child_service_text = "def get_item():\n    return 1\n\ndef create_item():\n    return 2\n"
    child_service_patch = (
        "@@ -0,0 +1,5 @@\n+def get_item():\n+    return 1\n+\n"
        "+def create_item():\n+    return 2\n"
    )
    child_service = ParsedFile(
        file=PullRequestFile(
            sha="blob_svc_v2",
            filename="src/service.py",
            status="added",
            additions=5,
            deletions=0,
            changes=5,
            patch=child_service_patch,
        ),
        hunks=parse_patch(child_service_patch),
        source_text=child_service_text,
    )

    child_api_patch = "@@ -0,0 +1,2 @@\n+def route():\n+    return create_item()\n"
    child_api = ParsedFile(
        file=PullRequestFile(
            sha="blob_api",
            filename="src/api.py",
            status="added",
            additions=2,
            deletions=0,
            changes=2,
            patch=child_api_patch,
        ),
        hunks=parse_patch(child_api_patch),
        source_text="def route():\n    return create_item()\n",
    )

    parent_payload = PullRequestPayload(
        pull_request=parent_pr,
        files=[parent_schema, parent_service],
        commits=[c1],
    )
    child_payload = PullRequestPayload(
        pull_request=child_pr,
        files=[parent_schema, child_service, child_api],
        commits=[c1, c2],
    )

    pr_slice = compute_incremental_pr_slice(child_payload, parent_payload)
    assert pr_slice.inherited_commit_shas == ("c_parent_1",)
    assert [c.sha for c in pr_slice.sliced_payload.commits] == ["c_child_2"]
    assert pr_slice.excluded_inherited_files == ("src/schema.py",)
    assert pr_slice.sliced_shared_files == ("src/service.py",)
    assert [f.path for f in pr_slice.sliced_payload.files] == ["src/service.py", "src/api.py"]

    sliced_svc = pr_slice.sliced_payload.files[0]
    added_texts = [dl.text for h in sliced_svc.hunks for dl in h.lines if dl.kind == "addition"]
    assert "def create_item():" in added_texts
    assert "def get_item():" not in added_texts
    assert pr_slice.lines_saved >= 4


def test_walkthrough_v2_renders_stack_navigation_and_fresh_import() -> None:
    p1 = _make_pr_summary(401, title="Base PR", base_ref="main", head_ref="feat/a")
    p2 = _make_pr_summary(402, title="Top PR", base_ref="feat/a", head_ref="feat/b")
    ctx = detect_pr_stack(p2, [p1, p2], default_repo="acme/api")

    patch_str = "@@ -0,0 +1,2 @@\n+def hello():\n+    return 'hi'\n"
    payload = PullRequestPayload(
        pull_request=p2,
        files=[
            ParsedFile(
                file=PullRequestFile(
                    filename="src/hello.py",
                    status="added",
                    additions=2,
                    deletions=0,
                    changes=2,
                    patch=patch_str,
                ),
                hunks=parse_patch(patch_str),
            )
        ],
        commits=[],
    )
    wt = build_walkthrough_v2(payload, stack_context=ctx)
    rendered = "\n".join(render_walkthrough_v2_sections(wt.as_dict()))
    assert "### Stacked PRs (2/2 in stack)" in rendered
    assert "#401" in rendered
    assert "👉 **[#402]" in rendered

    proc = subprocess.run(
        [sys.executable, "-c", "import github_; assert hasattr(github_, 'detect_pr_stack')"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
