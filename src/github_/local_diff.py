"""Local Git working-tree, staged-index, and branch diff collector (OP-221).

Builds a typed :class:`~github_.pr.PullRequestPayload` directly from a local
Git repository so ``openrabbit review --local``, ``--staged``, and
``--branch <base>`` can execute the full multi-agent + security + quality-gate
pipeline before opening a pull request, with zero GitHub API calls or tokens.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath

from github_.client import GitHubFileTooLargeError, RawSizedText
from github_.diff import parse_patch
from github_.models import (
    CommitAuthor,
    CommitInfo,
    FileStatus,
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestRef,
    User,
)
from github_.pr import ParsedFile, PullRequestPayload

EMPTY_GIT_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO_COMMIT_SHA = "0" * 40
MAX_UNTRACKED_FILE_BYTES = 524_288
_GIT_SUBPROCESS_TIMEOUT_SECONDS = 30.0
_MAX_BASE_REF_LEN = 256
_BINARY_SNIFF_BYTES = 8192

_GITHUB_REMOTE_RE = re.compile(
    r"(?:github\.com[:/]|^[^:/]+:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_CHAR_ESCAPES: dict[str, bytes] = {
    "a": b"\a",
    "b": b"\b",
    "t": b"\t",
    "n": b"\n",
    "v": b"\v",
    "f": b"\f",
    "r": b"\r",
    '"': b'"',
    "\\": b"\\",
}


class LocalDiffMode(StrEnum):
    """Supported Pre-PR local Git diff review targets."""

    LOCAL = "local"
    STAGED = "staged"
    BRANCH = "branch"


class LocalDiffError(RuntimeError):
    """Raised when local Git state cannot be inspected safely."""


@dataclass(frozen=True)
class LocalDiffCollection:
    """Collected local Git diff payload and provenance metadata."""

    payload: PullRequestPayload
    mode: LocalDiffMode
    repo_root: Path
    repo_label: str
    branch_name: str
    base_ref: str
    base_sha: str
    head_sha: str
    source_loader: LocalSourceLoader


def validate_local_git_ref(base_ref: str) -> str:
    """Validate a caller-supplied Git revision string against option/range injection."""
    cleaned = base_ref.strip()
    if not cleaned:
        raise LocalDiffError("Git base reference must not be empty.")
    if len(cleaned) > _MAX_BASE_REF_LEN:
        raise LocalDiffError(
            f"Git base reference exceeds maximum length of {_MAX_BASE_REF_LEN} characters."
        )
    if cleaned.startswith("-"):
        raise LocalDiffError(
            f"Invalid Git base reference {base_ref!r}: leading '-' is not permitted."
        )
    if ".." in cleaned or "@{" in cleaned or "\\" in cleaned or ":" in cleaned:
        raise LocalDiffError(
            f"Invalid Git base reference {base_ref!r}: range, reflog, and pathspec syntax are not permitted."
        )
    for ch in cleaned:
        code = ord(ch)
        if code < 32 or code == 127 or ch.isspace():
            raise LocalDiffError(
                f"Invalid Git base reference {base_ref!r}: control characters and whitespace are not permitted."
            )
    return cleaned


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    allow_exit_codes: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            shell=False,
            capture_output=True,
            timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise LocalDiffError("git executable was not found on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise LocalDiffError("git command timed out while inspecting local workspace.") from exc

    if proc.returncode not in allow_exit_codes:
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        detail = stderr_text.splitlines()[0] if stderr_text else f"exit code {proc.returncode}"
        raise LocalDiffError(f"git {args[0]} failed: {detail}")
    return proc


def resolve_git_repo_root(workspace: Path) -> Path:
    """Return the enclosing Git working-tree root for ``workspace``."""
    resolved = workspace.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise LocalDiffError(f"Workspace directory does not exist: {resolved}")
    proc = _run_git(resolved, ["rev-parse", "--show-toplevel"], allow_exit_codes=(0, 128))
    if proc.returncode != 0:
        raise LocalDiffError(f"{resolved} is not inside a Git working tree.")
    top_raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if not top_raw:
        raise LocalDiffError(f"Could not determine Git root for {resolved}.")
    return Path(top_raw).resolve()


def _safe_repo_rel_posix(raw_path: str) -> str | None:
    cleaned = raw_path.strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        return None
    pure = PurePosixPath(cleaned)
    parts = pure.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None
    return "/".join(parts)


def _resolve_contained_worktree_file(repo_root: Path, rel_posix: str) -> Path | None:
    safe_rel = _safe_repo_rel_posix(rel_posix)
    if safe_rel is None:
        return None
    candidate = repo_root / Path(safe_rel)
    try:
        if candidate.is_symlink():
            resolved_target = candidate.resolve(strict=True)
            resolved_target.relative_to(repo_root)
            return resolved_target
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(repo_root)
    except (OSError, ValueError):
        return None
    return resolved


class LocalSourceLoader:
    """Offline :class:`~review_controls.SourceLoader` for AST rules and size checks."""

    def __init__(self, repo_root: Path, mode: LocalDiffMode) -> None:
        self._repo_root = repo_root.resolve()
        self._mode = mode

    async def __call__(self, path: str, ref: str, *, max_bytes: int) -> str:
        del ref
        return await asyncio.to_thread(self._read_sync, path, max_bytes=max_bytes)

    def _read_sync(self, path: str, *, max_bytes: int) -> str:
        safe_rel = _safe_repo_rel_posix(path)
        if safe_rel is None:
            raise FileNotFoundError(f"unsafe repository path: {path!r}")

        if self._mode is LocalDiffMode.LOCAL:
            raw = self._read_working_tree_bytes(safe_rel, max_bytes=max_bytes)
        elif self._mode is LocalDiffMode.STAGED:
            raw = self._read_git_object_bytes(f":{safe_rel}", max_bytes=max_bytes)
        else:
            raw = self._read_git_object_bytes(f"HEAD:{safe_rel}", max_bytes=max_bytes)

        decoded = raw.decode("utf-8", errors="replace")
        return RawSizedText(decoded, raw_size_bytes=len(raw))

    def _read_working_tree_bytes(self, safe_rel: str, *, max_bytes: int) -> bytes:
        target = _resolve_contained_worktree_file(self._repo_root, safe_rel)
        if target is None or not target.is_file():
            raise FileNotFoundError(f"working-tree file unavailable: {safe_rel}")
        actual_size = target.stat().st_size
        if actual_size > max_bytes:
            raise GitHubFileTooLargeError(actual_size=actual_size, max_bytes=max_bytes)
        data = target.read_bytes()
        if len(data) > max_bytes:
            raise GitHubFileTooLargeError(actual_size=len(data), max_bytes=max_bytes)
        return data

    def _read_git_object_bytes(self, object_spec: str, *, max_bytes: int) -> bytes:
        size_proc = _run_git(
            self._repo_root,
            ["cat-file", "-s", object_spec],
            allow_exit_codes=(0, 128),
        )
        if size_proc.returncode != 0:
            raise FileNotFoundError(f"git object unavailable: {object_spec}")
        try:
            actual_size = int(size_proc.stdout.decode("ascii", errors="ignore").strip())
        except ValueError as exc:
            raise FileNotFoundError(f"invalid git object size for {object_spec}") from exc
        if actual_size > max_bytes:
            raise GitHubFileTooLargeError(actual_size=actual_size, max_bytes=max_bytes)
        blob_proc = _run_git(
            self._repo_root,
            ["cat-file", "blob", object_spec],
            allow_exit_codes=(0, 128),
        )
        if blob_proc.returncode != 0:
            raise FileNotFoundError(f"git blob unavailable: {object_spec}")
        data = blob_proc.stdout
        if len(data) > max_bytes:
            raise GitHubFileTooLargeError(actual_size=len(data), max_bytes=max_bytes)
        return data


def _unquote_git_path(raw: str) -> str:
    stripped = raw.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        inner = stripped[1:-1]
        buf = bytearray()
        idx = 0
        while idx < len(inner):
            ch = inner[idx]
            if ch == "\\" and idx + 1 < len(inner):
                oct_match = _OCTAL_ESCAPE_RE.match(inner, idx)
                if oct_match is not None:
                    buf.append(int(oct_match.group(1), 8))
                    idx = oct_match.end()
                    continue
                nxt = inner[idx + 1]
                escaped = _CHAR_ESCAPES.get(nxt)
                if escaped is not None:
                    buf.extend(escaped)
                else:
                    buf.extend(nxt.encode("utf-8"))
                idx += 2
                continue
            buf.extend(ch.encode("utf-8"))
            idx += 1
        return buf.decode("utf-8", errors="replace")
    return stripped


def _strip_diff_prefix(raw_path: str, prefix: str) -> str:
    unquoted = _unquote_git_path(raw_path)
    if unquoted == "/dev/null":
        return "/dev/null"
    if unquoted.startswith(prefix):
        return unquoted[len(prefix) :]
    return unquoted


def _parse_diff_git_header(line: str) -> tuple[str, str]:
    rest = line[len("diff --git ") :].strip()
    if not rest:
        return "", ""
    if rest.startswith('"'):
        # Scan end of first quoted token
        idx = 1
        while idx < len(rest):
            if rest[idx] == "\\":
                idx += 2
                continue
            if rest[idx] == '"':
                first = rest[: idx + 1]
                second = rest[idx + 1 :].strip()
                return _strip_diff_prefix(first, "a/"), _strip_diff_prefix(second, "b/")
            idx += 1
    # Unquoted: check exact duplicate `a/<p> b/<p>` first so paths containing spaces work
    if rest.startswith("a/"):
        body = rest[2:]
        marker = " b/"
        pos = 0
        while True:
            found = body.find(marker, pos)
            if found == -1:
                break
            left = body[:found]
            right = body[found + len(marker) :]
            if left == right:
                return left, right
            pos = found + 1
        first_split = body.find(marker)
        if first_split != -1:
            return body[:first_split], body[first_split + len(marker) :]
    parts = rest.split(" ", 1)
    if len(parts) == 2:
        return _strip_diff_prefix(parts[0], "a/"), _strip_diff_prefix(parts[1], "b/")
    return _strip_diff_prefix(rest, "a/"), _strip_diff_prefix(rest, "b/")


def parse_unified_git_diff(diff_text: str) -> list[ParsedFile]:
    """Parse multi-file ``git diff`` output into :class:`~github_.pr.ParsedFile` items."""
    if not diff_text.strip():
        return []

    parsed_files: list[ParsedFile] = []
    sections: list[list[str]] = []
    current_section: list[str] | None = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if current_section is not None:
                sections.append(current_section)
            current_section = [line]
        elif current_section is not None:
            current_section.append(line)
    if current_section is not None:
        sections.append(current_section)

    for sec in sections:
        old_path, new_path = _parse_diff_git_header(sec[0])
        status: FileStatus = "modified"
        previous_filename: str | None = None
        is_binary = False
        in_hunks = False
        hunk_lines: list[str] = []

        for line in sec[1:]:
            if in_hunks:
                hunk_lines.append(line)
                continue
            if line.startswith("@@ "):
                in_hunks = True
                hunk_lines.append(line)
                continue
            if line.startswith("new file mode "):
                status = "added"
            elif line.startswith("deleted file mode "):
                status = "removed"
            elif line.startswith("rename from "):
                status = "renamed"
                old_path = _unquote_git_path(line[len("rename from ") :])
            elif line.startswith("rename to "):
                status = "renamed"
                new_path = _unquote_git_path(line[len("rename to ") :])
            elif line.startswith("copy from "):
                status = "copied"
                old_path = _unquote_git_path(line[len("copy from ") :])
            elif line.startswith("copy to "):
                status = "copied"
                new_path = _unquote_git_path(line[len("copy to ") :])
            elif line.startswith("--- "):
                minus_target = line[4:].split("\t", 1)[0].strip()
                parsed_old = _strip_diff_prefix(minus_target, "a/")
                if parsed_old == "/dev/null":
                    status = "added"
                elif parsed_old:
                    old_path = parsed_old
            elif line.startswith("+++ "):
                plus_target = line[4:].split("\t", 1)[0].strip()
                parsed_new = _strip_diff_prefix(plus_target, "b/")
                if parsed_new == "/dev/null":
                    status = "removed"
                elif parsed_new:
                    new_path = parsed_new
            elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
                is_binary = True

        target_raw = old_path if status == "removed" else (new_path or old_path)
        safe_filename = _safe_repo_rel_posix(target_raw)
        if safe_filename is None:
            continue

        if status in {"renamed", "copied"} and old_path:
            safe_prev = _safe_repo_rel_posix(old_path)
            if safe_prev is not None and safe_prev != safe_filename:
                previous_filename = safe_prev

        if is_binary or not hunk_lines:
            patch_str: str | None = None
            hunks = []
            additions = 0
            deletions = 0
        else:
            patch_str = "\n".join(hunk_lines)
            hunks = parse_patch(patch_str)
            additions = sum(
                1 for hunk in hunks for diff_ln in hunk.lines if diff_ln.kind == "addition"
            )
            deletions = sum(
                1 for hunk in hunks for diff_ln in hunk.lines if diff_ln.kind == "deletion"
            )

        pr_file = PullRequestFile(
            filename=safe_filename,
            status=status,
            additions=additions,
            deletions=deletions,
            changes=additions + deletions,
            patch=patch_str,
            previous_filename=previous_filename,
        )
        parsed_files.append(ParsedFile(file=pr_file, hunks=hunks))

    return parsed_files


def _collect_untracked_files(
    repo_root: Path,
    *,
    existing_paths: set[str],
) -> list[ParsedFile]:
    proc = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard", "-z"])
    if not proc.stdout:
        return []

    added: list[ParsedFile] = []
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        rel_str = raw_entry.decode("utf-8", errors="replace")
        safe_rel = _safe_repo_rel_posix(rel_str)
        if safe_rel is None or safe_rel in existing_paths:
            continue
        target = _resolve_contained_worktree_file(repo_root, safe_rel)
        if target is None or not target.is_file():
            continue
        try:
            file_size = target.stat().st_size
            if file_size > MAX_UNTRACKED_FILE_BYTES:
                pr_file = PullRequestFile(
                    filename=safe_rel,
                    status="added",
                    additions=0,
                    deletions=0,
                    changes=0,
                    patch=None,
                )
                added.append(ParsedFile(file=pr_file, hunks=[]))
                existing_paths.add(safe_rel)
                continue
            raw_bytes = target.read_bytes()
        except OSError:
            continue

        if not raw_bytes or b"\x00" in raw_bytes[:_BINARY_SNIFF_BYTES]:
            pr_file = PullRequestFile(
                filename=safe_rel,
                status="added",
                additions=0,
                deletions=0,
                changes=0,
                patch=None,
            )
            added.append(ParsedFile(file=pr_file, hunks=[]))
            existing_paths.add(safe_rel)
            continue

        text = raw_bytes.decode("utf-8", errors="replace")
        lines = text.splitlines()
        line_count = len(lines)
        patch_lines = [f"@@ -0,0 +1,{line_count} @@", *(f"+{ln}" for ln in lines)]
        if not text.endswith(("\n", "\r")):
            patch_lines.append(r"\ No newline at end of file")
        patch_str = "\n".join(patch_lines)
        hunks = parse_patch(patch_str)
        pr_file = PullRequestFile(
            filename=safe_rel,
            status="added",
            additions=line_count,
            deletions=0,
            changes=line_count,
            patch=patch_str,
        )
        added.append(ParsedFile(file=pr_file, hunks=hunks))
        existing_paths.add(safe_rel)

    return added


def _detect_repo_label(repo_root: Path, configured_repo: str | None) -> str:
    if configured_repo and configured_repo.strip():
        return configured_repo.strip()
    remote_proc = _run_git(
        repo_root,
        ["config", "--get", "remote.origin.url"],
        allow_exit_codes=(0, 1),
    )
    if remote_proc.returncode == 0:
        remote_url = remote_proc.stdout.decode("utf-8", errors="replace").strip()
        match = _GITHUB_REMOTE_RE.search(remote_url)
        if match is not None:
            return match.group(1)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", repo_root.name).strip("-") or "workspace"
    return f"local/{safe_name}"


def _detect_git_author_login(repo_root: Path) -> str:
    proc = _run_git(repo_root, ["config", "--get", "user.name"], allow_exit_codes=(0, 1))
    raw = proc.stdout.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else ""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip("-")
    return cleaned or "local-developer"


def _detect_branch_and_head(repo_root: Path) -> tuple[str, str | None]:
    branch_proc = _run_git(
        repo_root,
        ["symbolic-ref", "--quiet", "--short", "HEAD"],
        allow_exit_codes=(0, 1, 128),
    )
    branch = (
        branch_proc.stdout.decode("utf-8", errors="replace").strip()
        if branch_proc.returncode == 0
        else ""
    ) or "DETACHED"

    head_proc = _run_git(
        repo_root,
        ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        allow_exit_codes=(0, 1, 128),
    )
    head_sha = (
        head_proc.stdout.decode("ascii", errors="ignore").strip()
        if head_proc.returncode == 0
        else ""
    )
    return branch, (head_sha if len(head_sha) == 40 else None)


def _collect_commit_range(
    repo_root: Path,
    *,
    merge_base_sha: str,
    head_sha: str,
    author_login: str,
) -> list[PullRequestCommit]:
    log_proc = _run_git(
        repo_root,
        [
            "log",
            "--reverse",
            "--format=%H%x1f%an%x1f%ae%x1f%aI%x1f%B%x1e",
            f"{merge_base_sha}..{head_sha}",
        ],
    )
    raw = log_proc.stdout.decode("utf-8", errors="replace")
    commits: list[PullRequestCommit] = []
    for record in raw.split("\x1e"):
        stripped = record.strip()
        if not stripped:
            continue
        fields = stripped.split("\x1f", 4)
        if len(fields) != 5:
            continue
        sha, name, email, iso_date, message = fields
        parsed_dt: datetime | None = None
        try:
            parsed_dt = datetime.fromisoformat(iso_date.strip())
        except ValueError:
            parsed_dt = None
        commits.append(
            PullRequestCommit(
                sha=sha.strip(),
                commit=CommitInfo(
                    message=message.strip(),
                    author=CommitAuthor(
                        name=name.strip() or None,
                        email=email.strip() or None,
                        date=parsed_dt,
                    ),
                ),
                author=User(login=author_login, id=0),
            )
        )
    return commits


def collect_local_git_payload(
    workspace: Path,
    *,
    mode: LocalDiffMode | str = LocalDiffMode.LOCAL,
    base_ref: str | None = None,
    configured_repo: str | None = None,
    include_untracked: bool = True,
) -> LocalDiffCollection:
    """Collect a local Git diff into a :class:`~github_.pr.PullRequestPayload`."""
    resolved_mode = mode if isinstance(mode, LocalDiffMode) else LocalDiffMode(str(mode).lower())
    repo_root = resolve_git_repo_root(workspace)
    repo_label = _detect_repo_label(repo_root, configured_repo)
    author_login = _detect_git_author_login(repo_root)
    branch_name, head_commit = _detect_branch_and_head(repo_root)
    effective_head_sha = head_commit or ZERO_COMMIT_SHA
    commits: list[PullRequestCommit] = []

    if resolved_mode is LocalDiffMode.LOCAL:
        compare_target = head_commit or EMPTY_GIT_TREE_SHA
        diff_proc = _run_git(
            repo_root,
            [
                "diff",
                "--no-ext-diff",
                "--no-color",
                "--find-renames",
                "--unified=3",
                compare_target,
            ],
        )
        files = parse_unified_git_diff(diff_proc.stdout.decode("utf-8", errors="replace"))
        if include_untracked:
            seen_paths = {item.path for item in files}
            files.extend(_collect_untracked_files(repo_root, existing_paths=seen_paths))
        resolved_base_ref = "HEAD" if head_commit is not None else "EMPTY_TREE"
        resolved_base_sha = compare_target
        title = f"Local uncommitted changes on {branch_name}"
    elif resolved_mode is LocalDiffMode.STAGED:
        compare_target = head_commit or EMPTY_GIT_TREE_SHA
        diff_proc = _run_git(
            repo_root,
            [
                "diff",
                "--cached",
                "--no-ext-diff",
                "--no-color",
                "--find-renames",
                "--unified=3",
                compare_target,
            ],
        )
        files = parse_unified_git_diff(diff_proc.stdout.decode("utf-8", errors="replace"))
        resolved_base_ref = "HEAD" if head_commit is not None else "EMPTY_TREE"
        resolved_base_sha = compare_target
        title = f"Staged changes on {branch_name}"
    else:
        if base_ref is None:
            raise LocalDiffError("--branch requires a base Git reference (for example 'main').")
        cleaned_base = validate_local_git_ref(base_ref)
        if head_commit is None:
            raise LocalDiffError(
                "Cannot run --branch diff in a repository without an initial HEAD commit."
            )
        verify_proc = _run_git(
            repo_root,
            ["rev-parse", "--verify", "--quiet", f"{cleaned_base}^{{commit}}"],
            allow_exit_codes=(0, 1, 128),
        )
        base_commit = (
            verify_proc.stdout.decode("ascii", errors="ignore").strip()
            if verify_proc.returncode == 0
            else ""
        )
        if len(base_commit) != 40:
            raise LocalDiffError(f"Git base revision {cleaned_base!r} could not be resolved.")

        mb_proc = _run_git(
            repo_root,
            ["merge-base", base_commit, head_commit],
            allow_exit_codes=(0, 1),
        )
        merge_base = (
            mb_proc.stdout.decode("ascii", errors="ignore").strip()
            if mb_proc.returncode == 0
            else ""
        )
        compare_base = merge_base if len(merge_base) == 40 else base_commit
        diff_proc = _run_git(
            repo_root,
            [
                "diff",
                "--no-ext-diff",
                "--no-color",
                "--find-renames",
                "--unified=3",
                compare_base,
                head_commit,
            ],
        )
        files = parse_unified_git_diff(diff_proc.stdout.decode("utf-8", errors="replace"))
        commits = _collect_commit_range(
            repo_root,
            merge_base_sha=compare_base,
            head_sha=head_commit,
            author_login=author_login,
        )
        resolved_base_ref = cleaned_base
        resolved_base_sha = compare_base
        title = f"Branch diff {branch_name} vs {cleaned_base}"

    now = datetime.now(UTC)
    owner_part = repo_label.split("/", 1)[0] if "/" in repo_label else "local"
    pr_model = PullRequest(
        number=0,
        title=title,
        state="open",
        draft=False,
        user=User(login=author_login, id=0),
        head=PullRequestRef.model_validate(
            {
                "ref": branch_name,
                "sha": effective_head_sha,
                "label": f"{owner_part}:{branch_name}",
                "repo": {"id": 0, "full_name": repo_label},
            }
        ),
        base=PullRequestRef.model_validate(
            {
                "ref": resolved_base_ref,
                "sha": resolved_base_sha,
                "label": f"{owner_part}:{resolved_base_ref}",
                "repo": {"id": 0, "full_name": repo_label},
            }
        ),
        created_at=now,
        updated_at=now,
        body=f"Local OpenRabbit pre-PR review ({resolved_mode.value}).",
        merged=False,
    )
    payload = PullRequestPayload(
        pull_request=pr_model,
        files=files,
        commits=commits,
        linked_issues=[],
    )
    return LocalDiffCollection(
        payload=payload,
        mode=resolved_mode,
        repo_root=repo_root,
        repo_label=repo_label,
        branch_name=branch_name,
        base_ref=resolved_base_ref,
        base_sha=resolved_base_sha,
        head_sha=effective_head_sha,
        source_loader=LocalSourceLoader(repo_root, resolved_mode),
    )


__all__ = [
    "EMPTY_GIT_TREE_SHA",
    "MAX_UNTRACKED_FILE_BYTES",
    "ZERO_COMMIT_SHA",
    "LocalDiffCollection",
    "LocalDiffError",
    "LocalDiffMode",
    "LocalSourceLoader",
    "collect_local_git_payload",
    "parse_unified_git_diff",
    "resolve_git_repo_root",
    "validate_local_git_ref",
]
