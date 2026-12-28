"""Shared diff extraction utilities for deterministic PR security and code-health scanners."""

from __future__ import annotations


def normalize_repo_rel_path(file_path: str) -> str:
    """Normalize path separators and strip leading ``./`` or ``/`` while preserving dotfiles."""
    normalized = file_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    return "" if normalized == "." else normalized


def extract_file_path(file_obj: object) -> str:
    """Resolve the normalized repository-relative path from a PR file or ParsedFile."""
    direct = getattr(file_obj, "path", None)
    if isinstance(direct, str) and direct:
        return direct
    filename = getattr(file_obj, "filename", None)
    if isinstance(filename, str) and filename:
        return filename
    nested = getattr(file_obj, "file", None)
    nested_name = getattr(nested, "filename", None)
    if isinstance(nested_name, str) and nested_name:
        return nested_name
    return ""


def extract_added_lines(file_obj: object) -> list[tuple[int, str]]:
    """Return ``(1-based new_line_number, line_text)`` pairs for added lines in a PR file."""
    if bool(getattr(file_obj, "is_binary", False)):
        return []
    status = str(getattr(file_obj, "status", "") or "").lower()
    if status == "removed":
        return []

    hunks = getattr(file_obj, "hunks", None)
    if not isinstance(hunks, list):
        raw_patch = getattr(file_obj, "patch", None)
        if raw_patch is None:
            nested = getattr(file_obj, "file", None)
            raw_patch = getattr(nested, "patch", None)
        if isinstance(raw_patch, str) and raw_patch:
            from github_.diff import parse_patch

            hunks = parse_patch(raw_patch)
        else:
            return []

    additions: list[tuple[int, str]] = []
    for hunk in hunks:
        new_line = int(getattr(hunk, "new_start", 0) or 0)
        hunk_lines = getattr(hunk, "lines", None)
        if not isinstance(hunk_lines, list):
            continue

        for line in hunk_lines:
            kind = getattr(line, "kind", "")
            text = str(getattr(line, "text", ""))
            if kind == "addition":
                additions.append((new_line, text))
                new_line += 1
            elif kind == "context":
                new_line += 1

    return additions


def iter_pr_added_files(pr_payload: object) -> list[tuple[str, list[tuple[int, str]]]]:
    """Extract ``(file_path, added_lines)`` across all non-binary files in ``pr_payload``."""
    files = getattr(pr_payload, "files", None)
    if not isinstance(files, list):
        return []

    extracted: list[tuple[str, list[tuple[int, str]]]] = []
    for file_obj in files:
        if bool(getattr(file_obj, "is_binary", False)):
            continue
        file_path = extract_file_path(file_obj)
        if not file_path:
            continue
        added = extract_added_lines(file_obj)
        if added:
            extracted.append((file_path, added))
    return extracted


__all__ = [
    "extract_added_lines",
    "extract_file_path",
    "iter_pr_added_files",
    "normalize_repo_rel_path",
]
