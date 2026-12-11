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


def _compile_ignore_line(raw_line: str) -> IgnorePatternRule | None:
    line = raw_line.rstrip("\r\n")
    # Strip trailing unescaped spaces while respecting `#` comments and blank lines.
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None

    negated = False
    expr = stripped
    if expr.startswith(r"\#") or expr.startswith(r"\!"):
        expr = expr[1:]
    elif expr.startswith("!"):
        negated = True
        expr = expr[1:].strip()
        if not expr:
            return None

    expr = expr.replace("\\", "/")
    anchored = expr.startswith("/")
    if anchored:
        expr = expr.lstrip("/")
    dir_only = expr.endswith("/") and not expr.endswith("/**")
    if dir_only:
        expr = expr.rstrip("/")
    norm = normalize_repository_path(expr)
    if not norm:
        return None

    has_internal_slash = "/" in norm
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

    canonical = f"!{stripped[1:].strip()}" if negated else stripped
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
