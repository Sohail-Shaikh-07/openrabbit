"""Unit tests for ``github_.local_diff`` (OP-221)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from github_.client import GitHubFileTooLargeError
from github_.local_diff import (
    EMPTY_GIT_TREE_SHA,
    ZERO_COMMIT_SHA,
    LocalDiffError,
    LocalDiffMode,
    collect_local_git_payload,
    parse_unified_git_diff,
    validate_local_git_ref,
)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        shell=False,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")


def _init_git_repo(repo_dir: Path) -> None:
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Alice Reviewer")
    _git(repo_dir, "config", "user.email", "alice@example.com")
    _git(repo_dir, "config", "commit.gpgsign", "false")


def test_validate_local_git_ref_accepts_safe_revisions_and_rejects_injection() -> None:
    assert validate_local_git_ref("main") == "main"
    assert validate_local_git_ref("origin/main") == "origin/main"
    assert validate_local_git_ref("HEAD~1") == "HEAD~1"
    assert validate_local_git_ref("  v2.4.0  ") == "v2.4.0"

    for unsafe in (
        "",
        "   ",
        "-n",
        "--output=/tmp/evil",
        "main..HEAD",
        "HEAD@{1}",
        "main:src/app.py",
        "main\\sub",
        "main branch",
        "main\x00evil",
        "a" * 300,
    ):
        with pytest.raises(LocalDiffError):
            validate_local_git_ref(unsafe)


def test_parse_unified_git_diff_handles_renames_quoted_paths_and_binaries() -> None:
    diff_text = "\n".join(
        [
            "diff --git a/src/old.py b/src/new.py",
            "similarity index 82%",
            "rename from src/old.py",
            "rename to src/new.py",
            "index 1111111..2222222 100644",
            "--- a/src/old.py",
            "+++ b/src/new.py",
            "@@ -1,2 +1,3 @@",
            " def greet():",
            '-    return "hi"',
            '+    return "hello"',
            "+    # updated",
            'diff --git "a/docs/my guide.md" "b/docs/my guide.md"',
            "new file mode 100644",
            "index 0000000..3333333",
            "--- /dev/null",
            '+++ "b/docs/my guide.md"',
            "@@ -0,0 +1 @@",
            "+# Guide",
            "diff --git a/assets/icon.png b/assets/icon.png",
            "new file mode 100644",
            "index 0000000..4444444",
            "Binary files /dev/null and b/assets/icon.png differ",
        ]
    )
    files = parse_unified_git_diff(diff_text)
    assert len(files) == 3

    renamed = files[0]
    assert renamed.path == "src/new.py"
    assert renamed.status == "renamed"
    assert renamed.file.previous_filename == "src/old.py"
    assert renamed.file.additions == 2
    assert renamed.file.deletions == 1
    assert not renamed.is_binary

    quoted = files[1]
    assert quoted.path == "docs/my guide.md"
    assert quoted.status == "added"
    assert quoted.file.additions == 1

    binary = files[2]
    assert binary.path == "assets/icon.png"
    assert binary.status == "added"
    assert binary.is_binary


def test_collect_local_git_payload_unborn_repo_supports_local_and_staged(
    tmp_path: Path,
) -> None:
    _init_git_repo(tmp_path)
    (tmp_path / "staged.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "untracked.py").write_text("y = 2\n", encoding="utf-8")
    _git(tmp_path, "add", "staged.py")

    staged = collect_local_git_payload(tmp_path, mode=LocalDiffMode.STAGED)
    assert staged.head_sha == ZERO_COMMIT_SHA
    assert staged.base_sha == EMPTY_GIT_TREE_SHA
    assert [f.path for f in staged.payload.files] == ["staged.py"]

    local = collect_local_git_payload(tmp_path, mode=LocalDiffMode.LOCAL)
    assert {f.path for f in local.payload.files} == {"staged.py", "untracked.py"}

    with pytest.raises(LocalDiffError, match="initial HEAD commit"):
        collect_local_git_payload(tmp_path, mode=LocalDiffMode.BRANCH, base_ref="main")


def test_collect_local_git_payload_local_staged_and_branch_modes(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    _git(tmp_path, "remote", "add", "origin", "https://github.com/acme/demo-app.git")

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    app_py = src_dir / "app.py"
    app_py.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    _git(tmp_path, "add", "src/app.py")
    _git(tmp_path, "commit", "-m", "initial commit")

    # Feature branch commit
    _git(tmp_path, "checkout", "-b", "feature/math")
    app_py.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "src/app.py")
    _git(tmp_path, "commit", "-m", "feat: add mul helper")

    # Stage an index change and also add a distinct unstaged working-tree edit + untracked files
    app_py.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b  # staged\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "src/app.py")
    app_py.write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b  # working-tree\n",
        encoding="utf-8",
    )
    (src_dir / "extra.py").write_text("EXTRA = True\n", encoding="utf-8")
    (src_dir / "blob.bin").write_bytes(b"\x89PNG\r\n\x00\x01\x02")

    # 1. --staged sees only the staged index version and reads `:src/app.py`
    staged = collect_local_git_payload(tmp_path, mode=LocalDiffMode.STAGED)
    assert staged.repo_label == "acme/demo-app"
    assert staged.branch_name == "feature/math"
    assert [f.path for f in staged.payload.files] == ["src/app.py"]
    assert "# staged" in (staged.payload.files[0].file.patch or "")
    staged_src = asyncio.run(staged.source_loader("src/app.py", staged.head_sha, max_bytes=4096))
    assert "# staged" in staged_src
    assert "# working-tree" not in staged_src

    # 2. --local sees working-tree changes + untracked text & binary files
    local = collect_local_git_payload(tmp_path, mode=LocalDiffMode.LOCAL)
    by_path = {f.path: f for f in local.payload.files}
    assert set(by_path) == {"src/app.py", "src/extra.py", "src/blob.bin"}
    assert "# working-tree" in (by_path["src/app.py"].file.patch or "")
    assert "+EXTRA = True" in (by_path["src/extra.py"].file.patch or "")
    assert by_path["src/blob.bin"].is_binary
    local_src = asyncio.run(local.source_loader("src/app.py", local.head_sha, max_bytes=4096))
    assert "# working-tree" in local_src

    local_tracked_only = collect_local_git_payload(
        tmp_path,
        mode=LocalDiffMode.LOCAL,
        include_untracked=False,
    )
    assert [f.path for f in local_tracked_only.payload.files] == ["src/app.py"]

    # 3. --branch main sees committed feature branch diff & commit log, ignoring dirty worktree
    branch_diff = collect_local_git_payload(
        tmp_path,
        mode=LocalDiffMode.BRANCH,
        base_ref="main",
    )
    assert [f.path for f in branch_diff.payload.files] == ["src/app.py"]
    assert "def mul" in (branch_diff.payload.files[0].file.patch or "")
    assert "# working-tree" not in (branch_diff.payload.files[0].file.patch or "")
    assert len(branch_diff.payload.commits) == 1
    assert "feat: add mul helper" in branch_diff.payload.commits[0].commit.message

    # Size limit check on LocalSourceLoader
    with pytest.raises(GitHubFileTooLargeError) as exc_info:
        asyncio.run(branch_diff.source_loader("src/app.py", branch_diff.head_sha, max_bytes=10))
    assert exc_info.value.actual_size > 10


def test_collect_local_git_payload_rejects_non_git_workspace(tmp_path: Path) -> None:
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    with pytest.raises(LocalDiffError, match="not inside a Git working tree"):
        collect_local_git_payload(plain_dir, mode=LocalDiffMode.LOCAL)
