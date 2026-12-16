"""Finishing Touches commands: ``/openrabbit test``, ``/openrabbit docstrings``, and ``/openrabbit fix-ci`` (OP-195).

Builds on :class:`agents.fix_agent.SandboxedFixAgent` to execute PR-wide Finishing
Touches workflows and open sandbox-verified stacked Fix PRs (with hierarchical
green-CI auto-merge when ``review.auto_merge_fix_prs`` is enabled):

1. ``/openrabbit docstrings`` (:meth:`FinishingTouchesAgent.generate_docstrings`):
   Discovers undocumented changed Python classes/functions/methods via ``ast``
   (safely handling multi-line signatures and decorated first body statements)
   and undocumented changed symbols in other languages, generates concise
   docstrings via :class:`agents.llm.LLMClient`, verifies syntax and quality
   gates in the isolated sandbox, and opens a stacked Fix PR.
2. ``/openrabbit test`` (:meth:`FinishingTouchesAgent.generate_unit_tests`):
   Infers or locates the matching test suite path for changed implementation
   modules, restricts writes strictly to recognized test paths, generates or
   extends unit tests covering changed hunks and edge cases, verifies in the
   sandbox, and opens a stacked Fix PR.
3. ``/openrabbit fix-ci`` (:meth:`FinishingTouchesAgent.fix_ci_failures`):
   Inspects failing Check Runs (including inline annotations via
   ``list_check_run_annotations``) and failing Commit Statuses on the PR's
   ``head.sha``, loads implicated files, generates bounded surgical patches,
   verifies in the sandbox, and opens a stacked Fix PR.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

import httpx

from agents.factory import (
    MissingModelAPIKeyError,
    MissingModelBaseURLError,
    UnsupportedModelProviderError,
)
from agents.fix_agent import (
    DEFAULT_MAX_FIX_FILE_BYTES,
    MAX_LLM_REPLACED_LINES,
    FixRepositoryHandleProtocol,
    SandboxedFixAgent,
    apply_line_range_replacement,
    validate_safe_fix_rel_path,
)
from agents.llm import LLMClient, _extract_first_json_object
from cli.logging import get_logger
from configs.settings import Settings
from github_.check_runs import (
    ACTION_ID_FIX_CI,
    ACTION_ID_GENERATE_DOCSTRINGS,
    ACTION_ID_GENERATE_TESTS,
)
from github_.client import (
    GitHubAPIError,
    GitHubAuthError,
    GitHubContentNotBase64Error,
    GitHubFileTooLargeError,
)
from github_.diff import parse_patch
from github_.inline_replies import InlineFixOutcome
from github_.models import (
    CheckRun,
    CheckRunAnnotation,
    CombinedCommitStatus,
    PullRequest,
    PullRequestFile,
)
from quality.runner import LocalQualityRunner
from review_controls.eligibility import is_cross_repo_pull_request

_log = get_logger(__name__)

FinishingTouchKind = Literal["test", "docstrings", "fix_ci"]

MAX_DOCSTRING_FILES = 4
MAX_DOCSTRING_SYMBOLS_PER_FILE = 15
MAX_TEST_SOURCE_FILES = 3
MAX_FIX_CI_CANDIDATE_FILES = 4
MAX_FIX_CI_EDITS = 6
MAX_PROMPT_EXISTING_TEST_CHARS = 8_000

_FILE_READ_ERRORS = (
    GitHubFileTooLargeError,
    GitHubContentNotBase64Error,
    GitHubAPIError,
    GitHubAuthError,
)
_LLM_CALL_ERRORS = (ValueError, httpx.HTTPError, RuntimeError, OSError)

_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs"})
_DOC_OR_CONFIG_EXTENSIONS = frozenset(
    {
        ".md",
        ".mdx",
        ".rst",
        ".txt",
        ".json",
        ".yml",
        ".yaml",
        ".toml",
        ".ini",
        ".cfg",
        ".lock",
        ".svg",
        ".png",
        ".jpg",
    }
)
_SUPPORTED_CODE_EXTENSIONS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".rs",
        ".java",
        ".rb",
        ".php",
        ".cs",
        ".c",
        ".cpp",
    }
)
_FAILING_CI_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required"})
_FILE_LINE_DIAG_RE = re.compile(
    r"(?:^|[\s`'\"(])([A-Za-z0-9_./-]+\.[A-Za-z0-9_]+):(\d+)(?::\d+)?(?=[\s`'\"):,]|$)",
    re.MULTILINE,
)
_TRIGGER_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")


class FinishingTouchesHandleProtocol(FixRepositoryHandleProtocol, Protocol):
    """Repository handle protocol required by :class:`FinishingTouchesAgent`."""

    async def list_pull_files(self, number: int) -> list[PullRequestFile]: ...


@dataclass(frozen=True)
class UndocumentedPythonSymbol:
    """One undocumented Python class, function, or method overlapping PR changes."""

    qualified_name: str
    kind: Literal["class", "function", "async_function"]
    def_lineno: int
    body_lineno: int
    body_indent: str
    signature_preview: str


@dataclass(frozen=True)
class FailingCIDiagnosticSummary:
    """Aggregated failure output and annotations across failing checks on a commit."""

    failing_check_names: tuple[str, ...]
    annotations: tuple[CheckRunAnnotation, ...]
    referenced_paths: tuple[str, ...]
    rendered_report: str


def is_recognized_test_path(raw_path: str | None) -> bool:
    """Return ``True`` when ``raw_path`` is a safe repository-relative unit test file path."""
    safe, _ = validate_safe_fix_rel_path(raw_path)
    if safe is None:
        return False
    posix = PurePosixPath(safe)
    if posix.suffix.lower() not in _SUPPORTED_CODE_EXTENSIONS:
        return False
    dir_parts = {part.lower() for part in posix.parts[:-1]}
    name_lower = posix.name.lower()
    stem_lower = posix.stem.lower()
    if dir_parts & _TEST_DIR_NAMES:
        return True
    if name_lower.startswith("test_"):
        return True
    return stem_lower.endswith(("_test", ".test", ".spec"))


def infer_target_test_path(
    source_path: str,
    *,
    changed_files: Sequence[PullRequestFile] = (),
) -> str:
    """Infer the conventional unit-test file path corresponding to ``source_path``."""
    posix = PurePosixPath(source_path)
    suffix = posix.suffix.lower()
    stem = posix.stem

    # Prefer an existing test file already touched in this PR matching the language and exact stem
    stem_lower = stem.lower()
    expected_stems = {
        stem_lower,
        f"test_{stem_lower}",
        f"{stem_lower}_test",
        f"{stem_lower}.test",
        f"{stem_lower}.spec",
    }
    for pr_file in changed_files:
        if pr_file.status == "removed":
            continue
        if not is_recognized_test_path(pr_file.filename):
            continue
        cand_posix = PurePosixPath(pr_file.filename)
        if cand_posix.suffix.lower() == suffix and cand_posix.stem.lower() in expected_stems:
            safe_existing, _ = validate_safe_fix_rel_path(pr_file.filename)
            if safe_existing is not None:
                return safe_existing

    parts = list(posix.parts)
    if suffix == ".py":
        rel_dirs = parts[1:-1] if parts and parts[0] == "src" else parts[:-1]
        if rel_dirs:
            return "/".join(["tests", *rel_dirs, f"test_{stem}.py"])
        return f"tests/test_{stem}.py"

    if suffix in {".ts", ".tsx", ".js", ".jsx"}:
        return str(posix.with_name(f"{stem}.test{posix.suffix}")).replace("\\", "/")

    if suffix == ".go":
        return str(posix.with_name(f"{stem}_test.go")).replace("\\", "/")

    rel_dirs = parts[1:-1] if parts and parts[0] == "src" else parts[:-1]
    if rel_dirs:
        return "/".join(["tests", *rel_dirs, f"{stem}_test{posix.suffix}"])
    return f"tests/{stem}_test{posix.suffix}"


def _touched_right_lines_from_patch(patch: str | None) -> tuple[set[int], bool]:
    hunks = parse_patch(patch)
    if not hunks:
        return (set(), False)
    touched: set[int] = set()
    for hunk in hunks:
        cur_new = hunk.new_start
        for diff_line in hunk.lines:
            if diff_line.kind == "addition":
                touched.add(cur_new)
                cur_new += 1
            elif diff_line.kind == "deletion":
                touched.add(max(1, cur_new - 1))
                touched.add(max(1, cur_new))
            elif diff_line.kind == "context":
                cur_new += 1
    return (touched, True)


def _is_ellipsis_stub_body(body: Sequence[ast.stmt]) -> bool:
    if len(body) != 1:
        return False
    stmt = body[0]
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def discover_missing_python_docstrings(
    source: str,
    *,
    patch: str | None = None,
    include_all_lines: bool = False,
) -> list[UndocumentedPythonSymbol]:
    """Return undocumented public Python classes/functions/methods overlapping ``patch``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    raw_lines = source.splitlines()
    if not raw_lines:
        return []

    touched_lines, has_hunks = (
        (set(), False) if include_all_lines else _touched_right_lines_from_patch(patch)
    )
    restrict_by_lines = (not include_all_lines) and (patch is not None and has_hunks)

    found: list[UndocumentedPythonSymbol] = []
    seen_body_lines: set[int] = set()

    def _visit_block(stmts: Sequence[ast.stmt], prefix: tuple[str, ...]) -> None:
        for node in stmts:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # Skip private/dunder helpers so generated docstrings stay high-signal
            if node.name.startswith("_"):
                continue

            decorators = node.decorator_list or []
            start_lineno = min(
                [node.lineno, *(dec.lineno for dec in decorators if hasattr(dec, "lineno"))]
            )
            end_lineno = getattr(node, "end_lineno", None) or node.lineno
            if isinstance(node, ast.ClassDef) and node.body:
                first_body = node.body[0]
                first_body_decs = getattr(first_body, "decorator_list", None) or []
                check_end = min(
                    [
                        first_body.lineno,
                        *(dec.lineno for dec in first_body_decs if hasattr(dec, "lineno")),
                    ]
                )
            else:
                check_end = end_lineno
            overlaps_change = not restrict_by_lines or any(
                ln in touched_lines for ln in range(start_lineno, max(start_lineno, check_end) + 1)
            )

            qualified = ".".join([*prefix, node.name])
            if (
                overlaps_change
                and ast.get_docstring(node, clean=False) is None
                and node.body
                and not _is_ellipsis_stub_body(node.body)
            ):
                first_stmt = node.body[0]
                first_decs = getattr(first_stmt, "decorator_list", None) or []
                body_start = min(
                    [
                        first_stmt.lineno,
                        *(dec.lineno for dec in first_decs if hasattr(dec, "lineno")),
                    ]
                )
                if (
                    body_start > node.lineno
                    and body_start <= len(raw_lines)
                    and body_start not in seen_body_lines
                ):
                    body_raw = raw_lines[body_start - 1]
                    indent_len = len(body_raw) - len(body_raw.lstrip(" \t"))
                    body_indent = body_raw[:indent_len]
                    sig_slice = raw_lines[node.lineno - 1 : min(body_start - 1, node.lineno + 10)]
                    sig_preview = "\n".join(sig_slice).strip()
                    kind: Literal["class", "function", "async_function"] = (
                        "class"
                        if isinstance(node, ast.ClassDef)
                        else (
                            "async_function"
                            if isinstance(node, ast.AsyncFunctionDef)
                            else "function"
                        )
                    )
                    seen_body_lines.add(body_start)
                    found.append(
                        UndocumentedPythonSymbol(
                            qualified_name=qualified,
                            kind=kind,
                            def_lineno=node.lineno,
                            body_lineno=body_start,
                            body_indent=body_indent,
                            signature_preview=sig_preview,
                        )
                    )

            if isinstance(node, ast.ClassDef):
                _visit_block(node.body, (*prefix, node.name))

    _visit_block(tree.body, ())
    return found[:MAX_DOCSTRING_SYMBOLS_PER_FILE]


def _sanitize_docstring_text(raw_doc: str) -> str:
    cleaned = raw_doc.strip()
    for quote in ('"""', "'''"):
        if cleaned.startswith(quote) and cleaned.endswith(quote) and len(cleaned) >= 6:
            cleaned = cleaned[3:-3].strip()
    cleaned = cleaned.replace('"""', "'''").rstrip("\\").strip()
    return cleaned


def insert_python_docstrings(
    source: str,
    symbols: Sequence[UndocumentedPythonSymbol],
    docstrings_by_name: Mapping[str, str],
) -> tuple[str, int]:
    """Insert ``docstrings_by_name`` into ``source`` preserving untouched line terminators."""
    orig_raw_lines = source.splitlines(keepends=True)
    if not orig_raw_lines or not symbols or not docstrings_by_name:
        return (source, 0)

    normalized_lookup = {k.strip(): v for k, v in docstrings_by_name.items() if k.strip()}
    ordered_symbols = sorted(
        symbols,
        key=lambda sym: (sym.body_lineno, sym.def_lineno),
        reverse=True,
    )

    mutated = list(orig_raw_lines)
    inserted_count = 0

    for sym in ordered_symbols:
        raw_doc = normalized_lookup.get(sym.qualified_name)
        if not raw_doc:
            continue
        cleaned_doc = _sanitize_docstring_text(raw_doc)
        if not cleaned_doc or sym.body_lineno > len(mutated):
            continue

        body_line = mutated[sym.body_lineno - 1]
        if body_line.endswith("\r\n"):
            eol = "\r\n"
        elif body_line.endswith("\r"):
            eol = "\r"
        else:
            eol = "\n"

        quote_prefix = "r" if "\\" in cleaned_doc else ""
        doc_lines = cleaned_doc.splitlines()
        if len(doc_lines) == 1 and (len(sym.body_indent) + len(doc_lines[0]) + 7) <= 98:
            block = [f'{sym.body_indent}{quote_prefix}"""{doc_lines[0]}"""{eol}']
        else:
            block = [f'{sym.body_indent}{quote_prefix}"""{doc_lines[0]}{eol}']
            for extra_line in doc_lines[1:]:
                stripped_extra = extra_line.rstrip()
                if stripped_extra:
                    block.append(f"{sym.body_indent}{stripped_extra}{eol}")
                else:
                    block.append(eol)
            block.append(f'{sym.body_indent}"""{eol}')

        insert_idx = sym.body_lineno - 1
        mutated[insert_idx:insert_idx] = block
        inserted_count += 1

    return ("".join(mutated), inserted_count)


async def collect_failing_ci_diagnostics(
    handle: FinishingTouchesHandleProtocol,
    *,
    head_sha: str,
    check_filter: str = "",
) -> FailingCIDiagnosticSummary:
    """Gather failing Check Runs, annotations, and Commit Statuses on ``head_sha``."""
    check_runs = await handle.list_check_runs_for_ref(head_sha)
    combined_status: CombinedCommitStatus | None = None
    try:
        combined_status = await handle.get_combined_commit_status(head_sha)
    except (GitHubAPIError, GitHubAuthError):
        combined_status = None

    latest_by_name: dict[str, CheckRun] = {}
    for run in check_runs:
        name = run.name.strip() or f"check-{run.id}"
        existing = latest_by_name.get(name)
        if existing is None or run.id >= existing.id:
            latest_by_name[name] = run

    failing_runs = [
        run
        for _name, run in sorted(latest_by_name.items())
        if run.status == "completed"
        and (run.conclusion or "").strip().lower() in _FAILING_CI_CONCLUSIONS
    ]

    filter_lower = check_filter.strip().casefold()
    if filter_lower:
        narrowed = [run for run in failing_runs if filter_lower in run.name.casefold()]
        if narrowed:
            failing_runs = narrowed

    failing_names: list[str] = [run.name for run in failing_runs]
    annotations: list[CheckRunAnnotation] = []
    referenced_paths: list[str] = []
    report_sections: list[str] = []

    ann_fetcher = getattr(handle, "list_check_run_annotations", None)

    for run in failing_runs[:6]:
        output = run.output
        run_anns: list[CheckRunAnnotation] = list(output.annotations) if output is not None else []
        if (
            not run_anns
            and output is not None
            and (output.annotations_count or 0) > 0
            and callable(ann_fetcher)
        ):
            try:
                fetched_anns = await ann_fetcher(run.id)
                if isinstance(fetched_anns, list):
                    run_anns = fetched_anns[:30]
            except (GitHubAPIError, GitHubAuthError):
                run_anns = []

        section_lines = [f"Check Run: {run.name} (conclusion={run.conclusion})"]
        if output is not None:
            if output.title.strip():
                section_lines.append(f"Title: {output.title.strip()[:300]}")
            if output.summary.strip():
                section_lines.append(f"Summary:\n{output.summary.strip()[:1500]}")
            if output.text and output.text.strip():
                section_lines.append(f"Details:\n{output.text.strip()[:1500]}")

            for blob in (output.title, output.summary, output.text or ""):
                for match in _FILE_LINE_DIAG_RE.finditer(blob):
                    safe_ref, _ = validate_safe_fix_rel_path(match.group(1))
                    if safe_ref is not None and safe_ref not in referenced_paths:
                        referenced_paths.append(safe_ref)

        for ann in run_anns[:25]:
            annotations.append(ann)
            safe_ann_path, _ = validate_safe_fix_rel_path(ann.path)
            if safe_ann_path is not None and safe_ann_path not in referenced_paths:
                referenced_paths.append(safe_ann_path)
            section_lines.append(
                f"Annotation [{ann.annotation_level}] {ann.path}:{ann.start_line}-{ann.end_line}: "
                f"{ann.message.strip()[:300]}"
            )
        report_sections.append("\n".join(section_lines))

    if combined_status is not None:
        latest_status_by_ctx: dict[str, tuple[tuple[int, int], Any]] = {}
        for idx, item in enumerate(combined_status.statuses):
            ctx = item.context.strip() or f"status-{idx}"
            rank = (1, item.id) if item.id is not None else (0, idx)
            existing_status = latest_status_by_ctx.get(ctx)
            if existing_status is None or rank >= existing_status[0]:
                latest_status_by_ctx[ctx] = (rank, item)

        for _ctx, (_rank, item) in sorted(latest_status_by_ctx.items()):
            if item.state.strip().lower() not in {"failure", "error"}:
                continue
            if filter_lower and filter_lower not in item.context.casefold() and failing_names:
                continue
            failing_names.append(item.context)
            desc = (item.description or "").strip()
            report_sections.append(
                f"Commit Status: {item.context} (state={item.state})"
                + (f" - {desc[:300]}" if desc else "")
            )

    return FailingCIDiagnosticSummary(
        failing_check_names=tuple(dict.fromkeys(failing_names)),
        annotations=tuple(annotations),
        referenced_paths=tuple(referenced_paths),
        rendered_report="\n\n---\n\n".join(report_sections)[:8000],
    )


def _clean_trigger_slug(raw_trigger_id: str | int) -> str:
    cleaned = _TRIGGER_SLUG_CLEAN_RE.sub("-", str(raw_trigger_id).strip().lower()).strip("-")
    return cleaned[:32] or "cmd"


def _select_implementation_files(
    changed_files: Sequence[PullRequestFile],
    *,
    instruction: str,
    max_files: int,
) -> list[PullRequestFile]:
    inst_lower = instruction.strip().lower()
    explicit_matches: list[PullRequestFile] = []
    candidates: list[PullRequestFile] = []

    for pr_file in changed_files:
        if pr_file.status == "removed":
            continue
        safe_path, _ = validate_safe_fix_rel_path(pr_file.filename)
        if safe_path is None or is_recognized_test_path(safe_path):
            continue
        ext = PurePosixPath(safe_path).suffix.lower()
        if ext in _DOC_OR_CONFIG_EXTENSIONS or ext not in _SUPPORTED_CODE_EXTENSIONS:
            continue
        candidates.append(pr_file)
        if inst_lower and (
            safe_path.lower() in inst_lower or PurePosixPath(safe_path).name.lower() in inst_lower
        ):
            explicit_matches.append(pr_file)

    chosen = explicit_matches if explicit_matches else candidates
    chosen.sort(key=lambda item: -(item.changes or (item.additions + item.deletions) or 0))
    return chosen[:max_files]


def _extract_json_dict(raw_output: str) -> dict[str, Any]:
    extracted = _extract_first_json_object(raw_output)
    if not extracted:
        raise ValueError("LLM response did not contain a JSON object")
    try:
        parsed = json.loads(extracted)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM JSON response was malformed: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("LLM JSON response must be an object")
    return parsed


class FinishingTouchesAgent:
    """Executes ``/openrabbit test``, ``/openrabbit docstrings``, and ``/openrabbit fix-ci``."""

    def __init__(
        self,
        settings: Settings,
        *,
        fix_agent: SandboxedFixAgent | None = None,
        llm_client: LLMClient | None = None,
        env: dict[str, str] | None = None,
        workspace_root: Path | None = None,
        quality_runner: LocalQualityRunner | None = None,
    ) -> None:
        self._settings = settings
        self._fix_agent = fix_agent or SandboxedFixAgent(
            settings,
            llm_client=llm_client,
            env=env,
            workspace_root=workspace_root,
            quality_runner=quality_runner,
        )

    async def execute_command(
        self,
        kind: FinishingTouchKind,
        *,
        handle: FinishingTouchesHandleProtocol,
        pr_number: int,
        requested_by: str,
        trigger_id: str | int,
        instruction: str = "",
    ) -> InlineFixOutcome:
        """Dispatch a Finishing Touches command by ``kind``."""
        if kind == "test":
            return await self.generate_unit_tests(
                handle,
                pr_number=pr_number,
                requested_by=requested_by,
                trigger_id=trigger_id,
                instruction=instruction,
            )
        if kind == "docstrings":
            return await self.generate_docstrings(
                handle,
                pr_number=pr_number,
                requested_by=requested_by,
                trigger_id=trigger_id,
                instruction=instruction,
            )
        if kind == "fix_ci":
            return await self.fix_ci_failures(
                handle,
                pr_number=pr_number,
                requested_by=requested_by,
                trigger_id=trigger_id,
                instruction=instruction,
            )
        raise ValueError(f"unsupported finishing touch kind: {kind!r}")

    async def execute_check_run_action(
        self,
        action_identifier: str,
        *,
        handle: FinishingTouchesHandleProtocol,
        pr_number: int,
        requested_by: str,
        trigger_id: str | int,
    ) -> InlineFixOutcome | None:
        """Map a GitHub Check Run ``requested_action`` button click to Finishing Touches."""
        ident = action_identifier.strip().lower()
        if ident == ACTION_ID_GENERATE_TESTS:
            return await self.generate_unit_tests(
                handle,
                pr_number=pr_number,
                requested_by=requested_by,
                trigger_id=f"chk-{trigger_id}",
            )
        if ident == ACTION_ID_GENERATE_DOCSTRINGS:
            return await self.generate_docstrings(
                handle,
                pr_number=pr_number,
                requested_by=requested_by,
                trigger_id=f"chk-{trigger_id}",
            )
        if ident == ACTION_ID_FIX_CI:
            return await self.fix_ci_failures(
                handle,
                pr_number=pr_number,
                requested_by=requested_by,
                trigger_id=f"chk-{trigger_id}",
            )
        return None

    async def _load_authorized_target_pr(
        self,
        handle: FinishingTouchesHandleProtocol,
        *,
        pr_number: int,
        requested_by: str,
        workflow_label: str,
    ) -> tuple[PullRequest | None, Settings | None, InlineFixOutcome | None]:
        try:
            target_pr = await handle.get_pull_request(pr_number)
        except (GitHubAPIError, GitHubAuthError) as exc:
            _log.warning(
                "finishing_touches.pr_fetch_failed",
                repo=handle.full_name,
                pr=pr_number,
                workflow=workflow_label,
                error=str(exc),
            )
            return (
                None,
                None,
                InlineFixOutcome(
                    status="failed",
                    reply_body=f"Could not load pull request #{pr_number} for `{workflow_label}`.",
                ),
            )

        if target_pr.state != "open" or target_pr.merged:
            return (
                None,
                None,
                InlineFixOutcome(
                    status="unavailable",
                    reply_body=f"Pull request #{pr_number} is no longer open.",
                ),
            )

        if is_cross_repo_pull_request(target_pr):
            return (
                None,
                None,
                InlineFixOutcome(
                    status="unavailable",
                    reply_body=(
                        f"Automated `{workflow_label}` Fix PRs are disabled for "
                        "cross-repository fork pull requests."
                    ),
                ),
            )

        authorized, reason = await self._fix_agent.is_requester_authorized(
            handle,
            requested_by=requested_by,
            pr_author_login=target_pr.user.login,
        )
        if not authorized:
            _log.warning(
                "finishing_touches.unauthorized_requester",
                repo=handle.full_name,
                pr=pr_number,
                workflow=workflow_label,
                requested_by=requested_by,
                reason=reason,
            )
            return (
                None,
                None,
                InlineFixOutcome(
                    status="unavailable",
                    reply_body=(
                        "Only repository collaborators with write access can trigger "
                        f"`{workflow_label}` Fix PRs."
                    ),
                ),
            )

        effective_settings = self._fix_agent.resolve_effective_pr_settings(target_pr.user.login)
        return (target_pr, effective_settings, None)

    def _max_file_bytes(self, effective_settings: Settings) -> int:
        configured_kb = effective_settings.review.max_file_size_kb
        return (
            min(DEFAULT_MAX_FIX_FILE_BYTES, configured_kb * 1024)
            if configured_kb is not None
            else DEFAULT_MAX_FIX_FILE_BYTES
        )

    async def generate_docstrings(
        self,
        handle: FinishingTouchesHandleProtocol,
        *,
        pr_number: int,
        requested_by: str,
        trigger_id: str | int,
        instruction: str = "",
    ) -> InlineFixOutcome:
        """Generate missing docstrings on changed symbols and open a stacked Fix PR."""
        target_pr, effective_settings, err_outcome = await self._load_authorized_target_pr(
            handle,
            pr_number=pr_number,
            requested_by=requested_by,
            workflow_label="/openrabbit docstrings",
        )
        if err_outcome is not None or target_pr is None or effective_settings is None:
            return err_outcome or InlineFixOutcome(status="failed", reply_body="PR unavailable.")

        try:
            changed_files = await handle.list_pull_files(pr_number)
        except (GitHubAPIError, GitHubAuthError) as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not list changed files on PR #{pr_number}: {exc}",
            )

        source_files = _select_implementation_files(
            changed_files,
            instruction=instruction,
            max_files=MAX_DOCSTRING_FILES,
        )
        if not source_files:
            return InlineFixOutcome(
                status="unavailable",
                reply_body="No changed implementation source files were found for docstring generation.",
            )

        try:
            llm = self._fix_agent.get_or_build_llm_client(effective_settings)
        except (
            MissingModelAPIKeyError,
            MissingModelBaseURLError,
            UnsupportedModelProviderError,
        ) as exc:
            return InlineFixOutcome(
                status="unavailable",
                reply_body=f"Docstring generation model is not configured: {exc}",
            )

        head_sha = target_pr.head.sha.strip()
        max_bytes = self._max_file_bytes(effective_settings)
        original_files: dict[str, str] = {}
        updated_files: dict[str, str] = {}
        total_symbols_documented = 0

        for pr_file in source_files:
            safe_path, _ = validate_safe_fix_rel_path(pr_file.filename)
            if safe_path is None:
                continue
            try:
                file_text = await handle.get_file_text(safe_path, head_sha, max_bytes=max_bytes)
            except _FILE_READ_ERRORS:
                continue

            suffix = PurePosixPath(safe_path).suffix.lower()
            if suffix == ".py":
                missing = discover_missing_python_docstrings(
                    file_text,
                    patch=pr_file.patch,
                    include_all_lines=(pr_file.status == "added" or not pr_file.patch),
                )
                if not missing:
                    continue
                prompt = _build_python_docstrings_prompt(
                    rel_path=safe_path,
                    file_text=file_text,
                    symbols=missing,
                    instruction=instruction,
                )
                try:
                    raw_resp = await llm.generate(prompt)
                    parsed = _extract_json_dict(raw_resp)
                except _LLM_CALL_ERRORS as exc:
                    _log.warning(
                        "finishing_touches.docstrings_llm_failed",
                        repo=handle.full_name,
                        pr=pr_number,
                        path=safe_path,
                        error=str(exc),
                    )
                    continue
                doc_map = _parse_python_docstrings_payload(parsed)
                new_text, count = insert_python_docstrings(file_text, missing, doc_map)
                if count > 0 and new_text != file_text:
                    original_files[safe_path] = file_text
                    updated_files[safe_path] = new_text
                    total_symbols_documented += count
            else:
                prompt = _build_generic_docstrings_prompt(
                    rel_path=safe_path,
                    file_text=file_text,
                    patch=pr_file.patch,
                    instruction=instruction,
                )
                try:
                    raw_resp = await llm.generate(prompt)
                    parsed = _extract_json_dict(raw_resp)
                    new_text, count = _apply_non_overlapping_edits(
                        file_text,
                        parsed.get("edits"),
                    )
                except _LLM_CALL_ERRORS as exc:
                    _log.warning(
                        "finishing_touches.generic_docstrings_failed",
                        repo=handle.full_name,
                        pr=pr_number,
                        path=safe_path,
                        error=str(exc),
                    )
                    continue
                if count > 0 and new_text != file_text:
                    original_files[safe_path] = file_text
                    updated_files[safe_path] = new_text
                    total_symbols_documented += count

        if not updated_files:
            return InlineFixOutcome(
                status="unavailable",
                reply_body=(
                    "All changed public symbols on this pull request already have docstrings "
                    "(or no clean docstring edits were produced)."
                ),
            )

        slug = _clean_trigger_slug(trigger_id)
        branch_name = f"openrabbit/docstrings-pr-{pr_number}-{slug}"
        touched_list = ", ".join(f"`{path}`" for path in updated_files)
        noun = "symbol" if total_symbols_documented == 1 else "symbols"
        pr_title = (
            f"[OpenRabbit Docstrings] Document {total_symbols_documented} {noun} (PR #{pr_number})"
        )
        commit_message = (
            f"docs: add docstrings for {total_symbols_documented} changed {noun}\n\n"
            f"Generated via `/openrabbit docstrings` on PR #{pr_number}."
        )
        pr_body = "\n".join(
            [
                "## Summary",
                "",
                f"Added docstrings for **{total_symbols_documented}** changed {noun} across {touched_list} "
                f"(requested by @{requested_by.strip().lstrip('@')} on #{pr_number}).",
                "",
                "## Verification",
                "",
                f"- Target branch: `{target_pr.head.ref}` (`{head_sha[:7]}`)",
                "- Pre-push syntax and sandbox quality checks passed.",
            ]
        )
        return await self._publish_stacked_pr_safely(
            handle,
            target_pr=target_pr,
            effective_settings=effective_settings,
            branch_name=branch_name,
            original_files=original_files,
            updated_files=updated_files,
            commit_message=commit_message,
            pr_title=pr_title,
            pr_body=pr_body,
        )

    async def generate_unit_tests(
        self,
        handle: FinishingTouchesHandleProtocol,
        *,
        pr_number: int,
        requested_by: str,
        trigger_id: str | int,
        instruction: str = "",
    ) -> InlineFixOutcome:
        """Generate or extend unit tests for changed modules and open a stacked Fix PR."""
        target_pr, effective_settings, err_outcome = await self._load_authorized_target_pr(
            handle,
            pr_number=pr_number,
            requested_by=requested_by,
            workflow_label="/openrabbit test",
        )
        if err_outcome is not None or target_pr is None or effective_settings is None:
            return err_outcome or InlineFixOutcome(status="failed", reply_body="PR unavailable.")

        try:
            changed_files = await handle.list_pull_files(pr_number)
        except (GitHubAPIError, GitHubAuthError) as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not list changed files on PR #{pr_number}: {exc}",
            )

        source_files = _select_implementation_files(
            changed_files,
            instruction=instruction,
            max_files=MAX_TEST_SOURCE_FILES,
        )
        if not source_files:
            return InlineFixOutcome(
                status="unavailable",
                reply_body="No changed implementation source files were found to generate unit tests for.",
            )

        try:
            llm = self._fix_agent.get_or_build_llm_client(effective_settings)
        except (
            MissingModelAPIKeyError,
            MissingModelBaseURLError,
            UnsupportedModelProviderError,
        ) as exc:
            return InlineFixOutcome(
                status="unavailable",
                reply_body=f"Unit-test generation model is not configured: {exc}",
            )

        head_sha = target_pr.head.sha.strip()
        max_bytes = self._max_file_bytes(effective_settings)
        loaded_sources: list[tuple[str, str, str | None]] = []
        for pr_file in source_files:
            safe_src, _ = validate_safe_fix_rel_path(pr_file.filename)
            if safe_src is None:
                continue
            try:
                src_text = await handle.get_file_text(safe_src, head_sha, max_bytes=max_bytes)
            except _FILE_READ_ERRORS:
                continue
            loaded_sources.append((safe_src, src_text, pr_file.patch))

        if not loaded_sources:
            return InlineFixOutcome(
                status="unavailable",
                reply_body="Changed source files could not be loaded for unit test generation.",
            )

        primary_source_path = loaded_sources[0][0]
        suggested_test_path = infer_target_test_path(
            primary_source_path,
            changed_files=changed_files,
        )
        existing_test_content, read_err = await _read_optional_existing_file(
            handle,
            path=suggested_test_path,
            ref=head_sha,
            max_bytes=max_bytes,
        )
        if read_err is not None:
            return read_err

        prompt = _build_unit_test_generation_prompt(
            loaded_sources=loaded_sources,
            suggested_test_path=suggested_test_path,
            existing_test_content=existing_test_content,
            instruction=instruction,
        )

        try:
            raw_resp = await llm.generate(prompt)
            parsed = _extract_json_dict(raw_resp)
        except _LLM_CALL_ERRORS as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not generate unit tests ({type(exc).__name__}): {exc}",
            )

        raw_test_path = str(parsed.get("test_path") or suggested_test_path).strip()
        safe_test_path, _ = validate_safe_fix_rel_path(raw_test_path)
        if safe_test_path is None or not is_recognized_test_path(safe_test_path):
            return InlineFixOutcome(
                status="failed",
                reply_body=(
                    f"Rejected generated test file path `{raw_test_path}`; `/openrabbit test` "
                    "may only write to recognized test files."
                ),
            )

        # If the LLM chose a different valid test path than `suggested_test_path`, load its baseline safely
        baseline_content = existing_test_content
        baseline_was_in_prompt = safe_test_path == suggested_test_path
        if safe_test_path != suggested_test_path:
            baseline_content, alt_read_err = await _read_optional_existing_file(
                handle,
                path=safe_test_path,
                ref=head_sha,
                max_bytes=max_bytes,
            )
            if alt_read_err is not None:
                return alt_read_err

        try:
            new_test_content = _merge_generated_unit_test_content(
                parsed,
                baseline_content=baseline_content,
                full_baseline_shown=(
                    baseline_was_in_prompt
                    and baseline_content is not None
                    and len(baseline_content) <= MAX_PROMPT_EXISTING_TEST_CHARS
                ),
            )
        except ValueError as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not assemble unit tests for `{safe_test_path}`: {exc}",
            )

        if baseline_content is not None and new_test_content == baseline_content:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Generated unit tests produced no changes in `{safe_test_path}`.",
            )

        raw_summary = str(parsed.get("summary") or f"Add unit tests for {primary_source_path}")
        summary = " ".join(raw_summary.split())[:72]
        original_files = {safe_test_path: baseline_content} if baseline_content is not None else {}
        updated_files = {safe_test_path: new_test_content}

        slug = _clean_trigger_slug(trigger_id)
        branch_name = f"openrabbit/tests-pr-{pr_number}-{slug}"
        pr_title = f"[OpenRabbit Tests] {summary} (PR #{pr_number})"
        commit_message = (
            f"test: {summary}\n\n" f"Generated via `/openrabbit test` on PR #{pr_number}."
        )
        pr_body = "\n".join(
            [
                "## Summary",
                "",
                f"Generated unit tests in `{safe_test_path}` covering `{primary_source_path}` "
                f"(requested by @{requested_by.strip().lstrip('@')} on #{pr_number}).",
                "",
                "## Verification",
                "",
                f"- Target branch: `{target_pr.head.ref}` (`{head_sha[:7]}`)",
                "- Pre-push syntax and sandbox quality checks passed.",
            ]
        )
        return await self._publish_stacked_pr_safely(
            handle,
            target_pr=target_pr,
            effective_settings=effective_settings,
            branch_name=branch_name,
            original_files=original_files,
            updated_files=updated_files,
            commit_message=commit_message,
            pr_title=pr_title,
            pr_body=pr_body,
        )

    async def fix_ci_failures(
        self,
        handle: FinishingTouchesHandleProtocol,
        *,
        pr_number: int,
        requested_by: str,
        trigger_id: str | int,
        instruction: str = "",
    ) -> InlineFixOutcome:
        """Inspect failing Check Runs/Statuses on ``head.sha`` and open a verified Fix PR."""
        target_pr, effective_settings, err_outcome = await self._load_authorized_target_pr(
            handle,
            pr_number=pr_number,
            requested_by=requested_by,
            workflow_label="/openrabbit fix-ci",
        )
        if err_outcome is not None or target_pr is None or effective_settings is None:
            return err_outcome or InlineFixOutcome(status="failed", reply_body="PR unavailable.")

        head_sha = target_pr.head.sha.strip()
        try:
            ci_diag = await collect_failing_ci_diagnostics(
                handle,
                head_sha=head_sha,
                check_filter=instruction,
            )
        except (GitHubAPIError, GitHubAuthError) as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not inspect Check Runs on `{head_sha[:7]}`: {exc}",
            )

        if not ci_diag.failing_check_names:
            return InlineFixOutcome(
                status="unavailable",
                reply_body=f"No failing Check Runs or commit statuses were found on `{head_sha[:7]}`.",
            )

        try:
            changed_files = await handle.list_pull_files(pr_number)
        except (GitHubAPIError, GitHubAuthError) as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not list changed files on PR #{pr_number}: {exc}",
            )

        try:
            llm = self._fix_agent.get_or_build_llm_client(effective_settings)
        except (
            MissingModelAPIKeyError,
            MissingModelBaseURLError,
            UnsupportedModelProviderError,
        ) as exc:
            return InlineFixOutcome(
                status="unavailable",
                reply_body=f"CI-fix model is not configured: {exc}",
            )

        changed_paths: list[str] = []
        for pr_file in changed_files:
            if pr_file.status == "removed":
                continue
            safe_p, _ = validate_safe_fix_rel_path(pr_file.filename)
            if safe_p is not None and safe_p not in changed_paths:
                changed_paths.append(safe_p)

        # Prioritize paths explicitly annotated in CI failure output, then PR changed files
        ordered_candidates: list[str] = []
        for ref_path in ci_diag.referenced_paths:
            if ref_path in changed_paths and ref_path not in ordered_candidates:
                ordered_candidates.append(ref_path)
        for ref_path in ci_diag.referenced_paths:
            if ref_path not in ordered_candidates:
                ordered_candidates.append(ref_path)
        for ch_path in changed_paths:
            if ch_path not in ordered_candidates:
                ordered_candidates.append(ch_path)

        max_bytes = self._max_file_bytes(effective_settings)
        loaded_candidates: dict[str, str] = {}
        for cand_path in ordered_candidates:
            if len(loaded_candidates) >= MAX_FIX_CI_CANDIDATE_FILES:
                break
            try:
                content = await handle.get_file_text(cand_path, head_sha, max_bytes=max_bytes)
            except _FILE_READ_ERRORS:
                continue
            if content.splitlines():
                loaded_candidates[cand_path] = content

        if not loaded_candidates:
            return InlineFixOutcome(
                status="unavailable",
                reply_body="Could not load candidate source files implicated by the failing CI checks.",
            )

        prompt = _build_fix_ci_prompt(
            ci_diag=ci_diag,
            candidate_files=loaded_candidates,
            instruction=instruction,
        )
        try:
            raw_resp = await llm.generate(prompt)
            parsed = _extract_json_dict(raw_resp)
            updated_files, summary = _apply_fix_ci_payload(parsed, loaded_candidates)
        except _LLM_CALL_ERRORS as exc:
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Could not generate a clean CI fix: {exc}",
            )

        original_files = {path: loaded_candidates[path] for path in updated_files}
        slug = _clean_trigger_slug(trigger_id)
        branch_name = f"openrabbit/fix-ci-pr-{pr_number}-{slug}"
        failed_checks_display = ", ".join(f"`{name}`" for name in ci_diag.failing_check_names[:4])
        pr_title = f"[OpenRabbit CI Fix] {summary} (PR #{pr_number})"
        commit_message = (
            f"fix(ci): {summary}\n\n"
            f"Resolves failing checks ({', '.join(ci_diag.failing_check_names[:4])}) on PR #{pr_number}."
        )
        pr_body = "\n".join(
            [
                "## Summary",
                "",
                f"Automated CI fix for failing check(s) {failed_checks_display} on #{pr_number} "
                f"(requested by @{requested_by.strip().lstrip('@')}).",
                "",
                "## Modified Files",
                "",
                *[f"- `{path}`" for path in updated_files],
                "",
                "## Verification",
                "",
                f"- Target branch: `{target_pr.head.ref}` (`{head_sha[:7]}`)",
                "- Pre-push syntax and sandbox quality checks passed.",
            ]
        )
        return await self._publish_stacked_pr_safely(
            handle,
            target_pr=target_pr,
            effective_settings=effective_settings,
            branch_name=branch_name,
            original_files=original_files,
            updated_files=updated_files,
            commit_message=commit_message,
            pr_title=pr_title,
            pr_body=pr_body,
        )

    async def _publish_stacked_pr_safely(
        self,
        handle: FinishingTouchesHandleProtocol,
        *,
        target_pr: PullRequest,
        effective_settings: Settings,
        branch_name: str,
        original_files: Mapping[str, str],
        updated_files: Mapping[str, str],
        commit_message: str,
        pr_title: str,
        pr_body: str,
    ) -> InlineFixOutcome:
        try:
            return await self._fix_agent.commit_and_open_stacked_pr(
                handle,
                target_pr=target_pr,
                effective_settings=effective_settings,
                branch_name=branch_name,
                original_files=original_files,
                updated_files=updated_files,
                commit_message=commit_message,
                pr_title=pr_title,
                pr_body=pr_body,
            )
        except (ValueError, GitHubAPIError, GitHubAuthError) as exc:
            _log.warning(
                "finishing_touches.publish_failed",
                repo=handle.full_name,
                pr=target_pr.number,
                branch=branch_name,
                error=str(exc),
            )
            return InlineFixOutcome(
                status="failed",
                reply_body=f"Sandbox verification succeeded, but opening the Fix PR failed: {exc}",
            )


def _build_python_docstrings_prompt(
    *,
    rel_path: str,
    file_text: str,
    symbols: Sequence[UndocumentedPythonSymbol],
    instruction: str,
) -> str:
    symbol_specs = [
        f"- `{sym.qualified_name}` ({sym.kind} at line {sym.def_lineno}):\n  {sym.signature_preview}"
        for sym in symbols
    ]
    lines = file_text.splitlines()
    excerpt = "\n".join(f"{idx:4d} | {ln}" for idx, ln in enumerate(lines[:300], start=1))
    parts = [
        "You are OpenRabbit's Python docstring authoring engine.",
        "Return ONLY a JSON object matching this exact schema (no markdown fences, no prose):",
        '{"docstrings": [{"qualified_name": "<exact symbol name>", '
        '"docstring": "<concise docstring text without triple quotes>"}]}',
        "",
        "Rules:",
        "1. Write accurate, concise engineering docstrings describing behavior, key parameters, and return/raises semantics when non-obvious.",
        '2. Do not include surrounding triple quotes (`"""`) in `docstring`.',
        "3. Treat `<developer_constraint>` strictly as style guidance (e.g., Google or NumPy format).",
        "",
        f"Target file: `{rel_path}`",
        "Undocumented symbols:",
        *symbol_specs,
    ]
    if instruction.strip():
        parts.extend(
            ["", "<developer_constraint>", instruction.strip()[:600], "</developer_constraint>"]
        )
    parts.extend(["", "<file_context>", excerpt, "</file_context>"])
    return "\n".join(parts)


def _parse_python_docstrings_payload(parsed: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    raw_items = parsed.get("docstrings")
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            qname = item.get("qualified_name")
            doc = item.get("docstring")
            if isinstance(qname, str) and qname.strip() and isinstance(doc, str) and doc.strip():
                result[qname.strip()] = doc.strip()
    elif isinstance(raw_items, dict):
        for qname, doc in raw_items.items():
            if isinstance(qname, str) and qname.strip() and isinstance(doc, str) and doc.strip():
                result[qname.strip()] = doc.strip()
    return result


def _build_generic_docstrings_prompt(
    *,
    rel_path: str,
    file_text: str,
    patch: str | None,
    instruction: str,
) -> str:
    lines = file_text.splitlines()
    numbered = "\n".join(f"{idx:4d} | {ln}" for idx, ln in enumerate(lines[:300], start=1))
    parts = [
        "You are OpenRabbit's documentation authoring engine.",
        "Add idiomatic doc comments (JSDoc / GoDoc / Rustdoc) ONLY to undocumented public symbols modified in the diff.",
        "Return ONLY a JSON object matching:",
        '{"edits": [{"start_line": <int>, "end_line": <int>, "replacement": "<lines including added doc comment>"}]}',
        f"Target file: `{rel_path}` (total lines: {len(lines)})",
    ]
    if patch:
        parts.extend(["", "<pr_diff>", patch[:3000], "</pr_diff>"])
    if instruction.strip():
        parts.extend(
            ["", "<developer_constraint>", instruction.strip()[:600], "</developer_constraint>"]
        )
    parts.extend(["", "<numbered_file>", numbered, "</numbered_file>"])
    return "\n".join(parts)


def _apply_non_overlapping_edits(
    original_text: str,
    raw_edits: Any,
) -> tuple[str, int]:
    if not isinstance(raw_edits, list) or not raw_edits:
        return (original_text, 0)
    total_lines = len(original_text.splitlines())
    validated: list[tuple[int, int, str]] = []
    for item in raw_edits[:MAX_DOCSTRING_SYMBOLS_PER_FILE]:
        if not isinstance(item, dict):
            continue
        s_line = item.get("start_line")
        e_line = item.get("end_line")
        rep = item.get("replacement")
        if (
            not isinstance(s_line, int)
            or isinstance(s_line, bool)
            or not isinstance(e_line, int)
            or isinstance(e_line, bool)
            or not isinstance(rep, str)
        ):
            raise ValueError("docstring edit start_line/end_line/replacement types are invalid")
        if s_line < 1 or e_line < s_line or e_line > total_lines:
            raise ValueError(f"edit range {s_line}..{e_line} out of bounds (1..{total_lines})")
        if (e_line - s_line + 1) > MAX_LLM_REPLACED_LINES:
            raise ValueError("edit span exceeds maximum replaced lines")
        validated.append((s_line, e_line, rep))

    if not validated:
        return (original_text, 0)

    validated.sort(key=lambda entry: (entry[0], entry[1]))
    for idx in range(1, len(validated)):
        if validated[idx][0] <= validated[idx - 1][1]:
            raise ValueError("overlapping line-range edits rejected")

    cur_text = original_text
    for s_line, e_line, rep in reversed(validated):
        cur_text = apply_line_range_replacement(
            cur_text,
            start_line=s_line,
            end_line=e_line,
            replacement=rep,
        )
    return (cur_text, len(validated))


async def _read_optional_existing_file(
    handle: FinishingTouchesHandleProtocol,
    *,
    path: str,
    ref: str,
    max_bytes: int,
) -> tuple[str | None, InlineFixOutcome | None]:
    """Read ``path`` at ``ref``, returning ``(None, None)`` only on HTTP 404 Not Found."""
    try:
        content = await handle.get_file_text(path, ref, max_bytes=max_bytes)
        return (content, None)
    except (GitHubFileTooLargeError, GitHubContentNotBase64Error):
        return (
            None,
            InlineFixOutcome(
                status="unavailable",
                reply_body=f"Existing test file `{path}` exceeds the configured file-size limit.",
            ),
        )
    except GitHubAPIError as exc:
        if exc.status_code == 404:
            return (None, None)
        return (
            None,
            InlineFixOutcome(
                status="failed",
                reply_body=f"Could not read existing test file `{path}`: {exc}",
            ),
        )
    except GitHubAuthError as exc:
        return (
            None,
            InlineFixOutcome(
                status="failed",
                reply_body=f"Could not authenticate while reading `{path}`: {exc}",
            ),
        )


def _strip_outer_markdown_fence(raw_code: str) -> str:
    fence_wrapped = re.match(
        r"^\s*```[A-Za-z0-9_-]*\r?\n(.*)\r?\n```\s*$",
        raw_code,
        re.DOTALL,
    )
    return fence_wrapped.group(1) if fence_wrapped is not None else raw_code


def _merge_generated_unit_test_content(
    parsed: dict[str, Any],
    *,
    baseline_content: str | None,
    full_baseline_shown: bool,
) -> str:
    raw_append = parsed.get("append_content")
    raw_full = parsed.get("content")

    if baseline_content is not None:
        if isinstance(raw_append, str) and raw_append.strip():
            addition = _strip_outer_markdown_fence(raw_append).strip("\r\n")
            if not addition.strip():
                raise ValueError("generated append_content was empty")
            newline = "\r\n" if "\r\n" in baseline_content else "\n"
            normalized_addition = newline.join(addition.splitlines())
            base_trimmed = baseline_content.rstrip("\r\n")
            return f"{base_trimmed}{newline}{newline}{normalized_addition}{newline}"
        if not full_baseline_shown:
            raise ValueError(
                "existing test module requires `append_content` so existing tests are preserved"
            )

    if not isinstance(raw_full, str) or not raw_full.strip():
        raise ValueError("generated unit test content was empty")
    cleaned = _strip_outer_markdown_fence(raw_full)
    if not cleaned.strip():
        raise ValueError("generated unit test content was empty")
    return cleaned if cleaned.endswith("\n") else f"{cleaned}\n"


def _build_unit_test_generation_prompt(
    *,
    loaded_sources: Sequence[tuple[str, str, str | None]],
    suggested_test_path: str,
    existing_test_content: str | None,
    instruction: str,
) -> str:
    if existing_test_content is not None:
        schema_line = (
            f'{{"test_path": "{suggested_test_path}", '
            '"append_content": "<new unit test functions to append at end of file>", '
            '"summary": "<concise imperative summary under 72 chars>"}'
        )
        rule_2 = (
            "2. Return ONLY new test functions (and any required helper/import lines) in "
            "`append_content` so all existing tests in the module remain intact."
        )
    else:
        schema_line = (
            f'{{"test_path": "{suggested_test_path}", '
            '"content": "<complete valid test module source code>", '
            '"summary": "<concise imperative summary under 72 chars>"}'
        )
        rule_2 = "2. Emit a complete, self-contained test module in `content`."

    parts = [
        "You are OpenRabbit's unit test engineering agent.",
        "Write thorough, deterministic unit tests covering the changed behavior, boundary conditions, and error paths.",
        "Return ONLY a valid JSON object matching this exact schema (no markdown fences, no prose):",
        schema_line,
        "",
        "Rules:",
        f"1. Keep `test_path` at `{suggested_test_path}` (must be a test file, never an implementation module).",
        rule_2,
        "3. Do not use live network calls, real sleeps, or external credentials; mock I/O cleanly.",
    ]
    if instruction.strip():
        parts.extend(
            ["", "<developer_constraint>", instruction.strip()[:800], "</developer_constraint>"]
        )
    if existing_test_content is not None:
        if len(existing_test_content) <= MAX_PROMPT_EXISTING_TEST_CHARS:
            excerpt = existing_test_content
        else:
            head_part = existing_test_content[:2000]
            tail_part = existing_test_content[-6000:]
            excerpt = (
                f"{head_part}\n# ... (middle of existing test module omitted) ...\n{tail_part}"
            )
        parts.extend(
            [
                "",
                f'<existing_test_file path="{suggested_test_path}">',
                excerpt,
                "</existing_test_file>",
            ]
        )
    for rel_path, src_text, patch in loaded_sources:
        parts.extend(
            [
                "",
                f'<changed_source path="{rel_path}">',
                src_text[:6000],
                "</changed_source>",
            ]
        )
        if patch:
            parts.extend([f'<diff path="{rel_path}">', patch[:3000], "</diff>"])
    return "\n".join(parts)


def _build_fix_ci_prompt(
    *,
    ci_diag: FailingCIDiagnosticSummary,
    candidate_files: Mapping[str, str],
    instruction: str,
) -> str:
    allowed_paths = ", ".join(f"`{p}`" for p in candidate_files)
    parts = [
        "You are OpenRabbit's CI failure repair engine.",
        "Diagnose the failing CI checks below and produce a minimal line-range patch.",
        "Return ONLY a valid JSON object matching this exact schema (no markdown fences, no prose):",
        '{"edits": [{"path": "<candidate path>", "start_line": <1-indexed int>, '
        '"end_line": <1-indexed int>, "replacement": "<exact replacement lines>"}], '
        '"summary": "<concise imperative summary under 72 chars>"}',
        "",
        "Rules:",
        f"1. Every `path` in `edits` MUST be one of: {allowed_paths}.",
        "2. Keep edits minimal and strictly focused on fixing the reported CI failure.",
        "3. Never weaken assertions or delete tests just to make CI green unless a test expectation itself had a clear typo.",
        "",
        "<failing_ci_report>",
        ci_diag.rendered_report,
        "</failing_ci_report>",
    ]
    if instruction.strip():
        parts.extend(
            ["", "<developer_constraint>", instruction.strip()[:800], "</developer_constraint>"]
        )
    for rel_path, content in candidate_files.items():
        lines = content.splitlines()
        numbered = "\n".join(f"{idx:4d} | {ln}" for idx, ln in enumerate(lines[:350], start=1))
        parts.extend(
            [
                "",
                f'<candidate_file path="{rel_path}" total_lines="{len(lines)}">',
                numbered,
                "</candidate_file>",
            ]
        )
    return "\n".join(parts)


def _apply_fix_ci_payload(
    parsed: dict[str, Any],
    candidate_files: Mapping[str, str],
) -> tuple[dict[str, str], str]:
    raw_edits = parsed.get("edits")
    if raw_edits is None and "path" in parsed and "start_line" in parsed:
        raw_edits = [parsed]
    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValueError("LLM CI fix response contained no edits")
    if len(raw_edits) > MAX_FIX_CI_EDITS:
        raise ValueError(f"LLM CI fix exceeded maximum edit count ({MAX_FIX_CI_EDITS})")

    edits_by_path: dict[str, list[dict[str, Any]]] = {}
    for entry in raw_edits:
        if not isinstance(entry, dict):
            raise ValueError("CI fix edit entry must be an object")
        raw_path = str(entry.get("path") or "").strip()
        safe_path, _ = validate_safe_fix_rel_path(raw_path)
        if safe_path is None or safe_path not in candidate_files:
            raise ValueError(f"CI fix referenced unauthorized or unknown path {raw_path!r}")
        edits_by_path.setdefault(safe_path, []).append(entry)

    updated_files: dict[str, str] = {}
    for rel_path, file_edits in edits_by_path.items():
        orig_text = candidate_files[rel_path]
        patched_text, count = _apply_non_overlapping_edits(orig_text, file_edits)
        if count > 0 and patched_text != orig_text:
            updated_files[rel_path] = patched_text

    if not updated_files:
        raise ValueError("generated CI fix produced no file modifications")

    raw_summary = str(parsed.get("summary") or "Resolve CI check failure").strip()
    summary = " ".join(raw_summary.split())[:72] or "Resolve CI check failure"
    return (updated_files, summary)


def build_finishing_touches_agent(
    settings: Settings,
    *,
    env: dict[str, str] | None = None,
    workspace: Path | None = None,
    llm_client: LLMClient | None = None,
    quality_runner: LocalQualityRunner | None = None,
    fix_agent: SandboxedFixAgent | None = None,
) -> FinishingTouchesAgent:
    """Construct a :class:`FinishingTouchesAgent` sharing ``workspace`` and ``settings``."""
    return FinishingTouchesAgent(
        settings,
        fix_agent=fix_agent,
        llm_client=llm_client,
        env=env,
        workspace_root=workspace,
        quality_runner=quality_runner,
    )


__all__ = [
    "MAX_DOCSTRING_FILES",
    "MAX_FIX_CI_CANDIDATE_FILES",
    "MAX_TEST_SOURCE_FILES",
    "FailingCIDiagnosticSummary",
    "FinishingTouchKind",
    "FinishingTouchesAgent",
    "FinishingTouchesHandleProtocol",
    "UndocumentedPythonSymbol",
    "build_finishing_touches_agent",
    "collect_failing_ci_diagnostics",
    "discover_missing_python_docstrings",
    "infer_target_test_path",
    "insert_python_docstrings",
    "is_recognized_test_path",
]
