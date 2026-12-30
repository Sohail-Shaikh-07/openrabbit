"""Graphite-style Stacked PR detection, incremental slice diffing, and stack trees (OP-203).

Provides first-class stacked pull request intelligence inspired by Graphite,
CodeRabbit, and Macroscope:

1. **Stack Dependency Graph (:class:`StackGraph`, :func:`build_stack_graph`)**:
   - Links open and merged pull requests where ``child.base.ref == parent.head.ref``
     with cross-fork repository provenance validation so fork PRs sharing a
     branch name cannot spoof stack parent edges.
   - Detects cycles safely without recursion blowups, resolves full ancestor
     chains, fan-out sibling branches, and topological merge order, and reports
     stack merge readiness (``ready_in_stack``, ``blocked_by_parent``,
     ``parent_draft``, ``parent_merged_retarget_needed``, ``cycle_detected``,
     or ``standalone``).
2. **Incremental Slice Diffing (:func:`compute_incremental_pr_slice`)**:
   - Isolates a child PR's net-new commits and file/hunk changes against its
     parent PR so review agents never emit duplicate findings on code inherited
     from an unmerged parent PR.
3. **Sanitized Stack Tree & Mermaid Rendering (:func:`render_stack_markdown`,
   :func:`render_stack_mermaid`)**:
   - Produces Graphite-style indented stack navigation Markdown and GitHub-safe
     Mermaid ``flowchart TD`` dependency diagrams highlighting the active PR.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from github_.diff import Hunk, parse_patch
from github_.models import PullRequestCommit, PullRequestRef, PullRequestSummary
from github_.pr import ParsedFile, PullRequestPayload

StackReadiness = Literal[
    "standalone",
    "ready_in_stack",
    "blocked_by_parent",
    "parent_draft",
    "parent_merged_retarget_needed",
    "cycle_detected",
]
StackNodeState = Literal["open", "draft", "merged", "closed"]

_DEFAULT_TRUNK_BRANCHES: frozenset[str] = frozenset({"main", "master", "develop", "trunk"})


@dataclass(frozen=True)
class StackNode:
    """One pull request node inside a repository stack graph."""

    number: int
    title: str
    author_login: str
    head_ref: str
    head_sha: str
    base_ref: str
    state: StackNodeState
    html_url: str
    parent_number: int | None = None
    child_numbers: tuple[int, ...] = ()

    @property
    def is_merged(self) -> bool:
        return self.state == "merged"

    @property
    def is_draft(self) -> bool:
        return self.state == "draft"

    @property
    def is_open_ready(self) -> bool:
        return self.state == "open"

    def as_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "author_login": self.author_login,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "base_ref": self.base_ref,
            "state": self.state,
            "html_url": self.html_url,
            "parent_number": self.parent_number,
            "child_numbers": list(self.child_numbers),
        }


@dataclass(frozen=True)
class StackContext:
    """Resolved stack position, dependency chain, and readiness for one target PR."""

    pr_number: int
    trunk_branch: str
    is_stacked: bool
    readiness: StackReadiness
    position_in_chain: int
    chain_depth: int
    root_pr_number: int
    parent_pr_number: int | None
    ancestors: tuple[StackNode, ...]
    descendants: tuple[StackNode, ...]
    stack_nodes: tuple[StackNode, ...]
    blocking_ancestors: tuple[int, ...] = ()
    untracked_base_branch: str | None = None
    has_cycle: bool = False

    def to_markdown(self, *, include_mermaid: bool = False) -> str:
        return render_stack_markdown(self, include_mermaid=include_mermaid)

    def to_mermaid(self) -> str | None:
        return render_stack_mermaid(self)

    def as_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "trunk_branch": self.trunk_branch,
            "is_stacked": self.is_stacked,
            "readiness": self.readiness,
            "position_in_chain": self.position_in_chain,
            "chain_depth": self.chain_depth,
            "root_pr_number": self.root_pr_number,
            "parent_pr_number": self.parent_pr_number,
            "blocking_ancestors": list(self.blocking_ancestors),
            "untracked_base_branch": self.untracked_base_branch,
            "has_cycle": self.has_cycle,
            "ancestors": [n.as_dict() for n in self.ancestors],
            "descendants": [n.as_dict() for n in self.descendants],
            "stack_nodes": [n.as_dict() for n in self.stack_nodes],
            "markdown": self.to_markdown(include_mermaid=False),
            "mermaid": self.to_mermaid(),
        }


@dataclass(frozen=True)
class StackedPRSlice:
    """Incremental PR slice isolating child-only changes from its parent PR."""

    sliced_payload: PullRequestPayload
    parent_pr_number: int
    inherited_commit_shas: tuple[str, ...]
    excluded_inherited_files: tuple[str, ...]
    sliced_shared_files: tuple[str, ...]
    lines_saved: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.sliced_payload.number,
            "parent_pr_number": self.parent_pr_number,
            "remaining_files": [f.path for f in self.sliced_payload.files],
            "remaining_commits": [c.sha for c in self.sliced_payload.commits],
            "inherited_commit_shas": list(self.inherited_commit_shas),
            "excluded_inherited_files": list(self.excluded_inherited_files),
            "sliced_shared_files": list(self.sliced_shared_files),
            "lines_saved": self.lines_saved,
        }


# ---------------------------------------------------------------------------
# Stack Graph Construction & Provenance Validation
# ---------------------------------------------------------------------------


def _classify_pr_state(pr: PullRequestSummary) -> StackNodeState:
    merged_flag = bool(getattr(pr, "merged", False)) or pr.merged_at is not None
    if merged_flag:
        return "merged"
    if pr.state == "closed":
        return "closed"
    if pr.draft:
        return "draft"
    return "open"


def _repo_qualifier(ref: PullRequestRef, default_repo: str) -> str | None:
    if ref.repo_was_deleted:
        return None
    full = (ref.repo_full_name or default_repo).strip().lower()
    return full or "__local__"


def _refs_share_same_repository(
    parent_head: PullRequestRef,
    child_base: PullRequestRef,
    default_repo: str,
) -> bool:
    if parent_head.repo_was_deleted or child_base.repo_was_deleted:
        return False
    if parent_head.repo_id is not None and child_base.repo_id is not None:
        return parent_head.repo_id == child_base.repo_id
    return _repo_qualifier(parent_head, default_repo) == _repo_qualifier(child_base, default_repo)


class StackGraph:
    """Directed graph of pull requests linked by ``child.base.ref == parent.head.ref``."""

    def __init__(
        self,
        nodes: dict[int, StackNode],
        *,
        default_branch: str = "main",
        prs_by_number: dict[int, PullRequestSummary] | None = None,
    ) -> None:
        self._nodes = dict(nodes)
        self._default_branch = default_branch.strip() or "main"
        self._prs_by_number = dict(prs_by_number or {})

    @property
    def nodes(self) -> dict[int, StackNode]:
        return dict(self._nodes)

    @property
    def default_branch(self) -> str:
        return self._default_branch

    def context_for(self, pr_number: int) -> StackContext | None:
        """Compute the :class:`StackContext` for ``pr_number`` if present in the graph."""
        target = self._nodes.get(pr_number)
        if target is None:
            return None

        # Walk upward to root while detecting cycles
        ancestors_rev: list[StackNode] = []
        visited_up: set[int] = {pr_number}
        has_cycle = False
        cursor_parent = target.parent_number

        while cursor_parent is not None:
            if cursor_parent in visited_up:
                has_cycle = True
                break
            parent_node = self._nodes.get(cursor_parent)
            if parent_node is None:
                break
            visited_up.add(cursor_parent)
            ancestors_rev.append(parent_node)
            cursor_parent = parent_node.parent_number

        ancestors = tuple(reversed(ancestors_rev))
        root_node = ancestors[0] if ancestors else target

        # Collect connected stack component downwards from root_node in deterministic DFS order
        component: list[StackNode] = []
        visited_comp: set[int] = set()

        def _walk_down(num: int) -> None:
            nonlocal has_cycle
            if num in visited_comp:
                has_cycle = True
                return
            node = self._nodes.get(num)
            if node is None:
                return
            visited_comp.add(num)
            component.append(node)
            for child_num in node.child_numbers:
                _walk_down(child_num)

        _walk_down(root_node.number)

        # Collect strict descendants of target
        descendants: list[StackNode] = []
        visited_desc: set[int] = {pr_number}

        def _collect_desc(num: int) -> None:
            node = self._nodes.get(num)
            if node is None:
                return
            for ch_num in node.child_numbers:
                if ch_num in visited_desc:
                    continue
                visited_desc.add(ch_num)
                ch_node = self._nodes.get(ch_num)
                if ch_node is not None:
                    descendants.append(ch_node)
                    _collect_desc(ch_num)

        _collect_desc(pr_number)

        trunk_candidates = _DEFAULT_TRUNK_BRANCHES | {self._default_branch}
        untracked_base: str | None = None
        if target.parent_number is None and target.base_ref not in trunk_candidates:
            untracked_base = target.base_ref

        is_stacked = bool(ancestors or descendants or untracked_base is not None or has_cycle)
        trunk_branch = root_node.base_ref if ancestors else target.base_ref

        # Max depth along any branch from root_node
        def _max_depth(num: int, seen: frozenset[int]) -> int:
            node = self._nodes.get(num)
            if node is None or not node.child_numbers:
                return 1
            best = 1
            for ch in node.child_numbers:
                if ch in seen:
                    continue
                best = max(best, 1 + _max_depth(ch, seen | {ch}))
            return best

        chain_depth = (
            _max_depth(root_node.number, frozenset({root_node.number})) if is_stacked else 1
        )
        position = len(ancestors) + 1

        blocking_ancestors = tuple(a.number for a in ancestors if not a.is_merged)
        direct_parent = ancestors[-1] if ancestors else None

        readiness: StackReadiness
        if has_cycle:
            readiness = "cycle_detected"
        elif not is_stacked:
            readiness = "standalone"
        elif direct_parent is not None and direct_parent.is_merged:
            readiness = "parent_merged_retarget_needed"
        elif any(a.is_draft for a in ancestors if not a.is_merged):
            readiness = "parent_draft"
        elif blocking_ancestors:
            readiness = "blocked_by_parent"
        else:
            readiness = "ready_in_stack"

        return StackContext(
            pr_number=pr_number,
            trunk_branch=trunk_branch,
            is_stacked=is_stacked,
            readiness=readiness,
            position_in_chain=position,
            chain_depth=max(position, chain_depth),
            root_pr_number=root_node.number,
            parent_pr_number=target.parent_number,
            ancestors=ancestors,
            descendants=tuple(descendants),
            stack_nodes=tuple(component),
            blocking_ancestors=blocking_ancestors,
            untracked_base_branch=untracked_base,
            has_cycle=has_cycle,
        )


def build_stack_graph(
    pull_requests: Iterable[PullRequestSummary],
    *,
    default_branch: str = "main",
    default_repo: str = "",
) -> StackGraph:
    """Construct a :class:`StackGraph` across open and recently merged pull requests."""
    pr_list = list(pull_requests)
    trunk_names = _DEFAULT_TRUNK_BRANCHES | {default_branch.strip() or "main"}

    # Index eligible parent candidates by (repo_qualifier, head_ref).
    # Closed-without-merge PRs are excluded as parents so abandoned branches never hijack active stacks.
    head_candidates: dict[tuple[str, str], list[PullRequestSummary]] = {}
    prs_by_num: dict[int, PullRequestSummary] = {}

    for pr in pr_list:
        prs_by_num[pr.number] = pr
        state = _classify_pr_state(pr)
        if state == "closed":
            continue
        if pr.head.ref in trunk_names:
            continue
        qual = _repo_qualifier(pr.head, default_repo)
        if qual is None:
            continue
        head_candidates.setdefault((qual, pr.head.ref), []).append(pr)

    # Sort candidates per branch: open/draft before merged, then newest PR number first
    for bucket in head_candidates.values():
        bucket.sort(
            key=lambda p: (
                0 if _classify_pr_state(p) in {"open", "draft"} else 1,
                -p.number,
            )
        )

    parent_by_num: dict[int, int | None] = {}
    children_by_num: dict[int, list[int]] = {pr.number: [] for pr in pr_list}

    for pr in pr_list:
        base_qual = _repo_qualifier(pr.base, default_repo)
        if base_qual is None or pr.base.ref in trunk_names:
            parent_by_num[pr.number] = None
            continue
        candidates = head_candidates.get((base_qual, pr.base.ref), ())
        chosen_parent: PullRequestSummary | None = None
        for cand in candidates:
            if cand.number == pr.number:
                continue
            if _refs_share_same_repository(cand.head, pr.base, default_repo):
                chosen_parent = cand
                break
        if chosen_parent is not None:
            parent_by_num[pr.number] = chosen_parent.number
            children_by_num.setdefault(chosen_parent.number, []).append(pr.number)
        else:
            parent_by_num[pr.number] = None

    nodes: dict[int, StackNode] = {}
    for pr in pr_list:
        state = _classify_pr_state(pr)
        sorted_children = tuple(sorted(children_by_num.get(pr.number, ())))
        nodes[pr.number] = StackNode(
            number=pr.number,
            title=pr.title,
            author_login=pr.user.login,
            head_ref=pr.head.ref,
            head_sha=pr.head.sha,
            base_ref=pr.base.ref,
            state=state,
            html_url=pr.html_url or "",
            parent_number=parent_by_num.get(pr.number),
            child_numbers=sorted_children,
        )

    return StackGraph(nodes, default_branch=default_branch, prs_by_number=prs_by_num)


def detect_pr_stack(
    target_pr: PullRequestSummary,
    all_pull_requests: Iterable[PullRequestSummary],
    *,
    default_branch: str = "main",
    default_repo: str = "",
) -> StackContext:
    """Resolve the :class:`StackContext` for ``target_pr`` among ``all_pull_requests``."""
    by_num: dict[int, PullRequestSummary] = {p.number: p for p in all_pull_requests}
    by_num[target_pr.number] = target_pr
    graph = build_stack_graph(
        by_num.values(),
        default_branch=default_branch,
        default_repo=default_repo,
    )
    ctx = graph.context_for(target_pr.number)
    assert ctx is not None
    return ctx


# ---------------------------------------------------------------------------
# Incremental Slice Diffing (Parent -> Child isolation)
# ---------------------------------------------------------------------------


def _hunk_signature(hunk: Hunk) -> tuple[tuple[str, str], ...]:
    return tuple((dl.kind, dl.text) for dl in hunk.lines if dl.kind != "no_newline_marker")


def _render_hunks_patch(hunks: Sequence[Hunk]) -> str:
    rendered: list[str] = []
    for hunk in hunks:
        rendered.append(
            f"@@ -{hunk.old_start},{hunk.old_lines} +{hunk.new_start},{hunk.new_lines} @@"
        )
        for dl in hunk.lines:
            if dl.kind == "addition":
                rendered.append(f"+{dl.text}")
            elif dl.kind == "deletion":
                rendered.append(f"-{dl.text}")
            elif dl.kind == "context":
                rendered.append(f" {dl.text}")
            elif dl.kind == "no_newline_marker":
                rendered.append(f"\\ {dl.text}")
    return "\n".join(rendered)


def _diff_texts_to_hunks(parent_text: str, child_text: str) -> tuple[str, list[Hunk]]:
    parent_lines = parent_text.splitlines()
    child_lines = child_text.splitlines()
    diff_iter = difflib.unified_diff(
        parent_lines,
        child_lines,
        fromfile="a/file",
        tofile="b/file",
        lineterm="",
        n=3,
    )
    raw_lines = [line for line in diff_iter if not line.startswith(("--- ", "+++ "))]
    patch_str = "\n".join(raw_lines)
    return patch_str, parse_patch(patch_str)


def _reconstruct_added_file_text(pf: ParsedFile) -> str | None:
    if isinstance(pf.source_text, str):
        return pf.source_text
    if pf.status == "added" and pf.hunks:
        lines = [dl.text for h in pf.hunks for dl in h.lines if dl.kind == "addition"]
        return "\n".join(lines)
    return None


def compute_incremental_pr_slice(
    child_payload: PullRequestPayload,
    parent_payload: PullRequestPayload,
) -> StackedPRSlice:
    """Compute an incremental :class:`StackedPRSlice` excluding inherited parent commits and patches."""
    parent_num = parent_payload.number
    parent_commit_shas = {c.sha for c in parent_payload.commits}
    parent_commit_messages = {
        c.commit.message.strip() for c in parent_payload.commits if c.commit.message.strip()
    }

    # If child's base_ref already points at parent's head_ref AND shares parent's exact head SHA,
    # GitHub's native PR diff is already the exact incremental slice!
    if (
        child_payload.pull_request.base.ref == parent_payload.pull_request.head.ref
        and child_payload.pull_request.base.sha == parent_payload.pull_request.head.sha
    ):
        inherited_shas = tuple(c.sha for c in child_payload.commits if c.sha in parent_commit_shas)
        kept_commits: list[PullRequestCommit] = [
            c for c in child_payload.commits if c.sha not in parent_commit_shas
        ]
        sliced = replace(child_payload, commits=kept_commits) if inherited_shas else child_payload
        return StackedPRSlice(
            sliced_payload=sliced,
            parent_pr_number=parent_num,
            inherited_commit_shas=inherited_shas,
            excluded_inherited_files=(),
            sliced_shared_files=(),
            lines_saved=0,
        )

    inherited_commits: list[str] = []
    remaining_commits: list[PullRequestCommit] = []
    for commit in child_payload.commits:
        msg = commit.commit.message.strip()
        if commit.sha in parent_commit_shas or (msg and msg in parent_commit_messages):
            inherited_commits.append(commit.sha)
        else:
            remaining_commits.append(commit)

    parent_files_by_path = {pf.path: pf for pf in parent_payload.files}
    kept_files: list[ParsedFile] = []
    excluded_files: list[str] = []
    sliced_shared: list[str] = []
    lines_saved = 0

    for child_pf in child_payload.files:
        orig_changes = child_pf.file.additions + child_pf.file.deletions
        parent_pf = parent_files_by_path.get(child_pf.path)
        if parent_pf is None:
            kept_files.append(child_pf)
            continue

        # 1. Exact blob SHA or identical patch + status -> 100% inherited from parent PR
        same_blob_sha = bool(
            child_pf.file.sha and parent_pf.file.sha and child_pf.file.sha == parent_pf.file.sha
        )
        same_patch = (
            child_pf.file.patch is not None
            and child_pf.file.patch == parent_pf.file.patch
            and child_pf.status == parent_pf.status
        )
        if same_blob_sha or same_patch:
            excluded_files.append(child_pf.path)
            lines_saved += orig_changes
            continue

        # 2. Exact source_text (or added-file hunk reconstruction) diffing parent -> child
        parent_txt = _reconstruct_added_file_text(parent_pf)
        child_txt = _reconstruct_added_file_text(child_pf)
        if parent_txt is not None and child_txt is not None:
            if parent_txt == child_txt:
                excluded_files.append(child_pf.path)
                lines_saved += orig_changes
                continue
            new_patch, new_hunks = _diff_texts_to_hunks(parent_txt, child_txt)
            if not new_hunks:
                excluded_files.append(child_pf.path)
                lines_saved += orig_changes
                continue
            adds = sum(1 for h in new_hunks for dl in h.lines if dl.kind == "addition")
            dels = sum(1 for h in new_hunks for dl in h.lines if dl.kind == "deletion")
            new_status: Literal[
                "added", "removed", "modified", "renamed", "copied", "changed", "unchanged"
            ] = ("modified" if child_pf.status == "added" else child_pf.file.status)
            updated_pr_file = child_pf.file.model_copy(
                update={
                    "status": new_status,
                    "additions": adds,
                    "deletions": dels,
                    "changes": adds + dels,
                    "patch": new_patch,
                }
            )
            kept_files.append(replace(child_pf, file=updated_pr_file, hunks=new_hunks))
            sliced_shared.append(child_pf.path)
            lines_saved += max(0, orig_changes - (adds + dels))
            continue

        # 3. Hunk-signature subtraction when full source_text is unavailable
        parent_sigs = {_hunk_signature(h) for h in parent_pf.hunks}
        remaining_hunks = [h for h in child_pf.hunks if _hunk_signature(h) not in parent_sigs]
        if child_pf.hunks and not remaining_hunks:
            excluded_files.append(child_pf.path)
            lines_saved += orig_changes
            continue
        if len(remaining_hunks) < len(child_pf.hunks):
            adds = sum(1 for h in remaining_hunks for dl in h.lines if dl.kind == "addition")
            dels = sum(1 for h in remaining_hunks for dl in h.lines if dl.kind == "deletion")
            updated_pr_file = child_pf.file.model_copy(
                update={
                    "additions": adds,
                    "deletions": dels,
                    "changes": adds + dels,
                    "patch": _render_hunks_patch(remaining_hunks),
                }
            )
            kept_files.append(replace(child_pf, file=updated_pr_file, hunks=remaining_hunks))
            sliced_shared.append(child_pf.path)
            lines_saved += max(0, orig_changes - (adds + dels))
            continue

        kept_files.append(child_pf)

    sliced_payload = replace(
        child_payload,
        files=kept_files,
        commits=remaining_commits,
    )
    return StackedPRSlice(
        sliced_payload=sliced_payload,
        parent_pr_number=parent_num,
        inherited_commit_shas=tuple(inherited_commits),
        excluded_inherited_files=tuple(excluded_files),
        sliced_shared_files=tuple(sliced_shared),
        lines_saved=lines_saved,
    )


# ---------------------------------------------------------------------------
# Sanitized Stack Navigation Markdown & Mermaid Rendering
# ---------------------------------------------------------------------------


def _sanitize_inline_text(text: str, *, max_len: int = 80) -> str:
    cleaned = (
        text.replace("\r", " ")
        .replace("\n", " ")
        .replace("|", "\\|")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("`", "'")
        .strip()
    )
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def _safe_url(url: str) -> str:
    stripped = url.strip()
    if stripped.startswith(("https://", "http://")) and not any(
        ch in stripped for ch in (" ", "(", ")", "\n", "\r", '"', "<", ">")
    ):
        return stripped
    return ""


def _readiness_summary_line(ctx: StackContext) -> str:
    if ctx.readiness == "cycle_detected":
        return "Cycle detected in PR base/head branches - resolve circular base branch targets before merging."
    if ctx.readiness == "parent_merged_retarget_needed":
        parent_str = f"#{ctx.parent_pr_number}" if ctx.parent_pr_number else "parent PR"
        return (
            f"Parent {parent_str} is already **merged** - retarget this PR's base branch "
            f"to `{_sanitize_inline_text(ctx.trunk_branch, max_len=40)}` and rebase."
        )
    if ctx.readiness == "parent_draft":
        blockers = ", ".join(f"#{n}" for n in ctx.blocking_ancestors)
        return f"Blocked by draft parent PR(s): **{blockers}**."
    if ctx.readiness == "blocked_by_parent":
        blockers = ", ".join(f"#{n}" for n in ctx.blocking_ancestors)
        return f"Merge order: merge parent PR(s) **{blockers}** first."
    if ctx.untracked_base_branch:
        return (
            f"Targets non-trunk base branch `{_sanitize_inline_text(ctx.untracked_base_branch, max_len=48)}` "
            "(no open parent PR found)."
        )
    return "Top of mergeable stack prefix - ready to merge once checks pass."


def render_stack_markdown(
    ctx: StackContext,
    *,
    include_mermaid: bool = False,
) -> str:
    """Render a Graphite-style stack navigation tree in GitHub-flavored Markdown."""
    if not ctx.is_stacked:
        return ""

    trunk_disp = _sanitize_inline_text(ctx.trunk_branch, max_len=48)
    lines: list[str] = [
        f"### Stacked PRs ({ctx.position_in_chain}/{ctx.chain_depth} in stack)",
        "",
        f"- **Status**: {_readiness_summary_line(ctx)}",
        f"- **Trunk**: `{trunk_disp}`",
        "",
    ]

    nodes_by_num = {n.number: n for n in ctx.stack_nodes}
    visited: set[int] = set()

    def _render_node(num: int, depth: int) -> None:
        if num in visited:
            return
        node = nodes_by_num.get(num)
        if node is None:
            return
        visited.add(num)
        indent = "  " * depth
        safe_url = _safe_url(node.html_url)
        pr_ref = f"[#{node.number}]({safe_url})" if safe_url else f"#{node.number}"
        title = _sanitize_inline_text(node.title, max_len=72)
        state_badge = node.state.upper()
        if node.number == ctx.pr_number:
            lines.append(f"{indent}- 👉 **{pr_ref}** `{state_badge}` {title} *(this PR)*")
        else:
            lines.append(f"{indent}- {pr_ref} `{state_badge}` {title}")
        for ch_num in node.child_numbers:
            _render_node(ch_num, depth + 1)

    lines.append(f"- `{trunk_disp}` *(trunk)*")
    _render_node(ctx.root_pr_number, 1)

    if include_mermaid:
        diagram = render_stack_mermaid(ctx)
        if diagram:
            lines.extend(["", "```mermaid", diagram, "```"])

    return "\n".join(lines)


def render_stack_mermaid(ctx: StackContext) -> str | None:
    """Render a Mermaid ``flowchart TD`` dependency graph for a stacked PR component."""
    if not ctx.is_stacked or not ctx.stack_nodes:
        return None

    def _m_label(raw: str) -> str:
        safe = (
            raw.replace("\r", " ")
            .replace("\n", " ")
            .replace('"', "'")
            .replace("<", "")
            .replace(">", "")
            .replace("`", "'")
            .strip()
        )
        return safe[:48] + "..." if len(safe) > 48 else safe

    trunk_label = _m_label(ctx.trunk_branch)
    out: list[str] = [
        "flowchart TD",
        f'    TRUNK["base: {trunk_label}"]',
    ]
    nodes_by_num = {n.number: n for n in ctx.stack_nodes}
    for node in ctx.stack_nodes:
        marker = " (Current)" if node.number == ctx.pr_number else ""
        lbl = _m_label(node.title)
        out.append(f'    PR{node.number}["#{node.number} [{node.state.upper()}]{marker}: {lbl}"]')
        if node.parent_number is not None and node.parent_number in nodes_by_num:
            out.append(f"    PR{node.parent_number} --> PR{node.number}")
        else:
            out.append(f"    TRUNK --> PR{node.number}")
    return "\n".join(out)


__all__ = [
    "StackContext",
    "StackGraph",
    "StackNode",
    "StackNodeState",
    "StackReadiness",
    "StackedPRSlice",
    "build_stack_graph",
    "compute_incremental_pr_slice",
    "detect_pr_stack",
    "render_stack_markdown",
    "render_stack_mermaid",
]
