"""Shared repository path normalization, glob matching, and payload slicing."""

from __future__ import annotations

import copy
import fnmatch
from collections.abc import Sequence
from dataclasses import dataclass, is_dataclass, replace
from typing import Any


def normalize_repository_path(value: str) -> str:
    """Return a clean POSIX repository-relative path without leading/trailing slashes."""
    return "/".join(part for part in value.replace("\\", "/").split("/") if part and part != ".")


def repository_path_parts(value: str) -> list[str]:
    """Split a repository-relative path into normalized POSIX path segments."""
    normalized = normalize_repository_path(value)
    return normalized.split("/") if normalized else []


def matches_glob_path(path: str, pattern: str) -> bool:
    """Match ``path`` against a repository glob ``pattern`` supporting ``**``."""
    stripped = pattern.strip().replace("\\", "/")
    if not stripped:
        return False
    if stripped.endswith("/") and not stripped.endswith("/**"):
        stripped = stripped.rstrip("/") + "/**"

    path_parts = repository_path_parts(path)
    pattern_parts = repository_path_parts(stripped)
    if not pattern_parts:
        return False

    stack = [(0, 0)]
    seen: set[tuple[int, int]] = set()

    while stack:
        pattern_index, path_index = stack.pop()
        state = (pattern_index, path_index)
        if state in seen:
            continue
        seen.add(state)
        if pattern_index == len(pattern_parts):
            if path_index == len(path_parts):
                return True
            continue

        part = pattern_parts[pattern_index]
        if part == "**":
            stack.append((pattern_index + 1, path_index))
            if path_index < len(path_parts):
                stack.append((pattern_index, path_index + 1))
        elif path_index < len(path_parts) and fnmatch.fnmatchcase(path_parts[path_index], part):
            stack.append((pattern_index + 1, path_index + 1))
    return False


def matches_any_glob_path(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """Return ``True`` when ``path`` matches at least one glob in ``patterns``."""
    return any(matches_glob_path(path, pattern) for pattern in patterns)


def matches_branch_pattern(branch: str, pattern: str) -> bool:
    """Match a Git branch name against an exact, case-insensitive, or glob pattern."""
    cleaned_branch = branch.strip()
    cleaned_pattern = pattern.strip()
    if not cleaned_branch or not cleaned_pattern:
        return False
    return (
        cleaned_branch.casefold() == cleaned_pattern.casefold()
        or fnmatch.fnmatchcase(cleaned_branch, cleaned_pattern)
        or matches_glob_path(cleaned_branch, cleaned_pattern)
    )


def matches_any_branch_pattern(branch: str, patterns: Sequence[str]) -> bool:
    """Return ``True`` when ``branch`` matches at least one pattern in ``patterns``."""
    return any(matches_branch_pattern(branch, pattern) for pattern in patterns)


def payload_file_path(file_: Any) -> str:
    """Extract the repository path from a ``ParsedFile`` or ``PullRequestFile``."""
    return str(getattr(file_, "path", "") or getattr(getattr(file_, "file", None), "filename", ""))


def payload_with_files(pr_payload: Any, files: list[Any]) -> Any:
    """Return a shallow copy of ``pr_payload`` with ``files`` replaced."""
    if is_dataclass(pr_payload):
        return replace(pr_payload, files=files)  # type: ignore[type-var]
    filtered = copy.copy(pr_payload)
    filtered.files = files
    return filtered


@dataclass(frozen=True)
class IgnorePatternRule:
    """One parsed rule from an ``.openrabbit/ignore`` or ``.macroscope/ignore`` file."""

    raw: str
    globs: tuple[str, ...]
    negated: bool = False


@dataclass(frozen=True)
class IgnorePatternSet:
    """Ordered gitignore-style path ignore rules supporting ``!`` negation."""

    rules: tuple[IgnorePatternRule, ...] = ()

    @property
    def raw_lines(self) -> list[str]:
        return [rule.raw for rule in self.rules]

    def is_ignored(self, path: str) -> bool:
        """Return ``True`` when ``path`` is ignored after evaluating rules in order."""
        normalized = normalize_repository_path(path)
        if not normalized:
            return False
        ignored = False
        for rule in self.rules:
            if matches_any_glob_path(normalized, rule.globs):
                ignored = not rule.negated
        return ignored


def strip_unescaped_trailing_space(value: str) -> str:
    """Strip trailing spaces and tabs from ``value`` while preserving ``\\ `` and ``\\t``."""
    end = len(value)
    while end > 0 and value[end - 1] in (" ", "\t"):
        backslashes = 0
        cursor = end - 2
        while cursor >= 0 and value[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2 == 1:
            break
        end -= 1
    return value[:end]


def has_unescaped_trailing_slash(value: str) -> bool:
    """Return ``True`` when ``value`` ends with an unescaped ``/`` (not ``/**``)."""
    if not value.endswith("/") or value.endswith("/**"):
        return False
    backslashes = 0
    cursor = len(value) - 2
    while cursor >= 0 and value[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 0


def unescape_gitignore_segments(expr: str) -> list[str] | None:
    """Split ``expr`` on unescaped ``/`` and convert ``\\`` escapes to ``fnmatch`` tokens."""
    segments: list[str] = []
    current: list[str] = []
    idx = 0
    length = len(expr)
    while idx < length:
        ch = expr[idx]
        if ch == "\\":
            if idx + 1 >= length:
                return None
            nxt = expr[idx + 1]
            idx += 2
            if nxt == "*":
                current.append("[*]")
            elif nxt == "?":
                current.append("[?]")
            elif nxt == "[":
                current.append("[[]")
            elif nxt == "]":
                current.append("[]]")
            elif nxt == " ":
                current.append("[ ]")
            elif nxt == "\t":
                current.append("[\t]")
            elif nxt in ("/", "\\"):
                # Normalized POSIX repository path segments never contain literal `/` or `\`.
                return None
            else:
                current.append(nxt)
        elif ch == "/":
            part = "".join(current)
            if part == "..":
                return None
            if part and part != ".":
                segments.append(part)
            current = []
            idx += 1
        else:
            current.append(ch)
            idx += 1

    tail = "".join(current)
    if tail == "..":
        return None
    if tail and tail != ".":
        segments.append(tail)
    return segments or None


def _compile_ignore_line(raw_line: str) -> IgnorePatternRule | None:
    line = strip_unescaped_trailing_space(raw_line.rstrip("\r\n").lstrip(" \t"))
    if not line or line.startswith("#"):
        return None

    negated = False
    expr = line
    if expr.startswith("!"):
        negated = True
        expr = strip_unescaped_trailing_space(expr[1:].lstrip(" \t"))
        if not expr:
            return None
    canonical = f"!{expr}" if negated else line

    anchored = expr.startswith("/")
    while expr.startswith("/"):
        expr = expr[1:]

    dir_only = has_unescaped_trailing_slash(expr)
    while has_unescaped_trailing_slash(expr):
        expr = expr[:-1]

    segments = unescape_gitignore_segments(expr)
    if not segments:
        return None
    norm = "/".join(segments)

    has_internal_slash = len(segments) > 1
    globs: list[str] = []
    if anchored or has_internal_slash:
        if dir_only:
            globs.append(f"{norm}/**/*")
        else:
            globs.append(norm)
            globs.append(f"{norm}/**/*")
    else:
        if dir_only:
            globs.append(f"{norm}/**/*")
            globs.append(f"**/{norm}/**/*")
        else:
            globs.append(norm)
            globs.append(f"**/{norm}")
            globs.append(f"{norm}/**/*")
            globs.append(f"**/{norm}/**/*")

    return IgnorePatternRule(
        raw=canonical,
        globs=tuple(dict.fromkeys(globs)),
        negated=negated,
    )


def parse_ignore_lines(lines: Sequence[str]) -> IgnorePatternSet:
    """Compile a sequence of ignore lines into an :class:`IgnorePatternSet`."""
    compiled: list[IgnorePatternRule] = []
    for line in lines:
        rule = _compile_ignore_line(line)
        if rule is not None:
            compiled.append(rule)
    return IgnorePatternSet(rules=tuple(compiled))


def parse_ignore_file(content: str) -> IgnorePatternSet:
    """Parse the text of an ``.openrabbit/ignore`` file into ordered rules."""
    cleaned = content.lstrip("\ufeff")
    return parse_ignore_lines(cleaned.splitlines())
