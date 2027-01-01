"""Repository scanner.

Walks a checkout root, applies ``.openrabbit/ignore.txt`` plus a small
default ignore set, classifies each file by purpose, and yields typed
:class:`FileRecord` rows. The chunker in OP-12 consumes those records and
turns them into vector-store chunks.

Classification is intentionally simple. Anything that looks like
documentation goes into the docs bucket so the architecture agent can find
it. Tests go into their own bucket so the test-coverage agent can reason
about coverage gaps without seeing production code as a test reference.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

OPENRABBIT_DIR = ".openrabbit"
LEGACY_CODEREVIEWER_DIR = ".codereviewer"
CODEREVIEWER_DIR = LEGACY_CODEREVIEWER_DIR
RULE_DIRS = frozenset({OPENRABBIT_DIR, LEGACY_CODEREVIEWER_DIR})

# Patterns that always get skipped regardless of what the user puts in their
# own ignore.txt. Keep this short and obvious. Anything controversial belongs
# in the user-editable file.
_BUILTIN_IGNORES: tuple[str, ...] = (
    ".git/**",
    ".hg/**",
    ".svn/**",
    "**/__pycache__/**",
    "**/.mypy_cache/**",
    "**/.ruff_cache/**",
    "**/.pytest_cache/**",
    "**/.tox/**",
    ".venv/**",
    "venv/**",
    "node_modules/**",
    "**/node_modules/**",
    "web/dist/**",
    "web/coverage/**",
    "extensions/*/dist/**",
    "extensions/*/dist-test/**",
    "extensions/*/coverage/**",
    "reference/**",
    ".openrabbit/state.json",
    ".openrabbit/state.json.tmp",
    ".openrabbit/github_app.json",
    ".openrabbit/github_app.json.tmp",
    ".openrabbit/*.db",
    ".openrabbit/*.db-*",
    ".openrabbit/*.sqlite",
    ".openrabbit/*.sqlite-*",
    ".openrabbit/models/**",
    "**/*.pyc",
)

# Suffix -> language name for source classification.
_LANGUAGES_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".kt": "kotlin",
}

_DOC_SUFFIXES: frozenset[str] = frozenset({".md", ".mdx", ".rst"})

_ROOT_GUIDELINE_FILES: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        "CLAUDE.md",
        "GEMINI.md",
        ".cursorrules",
        ".windsurfrules",
    }
)
_GITHUB_COPILOT_INSTRUCTIONS = Path(".github/copilot-instructions.md")
_GITHUB_INSTRUCTIONS_DIR = ".github/instructions"
_RULES_DIR = ".rules"
_GUIDELINE_SOURCE = "repository_guideline"


class FileKind(StrEnum):
    """High-level classification used by retrieval to pick the right bucket."""

    documentation = "documentation"
    source = "source"
    tests = "tests"
    rules = "rules"
    other = "other"


@dataclass(frozen=True)
class FileRecord:
    """One file the scanner is willing to hand off to the chunker."""

    path: Path
    absolute_path: Path
    kind: FileKind
    size_bytes: int
    language: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


class IgnoreMatcher:
    """Matches paths against a list of gitignore-flavored globs.

    We deliberately do not implement the full ``.gitignore`` spec. OpenRabbit
    only needs simple ``fnmatch`` globs and recursive ``**`` segments, which
    matches what the OP-2 init template ships with.
    """

    def __init__(self, patterns: list[str]) -> None:
        self._patterns = [
            p for p in (line.strip() for line in patterns) if p and not p.startswith("#")
        ]

    @classmethod
    def from_file(
        cls, path: Path, *, defaults: tuple[str, ...] = _BUILTIN_IGNORES
    ) -> IgnoreMatcher:
        loaded: list[str] = list(defaults)
        if path.is_file():
            loaded.extend(path.read_text(encoding="utf-8").splitlines())
        return cls(loaded)

    @property
    def patterns(self) -> list[str]:
        return list(self._patterns)

    def matches(self, relative_posix: str) -> bool:
        return any(_matches(relative_posix, pattern) for pattern in self._patterns)


def _matches(path: str, pattern: str) -> bool:
    """Match ``path`` against a single gitignore-flavored glob.

    ``**`` matches any number of path segments, including zero. A pattern
    without a slash matches the basename. A pattern ending with ``/`` matches
    directories only, but since :class:`RepositoryScanner` calls us with file
    paths the trailing slash is treated as a regular glob anchor.
    """
    if "/" not in pattern.strip("/"):
        return fnmatch.fnmatch(Path(path).name, pattern)
    pattern = pattern.lstrip("/")
    # fnmatch already understands ``**``-style matching when we feed it the
    # full string. Convert ``**/`` to ``*`` segments to keep behavior simple.
    if pattern.endswith("/"):
        pattern = pattern + "**"
    return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern + "/**")


@dataclass(frozen=True)
class RepositoryScanner:
    """Yields :class:`FileRecord` instances for every reviewable file in a repo."""

    include_other: bool = False
    """When False (default), files classified as ``other`` are dropped."""

    def scan(self, root: Path) -> Iterator[FileRecord]:
        root = root.resolve()
        if not root.is_dir():
            raise NotADirectoryError(root)

        matcher = IgnoreMatcher.from_file(_ignore_file(root))
        for path in sorted(root.rglob("*"), key=lambda p: p.as_posix()):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            posix = relative.as_posix()
            if matcher.matches(posix):
                continue
            kind, metadata = _classify(relative)
            if kind is FileKind.other and not self.include_other:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            yield FileRecord(
                path=relative,
                absolute_path=path,
                kind=kind,
                size_bytes=size,
                language=_LANGUAGES_BY_SUFFIX.get(relative.suffix.lower()),
                metadata=metadata,
            )


def _classify(relative: Path) -> tuple[FileKind, dict[str, str]]:
    parts = relative.parts
    suffix = relative.suffix.lower()
    guideline_metadata = _guideline_metadata(relative)
    if guideline_metadata:
        return FileKind.rules, guideline_metadata

    if parts and parts[0] in RULE_DIRS:
        return FileKind.rules, {"rule_source": "openrabbit_rules", "scope_path": "."}

    if _is_test_path(relative):
        return FileKind.tests, {}

    if suffix in _DOC_SUFFIXES:
        return FileKind.documentation, {}

    if parts and parts[0] == "docs":
        return FileKind.documentation, {}

    if suffix in _LANGUAGES_BY_SUFFIX:
        return FileKind.source, {}

    return FileKind.other, {}


def _guideline_metadata(relative: Path) -> dict[str, str]:
    posix = relative.as_posix()
    name = relative.name
    if name in _ROOT_GUIDELINE_FILES:
        return _rule_metadata(relative, scope=_parent_scope(relative))

    if relative == _GITHUB_COPILOT_INSTRUCTIONS:
        return _rule_metadata(relative, scope=".")

    if (
        posix.startswith(f"{_GITHUB_INSTRUCTIONS_DIR}/")
        and name.endswith(".instructions.md")
        and len(relative.parts) == 3
    ):
        return _rule_metadata(relative, scope=".")

    if posix.startswith(f"{_RULES_DIR}/"):
        return _rule_metadata(relative, scope=".")

    return {}


def _rule_metadata(relative: Path, *, scope: str) -> dict[str, str]:
    return {
        "rule_source": _GUIDELINE_SOURCE,
        "scope_path": scope,
        "guideline_path": relative.as_posix(),
    }


def _parent_scope(relative: Path) -> str:
    parent = relative.parent.as_posix()
    return "." if parent == "." else parent


def language_for_path(path: Path | str) -> str | None:
    """Return the OpenRabbit language name for *path* based on its suffix, if supported."""
    return _LANGUAGES_BY_SUFFIX.get(Path(path).suffix.lower())


def is_test_path(path: Path | str) -> bool:
    """Return True when *path* (repository-relative) looks like a test file."""
    return _is_test_path(Path(path))


def _is_test_path(relative: Path) -> bool:
    parts = relative.parts
    if any(part == "tests" or part == "test" for part in parts):
        return True
    name = relative.name
    if name.startswith("test_") and relative.suffix == ".py":
        return True
    if name.endswith("_test.py") or name.endswith("_test.go"):
        return True
    if name.endswith((".test.ts", ".test.tsx")):
        return True
    if name.endswith((".spec.ts", ".spec.tsx")):
        return True
    return name.endswith((".test.js", ".spec.js"))


def _ignore_file(root: Path) -> Path:
    primary = root / OPENRABBIT_DIR / "ignore.txt"
    if primary.is_file():
        return primary
    return root / LEGACY_CODEREVIEWER_DIR / "ignore.txt"
