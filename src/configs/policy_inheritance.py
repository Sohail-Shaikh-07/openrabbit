"""Central Policy Repo inheritance and template variable cascade (OP-189).

Supports sharing organization-wide ``.openrabbit/`` (and ``.macroscope/``
compatible) governance files from a central GitHub repository or local policy
directory while preserving strict local repository override rules:

- Local repository files always take priority over inherited Policy Repo files.
- A local ignore file (``.openrabbit/ignore``, ``.openrabbitignore``, or
  ``.macroscope/ignore``) replaces the entire Policy Repo ignore file, even
  when the local ignore file is empty.
- ``check-run-agents/**/*.md`` and ``correctness/**/*.md`` override matching
  normalized relative subfolder paths while inheriting non-overlapping policy
  files.
- Local ``approvability.md`` overrides Policy Repo ``approvability.md``; broken
  local policy files fail closed rather than silently falling back to the
  Policy Repo copy.
- Inherited ``config.yml`` files may only populate safe ``review`` and
  ``approvability`` policy sections and never override credentials, webhooks,
  storage paths, quality commands, or MCP servers.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Protocol

import yaml
from pydantic import ValidationError

from configs.schema import (
    PathInstruction,
    parse_owner_repo,
    validate_policy_vars_map,
)
from configs.settings import (
    Settings,
    deep_merge_config,
    validate_no_inline_secrets,
)
from github_.client import GitHubAPIError, GitHubAuthError
from github_.models import Repository, RepositoryDirectoryEntry
from review_controls.glob_paths import (
    IgnorePatternRule,
    IgnorePatternSet,
    normalize_repository_path,
    parse_ignore_file,
    parse_ignore_lines,
)

if TYPE_CHECKING:
    from review_controls.approvability import ApprovabilityDiscoveryResult
    from review_controls.check_run_agents import CheckRunAgentDiscoveryResult

PolicyNamespace = Literal["openrabbit", "macroscope"]
PolicyOrigin = Literal["local", "policy"]

ALLOWED_POLICY_CONFIG_SECTIONS = frozenset({"review", "approvability"})
MAX_POLICY_FILE_BYTES = 131_072
MAX_POLICY_BUNDLE_FILES = 128
MAX_POLICY_DIRECTORY_DEPTH = 6
MAX_POLICY_DIRECTORY_LISTINGS = 64

OPENRABBIT_DIR = ".openrabbit"
MACROSCOPE_DIR = ".macroscope"
ROOT_OPENRABBIT_IGNORE = ".openrabbitignore"

_TEMPLATE_PLACEHOLDER_RE = re.compile(
    r"(?<!\$)\{\{\s*\.?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)\s*\}\}"
)
_FRONTMATTER_RE = re.compile(
    r"\A(?:\ufeff)?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.DOTALL
)
_KNOWN_CORRECTNESS_FRONTMATTER_KEYS = frozenset(
    {
        "name",
        "title",
        "enabled",
        "include",
        "paths",
        "path",
        "exclude",
    }
)


class PolicyInheritanceError(RuntimeError):
    """Raised when a configured Policy Repo cannot be loaded safely."""


class CorrectnessParseError(ValueError):
    """Raised when a ``correctness/**/*.md`` rule file has invalid frontmatter."""


class PolicyGitHubClientProtocol(Protocol):
    """Subset of :class:`github_.client.GitHubClient` used by policy inheritance."""

    async def get_repository(self, owner: str, repo: str) -> Repository: ...

    async def list_directory_contents(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
    ) -> list[RepositoryDirectoryEntry]: ...

    async def get_file_text(
        self,
        owner: str,
        repo: str,
        path: str,
        ref: str,
        *,
        max_bytes: int,
    ) -> str: ...


@dataclass(frozen=True)
class PolicyTemplateContext:
    """Repository metadata exposed to Policy Repo ``{{ .Variable }}`` placeholders."""

    owner: str
    repo_name: str
    default_branch: str = "main"
    extra_vars: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        owner, repo_name = parse_owner_repo(
            f"{self.owner.strip()}/{self.repo_name.strip()}",
            field_name="policy template repository",
        )
        default_branch = self.default_branch.strip()
        if not default_branch or any(ch in default_branch for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"Invalid policy template default_branch: {self.default_branch!r}")

        validated_extra = validate_policy_vars_map(
            dict(self.extra_vars),
            field_name="policy template extra_vars",
        )

        object.__setattr__(self, "owner", owner)
        object.__setattr__(self, "repo_name", repo_name)
        object.__setattr__(self, "default_branch", default_branch)
        object.__setattr__(self, "extra_vars", validated_extra)

    @property
    def repo_full_name(self) -> str:
        return f"{self.owner}/{self.repo_name}"

    @classmethod
    def from_repo_full_name(
        cls,
        full_name: str,
        *,
        default_branch: str = "main",
        extra_vars: Mapping[str, str] | None = None,
    ) -> PolicyTemplateContext:
        owner, repo_name = parse_owner_repo(
            full_name,
            field_name="policy template full_name",
        )
        return cls(
            owner=owner,
            repo_name=repo_name,
            default_branch=default_branch,
            extra_vars=dict(extra_vars or {}),
        )

    def as_lookup(self) -> dict[str, str]:
        lookup: dict[str, str] = {
            "RepoName": self.repo_name,
            "repo_name": self.repo_name,
            "RepoFullName": self.repo_full_name,
            "repo_full_name": self.repo_full_name,
            "Owner": self.owner,
            "owner": self.owner,
            "DefaultBranch": self.default_branch,
            "default_branch": self.default_branch,
        }
        for key, val in self.extra_vars.items():
            lookup[key] = val
            lookup[f"Vars.{key}"] = val
            lookup[f"vars.{key}"] = val
        return lookup


def interpolate_policy_template(
    text: str,
    context: PolicyTemplateContext,
) -> tuple[str, tuple[str, ...]]:
    """Interpolate ``{{ .Var }}`` placeholders against ``context`` without code execution.

    GitHub Actions expressions starting with ``${{`` are ignored, and unknown
    placeholder names are left untouched and reported as warnings.
    """
    if "{{" not in text:
        return (text, ())

    lookup = context.as_lookup()
    warnings: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in lookup:
            return lookup[key]
        warning = f"unknown_template_variable:{key}"
        if warning not in warnings:
            warnings.append(warning)
        return match.group(0)

    rendered = _TEMPLATE_PLACEHOLDER_RE.sub(_replace, text)
    return (rendered, tuple(warnings))


def interpolate_yaml_structure(
    value: Any,
    context: PolicyTemplateContext,
) -> tuple[Any, tuple[str, ...]]:
    """Interpolate template placeholders across string leaves of a parsed YAML value."""
    warnings: list[str] = []

    def _collect(items: tuple[str, ...]) -> None:
        for item in items:
            if item not in warnings:
                warnings.append(item)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            rendered, node_warnings = interpolate_policy_template(node, context)
            _collect(node_warnings)
            return rendered
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        if isinstance(node, dict):
            return {key: _walk(val) for key, val in node.items()}
        return node

    return (_walk(value), tuple(warnings))


def interpolate_markdown_with_frontmatter(
    content: str,
    context: PolicyTemplateContext,
) -> tuple[str, tuple[str, ...]]:
    """Interpolate YAML frontmatter string leaves and Markdown body safely.

    Parsing YAML frontmatter before interpolating string leaves prevents template
    values containing colons, quotes, or brackets from altering YAML structure.
    """
    if "{{" not in content:
        return (content, ())

    stripped_start = content.lstrip("\ufeff")
    if stripped_start.startswith("---"):
        match = _FRONTMATTER_RE.match(content)
        if match is not None:
            raw_yaml, body = match.group(1), match.group(2)
            try:
                loaded = yaml.safe_load(raw_yaml) if raw_yaml.strip() else {}
            except yaml.YAMLError:
                # Preserve malformed YAML so downstream parsers fail closed cleanly.
                return (content, ())
            if isinstance(loaded, dict):
                interpolated_fm, fm_warnings = interpolate_yaml_structure(loaded, context)
                rendered_body, body_warnings = interpolate_policy_template(body, context)
                merged_warnings = tuple(dict.fromkeys((*fm_warnings, *body_warnings)))
                if interpolated_fm:
                    dumped = yaml.safe_dump(
                        interpolated_fm,
                        sort_keys=False,
                        allow_unicode=True,
                    ).rstrip("\r\n")
                    return (f"---\n{dumped}\n---\n{rendered_body}", merged_warnings)
                return (f"---\n\n---\n{rendered_body}", merged_warnings)

    return interpolate_policy_template(content, context)


@dataclass(frozen=True)
class PolicyFileEntry:
    """One raw governance file loaded from a local workspace or central Policy Repo."""

    relative_id: str
    source_path: str
    namespace: PolicyNamespace
    origin: PolicyOrigin
    content: str


@dataclass(frozen=True)
class CorrectnessMarkdownRule:
    """Parsed natural-language correctness guidance from ``correctness/**/*.md``."""

    relative_id: str
    source_path: str
    source_namespace: PolicyNamespace
    origin: PolicyOrigin
    title: str
    enabled: bool = True
    include: tuple[str, ...] = ("**",)
    exclude: tuple[str, ...] = ()
    instructions: str = ""
    warnings: tuple[str, ...] = ()

    def to_path_instructions(self) -> list[PathInstruction]:
        """Convert an enabled correctness rule into :class:`PathInstruction` entries."""
        if not self.enabled or not self.instructions.strip():
            return []
        header = f"[{self.title}] {self.instructions.strip()}"
        patterns = self.include or ("**",)
        exclude_list = list(self.exclude)
        return [
            PathInstruction(
                path=pattern,
                exclude=exclude_list,
                instructions=header,
            )
            for pattern in patterns
        ]


def _humanize_stem(relative_id: str) -> str:
    stem = PurePosixPath(relative_id).stem
    words = [part for part in re.split(r"[-_\s]+", stem) if part]
    return " ".join(word.capitalize() for word in words) if words else "Correctness Rule"


def _coerce_rule_strings(raw: Any, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (cleaned,) if cleaned else ()
    if isinstance(raw, list | tuple):
        items: list[str] = []
        for entry in raw:
            if not isinstance(entry, str):
                raise CorrectnessParseError(
                    f"Frontmatter field '{field_name}' must contain only strings."
                )
            stripped = entry.strip()
            if stripped:
                items.append(stripped)
        return tuple(dict.fromkeys(items))
    raise CorrectnessParseError(
        f"Frontmatter field '{field_name}' must be a string or list of strings."
    )


def parse_correctness_markdown(
    content: str,
    *,
    relative_id: str,
    source_path: str,
    source_namespace: PolicyNamespace = "openrabbit",
    origin: PolicyOrigin = "local",
) -> CorrectnessMarkdownRule:
    """Parse one ``.openrabbit/correctness/**/*.md`` or ``.macroscope/correctness/**/*.md`` file."""
    if len(content.encode("utf-8")) > MAX_POLICY_FILE_BYTES:
        raise CorrectnessParseError(
            f"Correctness rule '{relative_id}' exceeds {MAX_POLICY_FILE_BYTES} bytes."
        )
    norm_rel = normalize_repository_path(relative_id)
    if not norm_rel or ".." in norm_rel.split("/"):
        raise CorrectnessParseError(f"Invalid correctness rule relative path: {relative_id!r}")

    frontmatter: dict[str, Any] = {}
    body = content
    stripped_start = content.lstrip("\ufeff")
    if stripped_start.startswith("---"):
        match = _FRONTMATTER_RE.match(content)
        if match is None:
            raise CorrectnessParseError(
                f"Unclosed or malformed YAML frontmatter in '{source_path}'."
            )
        raw_yaml, body = match.group(1), match.group(2)
        try:
            loaded = yaml.safe_load(raw_yaml) if raw_yaml.strip() else {}
        except yaml.YAMLError as exc:
            raise CorrectnessParseError(
                f"Invalid YAML frontmatter in '{source_path}': {exc}"
            ) from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise CorrectnessParseError(f"YAML frontmatter in '{source_path}' must be a mapping.")
        frontmatter = {str(k): v for k, v in loaded.items()}

    raw_enabled = frontmatter.get("enabled")
    if raw_enabled is None:
        enabled = True
    elif isinstance(raw_enabled, bool):
        enabled = raw_enabled
    else:
        raise CorrectnessParseError("Frontmatter field 'enabled' must be a boolean.")

    instructions = body.strip()
    if enabled and not instructions:
        raise CorrectnessParseError(
            f"Correctness rule '{source_path}' has no Markdown instructions."
        )

    if "name" in frontmatter and "title" in frontmatter:
        raise CorrectnessParseError("Specify either 'name' or 'title' in frontmatter, not both.")
    raw_title = frontmatter.get("name", frontmatter.get("title"))
    if raw_title is None:
        title = _humanize_stem(norm_rel)
    elif isinstance(raw_title, str) and raw_title.strip():
        title = raw_title.strip()
    else:
        raise CorrectnessParseError("Frontmatter 'name'/'title' must be a non-empty string.")

    include_keys = [key for key in ("include", "paths", "path") if key in frontmatter]
    if len(include_keys) > 1:
        joined = ", ".join(f"'{k}'" for k in include_keys)
        raise CorrectnessParseError(f"Specify only one of {joined} in frontmatter.")
    raw_include = frontmatter.get(include_keys[0]) if include_keys else None
    include = _coerce_rule_strings(
        raw_include, field_name=include_keys[0] if include_keys else "include"
    )
    if not include:
        include = ("**",)

    exclude = _coerce_rule_strings(frontmatter.get("exclude"), field_name="exclude")
    warnings = tuple(
        f"unknown_frontmatter_key:{key}"
        for key in sorted(set(frontmatter) - _KNOWN_CORRECTNESS_FRONTMATTER_KEYS)
    )

    return CorrectnessMarkdownRule(
        relative_id=norm_rel,
        source_path=source_path,
        source_namespace=source_namespace,
        origin=origin,
        title=title,
        enabled=enabled,
        include=include,
        exclude=exclude,
        instructions=instructions,
        warnings=warnings,
    )


@dataclass(frozen=True)
class PolicyBundle:
    """Raw policy files discovered in either a local workspace or a Policy Repo."""

    source_label: str
    origin: PolicyOrigin
    config_file: PolicyFileEntry | None = None
    config_error: tuple[str, str] | None = None
    ignore_file: PolicyFileEntry | None = None
    ignore_error: tuple[str, str] | None = None
    approvability_file: PolicyFileEntry | None = None
    approvability_error: tuple[str, str] | None = None
    check_run_agents: Mapping[str, PolicyFileEntry] = field(default_factory=dict)
    check_run_agent_errors: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    correctness_files: Mapping[str, PolicyFileEntry] = field(default_factory=dict)
    correctness_errors: Mapping[str, tuple[str, str]] = field(default_factory=dict)


def _format_source_path(source_label: str, origin: PolicyOrigin, rel_path: str) -> str:
    if origin == "local":
        return rel_path
    return f"{source_label}:{rel_path}"


def _read_bounded_local_file(
    candidate: Path,
    *,
    resolved_root: Path,
    rel_label: str,
) -> tuple[str | None, tuple[str, str] | None]:
    if not candidate.exists() and not candidate.is_symlink():
        return (None, None)
    if not candidate.is_file():
        return (None, (rel_label, "not_a_regular_file"))
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        return (None, (rel_label, f"io_error:{type(exc).__name__}"))
    if not resolved.is_relative_to(resolved_root):
        return (None, (rel_label, "symlink_outside_workspace"))
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return (None, (rel_label, f"io_error:{type(exc).__name__}"))
    if size > MAX_POLICY_FILE_BYTES:
        return (None, (rel_label, "exceeds_max_bytes"))
    try:
        return (resolved.read_text(encoding="utf-8"), None)
    except UnicodeDecodeError as exc:
        return (None, (rel_label, f"invalid_utf8:{exc}"))
    except OSError as exc:
        return (None, (rel_label, f"io_error:{type(exc).__name__}"))


def _scan_local_markdown_tree(
    resolved_root: Path,
    *,
    subfolder: str,
    source_label: str,
    origin: PolicyOrigin,
    include_macroscope_compat: bool,
    remaining_budget: list[int],
) -> tuple[dict[str, PolicyFileEntry], dict[str, tuple[str, str]]]:
    entries: dict[str, PolicyFileEntry] = {}
    errors: dict[str, tuple[str, str]] = {}
    claimed: set[str] = set()

    roots: list[tuple[PolicyNamespace, Path, str]] = [
        ("openrabbit", resolved_root / OPENRABBIT_DIR / subfolder, f"{OPENRABBIT_DIR}/{subfolder}"),
    ]
    if include_macroscope_compat:
        roots.append(
            (
                "macroscope",
                resolved_root / MACROSCOPE_DIR / subfolder,
                f"{MACROSCOPE_DIR}/{subfolder}",
            )
        )

    for namespace, directory, prefix in roots:
        if not directory.exists() and not directory.is_symlink():
            continue
        source_prefix = _format_source_path(source_label, origin, prefix)
        if not directory.is_dir():
            errors.setdefault(prefix, (source_prefix, "not_a_directory"))
            continue
        resolved_dir = directory.resolve()
        if not resolved_dir.is_relative_to(resolved_root):
            errors.setdefault(prefix, (source_prefix, "directory_resolves_outside_workspace"))
            continue

        md_files = sorted(directory.rglob("*.md"), key=lambda item: item.as_posix().lower())
        for md_file in md_files:
            rel_posix = md_file.relative_to(directory).as_posix()
            norm_rel = normalize_repository_path(rel_posix)
            if not norm_rel or ".." in norm_rel.split("/"):
                continue
            if len(norm_rel.split("/")) > MAX_POLICY_DIRECTORY_DEPTH:
                source_rel = _format_source_path(source_label, origin, f"{prefix}/{norm_rel}")
                claimed.add(norm_rel)
                errors[norm_rel] = (source_rel, "exceeds_max_directory_depth")
                continue
            if norm_rel in claimed:
                continue
            claimed.add(norm_rel)

            source_rel = _format_source_path(source_label, origin, f"{prefix}/{norm_rel}")
            if remaining_budget[0] <= 0:
                errors[norm_rel] = (source_rel, "max_policy_bundle_files_reached")
                continue

            content, err = _read_bounded_local_file(
                md_file,
                resolved_root=resolved_root,
                rel_label=source_rel,
            )
            if err is not None:
                errors[norm_rel] = err
                continue
            if content is None:
                continue
            remaining_budget[0] -= 1
            entries[norm_rel] = PolicyFileEntry(
                relative_id=norm_rel,
                source_path=source_rel,
                namespace=namespace,
                origin=origin,
                content=content,
            )

    return (entries, errors)


def load_local_policy_bundle(
    workspace_root: Path,
    *,
    origin: PolicyOrigin = "local",
    source_label: str | None = None,
    include_macroscope_compat: bool = True,
) -> PolicyBundle:
    """Load ``.openrabbit/`` and ``.macroscope/`` governance files from a local directory."""
    if not workspace_root.exists() or not workspace_root.is_dir():
        if origin == "policy":
            raise PolicyInheritanceError(
                f"Configured policy_path does not exist or is not a directory: {workspace_root}"
            )
        return PolicyBundle(source_label=source_label or "local", origin=origin)

    resolved_root = workspace_root.resolve()
    label = source_label or ("local" if origin == "local" else resolved_root.as_posix())
    budget = [MAX_POLICY_BUNDLE_FILES]

    # 1. config.yml (only inherited from `.openrabbit/config.yml` on policy repos)
    config_entry: PolicyFileEntry | None = None
    config_error: tuple[str, str] | None = None
    config_rel = f"{OPENRABBIT_DIR}/config.yml"
    config_source = _format_source_path(label, origin, config_rel)
    config_text, config_err = _read_bounded_local_file(
        resolved_root / OPENRABBIT_DIR / "config.yml",
        resolved_root=resolved_root,
        rel_label=config_source,
    )
    if config_err is not None:
        config_error = config_err
    elif config_text is not None:
        budget[0] -= 1
        config_entry = PolicyFileEntry(
            relative_id="config.yml",
            source_path=config_source,
            namespace="openrabbit",
            origin=origin,
            content=config_text,
        )

    # 2. ignore file (`.openrabbit/ignore` -> `.openrabbitignore` -> `.macroscope/ignore`)
    ignore_entry: PolicyFileEntry | None = None
    ignore_error: tuple[str, str] | None = None
    ignore_candidates: list[tuple[PolicyNamespace, Path, str]] = [
        ("openrabbit", resolved_root / OPENRABBIT_DIR / "ignore", f"{OPENRABBIT_DIR}/ignore"),
        ("openrabbit", resolved_root / ROOT_OPENRABBIT_IGNORE, ROOT_OPENRABBIT_IGNORE),
    ]
    if include_macroscope_compat:
        ignore_candidates.append(
            ("macroscope", resolved_root / MACROSCOPE_DIR / "ignore", f"{MACROSCOPE_DIR}/ignore")
        )
    for namespace, candidate, rel_path in ignore_candidates:
        source_path = _format_source_path(label, origin, rel_path)
        text, err = _read_bounded_local_file(
            candidate,
            resolved_root=resolved_root,
            rel_label=source_path,
        )
        if err is not None:
            ignore_error = err
            break
        if text is not None:
            budget[0] -= 1
            ignore_entry = PolicyFileEntry(
                relative_id="ignore",
                source_path=source_path,
                namespace=namespace,
                origin=origin,
                content=text,
            )
            break

    # 3. approvability.md
    approvability_entry: PolicyFileEntry | None = None
    approvability_error: tuple[str, str] | None = None
    approvability_candidates: list[tuple[PolicyNamespace, Path, str]] = [
        (
            "openrabbit",
            resolved_root / OPENRABBIT_DIR / "approvability.md",
            f"{OPENRABBIT_DIR}/approvability.md",
        ),
    ]
    if include_macroscope_compat:
        approvability_candidates.append(
            (
                "macroscope",
                resolved_root / MACROSCOPE_DIR / "approvability.md",
                f"{MACROSCOPE_DIR}/approvability.md",
            )
        )
    for namespace, candidate, rel_path in approvability_candidates:
        source_path = _format_source_path(label, origin, rel_path)
        text, err = _read_bounded_local_file(
            candidate,
            resolved_root=resolved_root,
            rel_label=source_path,
        )
        if err is not None:
            approvability_error = err
            break
        if text is not None:
            budget[0] -= 1
            approvability_entry = PolicyFileEntry(
                relative_id="approvability.md",
                source_path=source_path,
                namespace=namespace,
                origin=origin,
                content=text,
            )
            break

    # 4. check-run-agents/**/*.md and correctness/**/*.md
    cra_files, cra_errors = _scan_local_markdown_tree(
        resolved_root,
        subfolder="check-run-agents",
        source_label=label,
        origin=origin,
        include_macroscope_compat=include_macroscope_compat,
        remaining_budget=budget,
    )
    corr_files, corr_errors = _scan_local_markdown_tree(
        resolved_root,
        subfolder="correctness",
        source_label=label,
        origin=origin,
        include_macroscope_compat=include_macroscope_compat,
        remaining_budget=budget,
    )

    return PolicyBundle(
        source_label=label,
        origin=origin,
        config_file=config_entry,
        config_error=config_error,
        ignore_file=ignore_entry,
        ignore_error=ignore_error,
        approvability_file=approvability_entry,
        approvability_error=approvability_error,
        check_run_agents=cra_files,
        check_run_agent_errors=cra_errors,
        correctness_files=corr_files,
        correctness_errors=corr_errors,
    )


async def _fetch_remote_policy_file(
    client: PolicyGitHubClientProtocol,
    *,
    owner: str,
    repo: str,
    entry: RepositoryDirectoryEntry,
    ref: str,
    source_label: str,
) -> tuple[str | None, tuple[str, str] | None]:
    source_path = f"{source_label}:{entry.path}"
    if entry.type != "file":
        return (None, (source_path, f"unsupported_git_entry_type:{entry.type}"))
    if entry.size > MAX_POLICY_FILE_BYTES:
        return (None, (source_path, "exceeds_max_bytes"))
    try:
        text = await client.get_file_text(
            owner,
            repo,
            entry.path,
            ref,
            max_bytes=MAX_POLICY_FILE_BYTES,
        )
    except (GitHubAPIError, GitHubAuthError) as exc:
        return (None, (source_path, f"github_error:{exc}"))
    return (text, None)


async def _walk_remote_markdown_tree(
    client: PolicyGitHubClientProtocol,
    *,
    owner: str,
    repo: str,
    ref: str,
    source_label: str,
    roots: list[tuple[PolicyNamespace, str]],
    remaining_budget: list[int],
) -> tuple[dict[str, PolicyFileEntry], dict[str, tuple[str, str]]]:
    files: dict[str, PolicyFileEntry] = {}
    errors: dict[str, tuple[str, str]] = {}
    claimed: set[str] = set()

    for namespace, base_dir in roots:
        queue: list[tuple[str, int]] = [(base_dir, 1)]
        discovered: list[tuple[str, RepositoryDirectoryEntry]] = []
        listings_used = 0

        while queue:
            current_dir, depth = queue.pop(0)
            if listings_used >= MAX_POLICY_DIRECTORY_LISTINGS:
                rel_dir = (
                    normalize_repository_path(current_dir[len(base_dir) :].lstrip("/")) or base_dir
                )
                if rel_dir not in claimed:
                    claimed.add(rel_dir)
                    errors[rel_dir] = (
                        f"{source_label}:{current_dir}",
                        "max_policy_directory_listings_reached",
                    )
                break
            listings_used += 1
            try:
                dir_entries = await client.list_directory_contents(
                    owner,
                    repo,
                    current_dir,
                    ref=ref,
                )
            except GitHubAPIError as exc:
                if exc.status_code == 404 and current_dir == base_dir:
                    break
                raise PolicyInheritanceError(
                    f"Failed listing '{current_dir}' in Policy Repo '{source_label}': {exc}"
                ) from exc
            except GitHubAuthError as exc:
                raise PolicyInheritanceError(
                    f"Authentication failed reading Policy Repo '{source_label}': {exc}"
                ) from exc

            for item in sorted(dir_entries, key=lambda e: e.path.lower()):
                rel_from_base = normalize_repository_path(item.path[len(base_dir) :].lstrip("/"))
                if not rel_from_base or ".." in rel_from_base.split("/"):
                    continue
                if item.type == "dir":
                    if depth >= MAX_POLICY_DIRECTORY_DEPTH:
                        if rel_from_base not in claimed:
                            claimed.add(rel_from_base)
                            errors[rel_from_base] = (
                                f"{source_label}:{item.path}",
                                "exceeds_max_directory_depth",
                            )
                        continue
                    queue.append((item.path, depth + 1))
                elif item.type != "file":
                    if rel_from_base not in claimed:
                        claimed.add(rel_from_base)
                        errors[rel_from_base] = (
                            f"{source_label}:{item.path}",
                            f"unsupported_git_entry_type:{item.type}",
                        )
                elif item.name.lower().endswith(".md"):
                    discovered.append((rel_from_base, item))

        for norm_rel, item in sorted(discovered, key=lambda pair: pair[0].lower()):
            if norm_rel in claimed:
                continue
            claimed.add(norm_rel)
            source_path = f"{source_label}:{item.path}"
            if remaining_budget[0] <= 0:
                errors[norm_rel] = (source_path, "max_policy_bundle_files_reached")
                continue
            text, err = await _fetch_remote_policy_file(
                client,
                owner=owner,
                repo=repo,
                entry=item,
                ref=ref,
                source_label=source_label,
            )
            if err is not None:
                errors[norm_rel] = err
                continue
            if text is None:
                continue
            remaining_budget[0] -= 1
            files[norm_rel] = PolicyFileEntry(
                relative_id=norm_rel,
                source_path=source_path,
                namespace=namespace,
                origin="policy",
                content=text,
            )

    return (files, errors)


async def load_github_policy_bundle(
    client: PolicyGitHubClientProtocol,
    policy_repo: str,
    *,
    ref: str | None = None,
    include_macroscope_compat: bool = True,
) -> PolicyBundle:
    """Load ``.openrabbit/`` and ``.macroscope/`` files from a remote GitHub Policy Repo."""
    try:
        owner, repo = parse_owner_repo(policy_repo, field_name="policy_repo")
    except ValueError as exc:
        raise PolicyInheritanceError(str(exc)) from exc

    effective_ref = ref.strip() if ref and ref.strip() else ""
    try:
        if not effective_ref:
            repo_meta = await client.get_repository(owner, repo)
            effective_ref = repo_meta.default_branch
        root_entries = await client.list_directory_contents(owner, repo, "", ref=effective_ref)
    except (GitHubAPIError, GitHubAuthError) as exc:
        raise PolicyInheritanceError(
            f"Unable to load Policy Repo '{owner}/{repo}' (ref={effective_ref or 'default'}): {exc}"
        ) from exc

    source_label = f"{owner}/{repo}@{effective_ref}"
    budget = [MAX_POLICY_BUNDLE_FILES]
    root_by_name = {entry.name: entry for entry in root_entries}

    openrabbit_entries: dict[str, RepositoryDirectoryEntry] = {}
    if OPENRABBIT_DIR in root_by_name:
        or_root = root_by_name[OPENRABBIT_DIR]
        if or_root.type != "dir":
            raise PolicyInheritanceError(
                f"'{OPENRABBIT_DIR}' in Policy Repo '{source_label}' is not a directory"
            )
        try:
            listed_or = await client.list_directory_contents(
                owner,
                repo,
                OPENRABBIT_DIR,
                ref=effective_ref,
            )
        except (GitHubAPIError, GitHubAuthError) as exc:
            raise PolicyInheritanceError(
                f"Failed reading '{OPENRABBIT_DIR}' in Policy Repo '{source_label}': {exc}"
            ) from exc
        openrabbit_entries = {entry.name: entry for entry in listed_or}

    macroscope_entries: dict[str, RepositoryDirectoryEntry] = {}
    if include_macroscope_compat and MACROSCOPE_DIR in root_by_name:
        ms_root = root_by_name[MACROSCOPE_DIR]
        if ms_root.type != "dir":
            raise PolicyInheritanceError(
                f"'{MACROSCOPE_DIR}' in Policy Repo '{source_label}' is not a directory"
            )
        try:
            listed_ms = await client.list_directory_contents(
                owner,
                repo,
                MACROSCOPE_DIR,
                ref=effective_ref,
            )
        except (GitHubAPIError, GitHubAuthError) as exc:
            raise PolicyInheritanceError(
                f"Failed reading '{MACROSCOPE_DIR}' in Policy Repo '{source_label}': {exc}"
            ) from exc
        macroscope_entries = {entry.name: entry for entry in listed_ms}

    # 1. config.yml
    config_entry: PolicyFileEntry | None = None
    config_error: tuple[str, str] | None = None
    if "config.yml" in openrabbit_entries:
        text, err = await _fetch_remote_policy_file(
            client,
            owner=owner,
            repo=repo,
            entry=openrabbit_entries["config.yml"],
            ref=effective_ref,
            source_label=source_label,
        )
        if err is not None:
            config_error = err
        elif text is not None:
            budget[0] -= 1
            config_entry = PolicyFileEntry(
                relative_id="config.yml",
                source_path=f"{source_label}:{OPENRABBIT_DIR}/config.yml",
                namespace="openrabbit",
                origin="policy",
                content=text,
            )

    # 2. ignore file
    ignore_entry: PolicyFileEntry | None = None
    ignore_error: tuple[str, str] | None = None
    remote_ignore_candidates: list[tuple[PolicyNamespace, RepositoryDirectoryEntry]] = []
    if "ignore" in openrabbit_entries:
        remote_ignore_candidates.append(("openrabbit", openrabbit_entries["ignore"]))
    if ROOT_OPENRABBIT_IGNORE in root_by_name:
        remote_ignore_candidates.append(("openrabbit", root_by_name[ROOT_OPENRABBIT_IGNORE]))
    if include_macroscope_compat and "ignore" in macroscope_entries:
        remote_ignore_candidates.append(("macroscope", macroscope_entries["ignore"]))

    if remote_ignore_candidates:
        ns, chosen = remote_ignore_candidates[0]
        text, err = await _fetch_remote_policy_file(
            client,
            owner=owner,
            repo=repo,
            entry=chosen,
            ref=effective_ref,
            source_label=source_label,
        )
        if err is not None:
            ignore_error = err
        elif text is not None:
            budget[0] -= 1
            ignore_entry = PolicyFileEntry(
                relative_id="ignore",
                source_path=f"{source_label}:{chosen.path}",
                namespace=ns,
                origin="policy",
                content=text,
            )

    # 3. approvability.md
    approvability_entry: PolicyFileEntry | None = None
    approvability_error: tuple[str, str] | None = None
    remote_approvability_candidates: list[tuple[PolicyNamespace, RepositoryDirectoryEntry]] = []
    if "approvability.md" in openrabbit_entries:
        remote_approvability_candidates.append(
            ("openrabbit", openrabbit_entries["approvability.md"])
        )
    if include_macroscope_compat and "approvability.md" in macroscope_entries:
        remote_approvability_candidates.append(
            ("macroscope", macroscope_entries["approvability.md"])
        )

    if remote_approvability_candidates:
        ns, chosen = remote_approvability_candidates[0]
        text, err = await _fetch_remote_policy_file(
            client,
            owner=owner,
            repo=repo,
            entry=chosen,
            ref=effective_ref,
            source_label=source_label,
        )
        if err is not None:
            approvability_error = err
        elif text is not None:
            budget[0] -= 1
            approvability_entry = PolicyFileEntry(
                relative_id="approvability.md",
                source_path=f"{source_label}:{chosen.path}",
                namespace=ns,
                origin="policy",
                content=text,
            )

    # 4. check-run-agents/**/*.md and correctness/**/*.md
    cra_roots: list[tuple[PolicyNamespace, str]] = []
    pre_cra_errors: dict[str, tuple[str, str]] = {}
    if "check-run-agents" in openrabbit_entries:
        entry = openrabbit_entries["check-run-agents"]
        if entry.type == "dir":
            cra_roots.append(("openrabbit", entry.path))
        else:
            pre_cra_errors[f"{OPENRABBIT_DIR}/check-run-agents"] = (
                f"{source_label}:{entry.path}",
                f"not_a_directory:{entry.type}",
            )
    if include_macroscope_compat and "check-run-agents" in macroscope_entries:
        entry = macroscope_entries["check-run-agents"]
        if entry.type == "dir":
            cra_roots.append(("macroscope", entry.path))
        else:
            pre_cra_errors.setdefault(
                f"{MACROSCOPE_DIR}/check-run-agents",
                (f"{source_label}:{entry.path}", f"not_a_directory:{entry.type}"),
            )

    cra_files, cra_errors = await _walk_remote_markdown_tree(
        client,
        owner=owner,
        repo=repo,
        ref=effective_ref,
        source_label=source_label,
        roots=cra_roots,
        remaining_budget=budget,
    )
    cra_errors = {**pre_cra_errors, **cra_errors}

    corr_roots: list[tuple[PolicyNamespace, str]] = []
    pre_corr_errors: dict[str, tuple[str, str]] = {}
    if "correctness" in openrabbit_entries:
        entry = openrabbit_entries["correctness"]
        if entry.type == "dir":
            corr_roots.append(("openrabbit", entry.path))
        else:
            pre_corr_errors[f"{OPENRABBIT_DIR}/correctness"] = (
                f"{source_label}:{entry.path}",
                f"not_a_directory:{entry.type}",
            )
    if include_macroscope_compat and "correctness" in macroscope_entries:
        entry = macroscope_entries["correctness"]
        if entry.type == "dir":
            corr_roots.append(("macroscope", entry.path))
        else:
            pre_corr_errors.setdefault(
                f"{MACROSCOPE_DIR}/correctness",
                (f"{source_label}:{entry.path}", f"not_a_directory:{entry.type}"),
            )

    corr_files, corr_errors = await _walk_remote_markdown_tree(
        client,
        owner=owner,
        repo=repo,
        ref=effective_ref,
        source_label=source_label,
        roots=corr_roots,
        remaining_budget=budget,
    )
    corr_errors = {**pre_corr_errors, **corr_errors}

    return PolicyBundle(
        source_label=source_label,
        origin="policy",
        config_file=config_entry,
        config_error=config_error,
        ignore_file=ignore_entry,
        ignore_error=ignore_error,
        approvability_file=approvability_entry,
        approvability_error=approvability_error,
        check_run_agents=cra_files,
        check_run_agent_errors=cra_errors,
        correctness_files=corr_files,
        correctness_errors=corr_errors,
    )


@dataclass
class _CachedPolicyEntry:
    bundle: PolicyBundle
    expires_at: float


@dataclass
class _InflightPolicyLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiters: int = 0


class AsyncPolicyBundleCache:
    """Bounded LRU + TTL cache with stampede protection for remote Policy Repos."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        max_entries: int = 32,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must be non-negative")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[tuple[str, str, bool], _CachedPolicyEntry] = OrderedDict()
        self._inflight_locks: dict[tuple[str, str, bool], _InflightPolicyLock] = {}

    async def get_or_load(
        self,
        client: PolicyGitHubClientProtocol,
        policy_repo: str,
        *,
        ref: str | None = None,
        include_macroscope_compat: bool = True,
    ) -> PolicyBundle:
        key = (
            policy_repo.strip().lower(),
            (ref or "").strip(),
            include_macroscope_compat,
        )
        now = self._clock()
        cached = self._entries.get(key)
        if cached is not None and cached.expires_at > now:
            self._entries.move_to_end(key)
            return cached.bundle

        entry_lock = self._inflight_locks.get(key)
        if entry_lock is None:
            entry_lock = _InflightPolicyLock()
            self._inflight_locks[key] = entry_lock
        entry_lock.waiters += 1

        try:
            async with entry_lock.lock:
                now = self._clock()
                cached = self._entries.get(key)
                if cached is not None and cached.expires_at > now:
                    self._entries.move_to_end(key)
                    return cached.bundle

                bundle = await load_github_policy_bundle(
                    client,
                    policy_repo,
                    ref=ref,
                    include_macroscope_compat=include_macroscope_compat,
                )
                if self._ttl_seconds > 0:
                    self._entries[key] = _CachedPolicyEntry(
                        bundle=bundle,
                        expires_at=self._clock() + self._ttl_seconds,
                    )
                    self._entries.move_to_end(key)
                    while len(self._entries) > self._max_entries:
                        self._entries.popitem(last=False)
                return bundle
        finally:
            entry_lock.waiters -= 1
            if entry_lock.waiters == 0 and self._inflight_locks.get(key) is entry_lock:
                self._inflight_locks.pop(key, None)

    def invalidate(self, policy_repo: str | None = None) -> None:
        """Clear all cached Policy Repo bundles, or only entries matching ``policy_repo``."""
        if policy_repo is None:
            self._entries.clear()
            return
        target = policy_repo.strip().lower()
        keys = [key for key in self._entries if key[0] == target]
        for key in keys:
            self._entries.pop(key, None)


def _extract_safe_policy_config(
    config_file: PolicyFileEntry,
    *,
    template_context: PolicyTemplateContext,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        loaded = yaml.safe_load(config_file.content) or {}
    except yaml.YAMLError as exc:
        raise PolicyInheritanceError(
            f"Invalid YAML in inherited policy config '{config_file.source_path}': {exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise PolicyInheritanceError(
            f"Inherited policy config '{config_file.source_path}' must be a YAML mapping."
        )

    interpolated, template_warnings = interpolate_yaml_structure(loaded, template_context)
    if not isinstance(interpolated, dict):
        raise PolicyInheritanceError(
            f"Inherited policy config '{config_file.source_path}' must remain a YAML mapping."
        )

    try:
        validate_no_inline_secrets(interpolated)
    except ValueError as exc:
        raise PolicyInheritanceError(
            f"Disallowed inline secret in '{config_file.source_path}': {exc}"
        ) from exc

    warnings = list(template_warnings)
    safe_sections: dict[str, Any] = {}
    for raw_key, value in interpolated.items():
        section = str(raw_key).strip()
        if section not in ALLOWED_POLICY_CONFIG_SECTIONS:
            warnings.append(f"ignored_disallowed_policy_config_section:{section}")
            continue
        if value is None:
            safe_sections[section] = {}
        elif isinstance(value, dict):
            safe_sections[section] = value
        else:
            raise PolicyInheritanceError(
                f"Section '{section}' in '{config_file.source_path}' must be a mapping."
            )

    # Validate that the inherited sections conform to Settings schema on their own.
    try:
        Settings.model_validate(safe_sections)
    except (ValidationError, ValueError) as exc:
        raise PolicyInheritanceError(
            f"Invalid inherited policy config '{config_file.source_path}': {exc}"
        ) from exc
    return (safe_sections, tuple(dict.fromkeys(warnings)))


@dataclass(frozen=True)
class ResolvedPolicyCascade:
    """Effective policy bundle produced by cascading local overrides over a Policy Repo."""

    policy_applied: bool
    policy_source: str | None
    inherited_config_overrides: Mapping[str, Any] = field(default_factory=dict)
    config_error: tuple[str, str] | None = None
    ignore_source: Literal["local", "policy", "none"] = "none"
    effective_ignore_text: str = ""
    ignore_set: IgnorePatternSet = field(default_factory=IgnorePatternSet)
    ignore_error: tuple[str, str] | None = None
    approvability_source: Literal["local", "policy", "none"] = "none"
    approvability_file: PolicyFileEntry | None = None
    approvability_error: tuple[str, str] | None = None
    check_run_agent_files: tuple[PolicyFileEntry, ...] = ()
    check_run_agent_errors: tuple[tuple[str, str], ...] = ()
    correctness_rules: tuple[CorrectnessMarkdownRule, ...] = ()
    correctness_errors: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def has_errors(self) -> bool:
        return bool(
            self.config_error
            or self.ignore_error
            or self.approvability_error
            or self.check_run_agent_errors
            or self.correctness_errors
        )

    def apply_to_settings(
        self,
        local_settings: Settings,
        *,
        local_config_raw: Mapping[str, Any] | None = None,
    ) -> Settings:
        """Return a new :class:`Settings` with inherited policy config, ignore, and correctness rules."""
        validate_policy_cascade_for_settings(self)
        explicit_local = (
            dict(local_config_raw)
            if local_config_raw is not None
            else local_settings.model_dump(exclude_unset=True)
        )
        merged = deep_merge_config(dict(self.inherited_config_overrides), explicit_local)

        review_dict = dict(merged.get("review") or {})
        local_review = explicit_local.get("review")
        local_set_ignore = isinstance(local_review, dict) and "ignore_patterns" in local_review
        if not local_set_ignore:
            if self.ignore_source == "local":
                review_dict["ignore_patterns"] = self.ignore_set.raw_lines
            elif self.ignore_source == "policy":
                inherited_patterns = list(review_dict.get("ignore_patterns") or [])
                review_dict["ignore_patterns"] = [*inherited_patterns, *self.ignore_set.raw_lines]

        existing_instructions, _, _ = merge_correctness_path_instructions(
            list(review_dict.get("path_instructions") or []),
            self.correctness_rules,
        )
        if existing_instructions:
            review_dict["path_instructions"] = existing_instructions
        if review_dict or "review" in merged:
            merged["review"] = review_dict

        resolved = Settings.model_validate(merged)
        resolved._config_dir = local_settings._config_dir
        resolved._workspace_root = local_settings._workspace_root
        return resolved

    def discover_approvability(self) -> ApprovabilityDiscoveryResult:
        """Parse the cascaded ``approvability.md`` file into an :class:`ApprovabilityDiscoveryResult`."""
        from review_controls.approvability import (
            ApprovabilityDiscoveryResult,
            ApprovabilityParseError,
            parse_approvability_markdown,
        )

        if self.approvability_error is not None:
            return ApprovabilityDiscoveryResult(policy=None, error=self.approvability_error)
        if self.approvability_file is None:
            return ApprovabilityDiscoveryResult(policy=None, error=None)
        try:
            policy = parse_approvability_markdown(
                self.approvability_file.content,
                source_path=self.approvability_file.source_path,
                source_namespace=self.approvability_file.namespace,
            )
        except ApprovabilityParseError as exc:
            return ApprovabilityDiscoveryResult(
                policy=None,
                error=(self.approvability_file.source_path, str(exc)),
            )
        return ApprovabilityDiscoveryResult(policy=policy, error=None)

    def discover_check_run_agents(
        self,
        *,
        max_agents: int = 25,
    ) -> CheckRunAgentDiscoveryResult:
        """Parse cascaded ``check-run-agents/**/*.md`` files with local overrides applied."""
        from review_controls.check_run_agents import load_check_run_agent_entries

        return load_check_run_agent_entries(
            [
                (
                    entry.relative_id,
                    entry.source_path,
                    entry.namespace,
                    entry.content,
                )
                for entry in self.check_run_agent_files
            ],
            pre_errors=self.check_run_agent_errors,
            max_agents=max_agents,
        )


def validate_policy_cascade_for_settings(cascade: ResolvedPolicyCascade) -> None:
    """Fail closed with :class:`PolicyInheritanceError` when settings-affecting files failed."""
    if cascade.config_error is not None:
        raise PolicyInheritanceError(
            f"Cannot apply policy config with error in '{cascade.config_error[0]}': "
            f"{cascade.config_error[1]}"
        )
    if cascade.ignore_error is not None:
        raise PolicyInheritanceError(
            f"Cannot apply policy ignore with error in '{cascade.ignore_error[0]}': "
            f"{cascade.ignore_error[1]}"
        )
    if cascade.correctness_errors:
        first_path, first_reason = cascade.correctness_errors[0]
        raise PolicyInheritanceError(
            f"Cannot apply policy correctness rules with error in '{first_path}': {first_reason}"
        )


def merge_correctness_path_instructions(
    existing: Sequence[Any],
    rules: Sequence[CorrectnessMarkdownRule],
) -> tuple[list[Any], bool, bool]:
    """Append enabled correctness rules into ``existing`` without exact duplicates.

    Returns ``(merged_instructions, added_local_rule, added_policy_rule)``.
    """
    output: list[Any] = list(existing)
    seen_keys: set[tuple[str, tuple[str, ...], str]] = set()
    for item in output:
        if isinstance(item, PathInstruction):
            seen_keys.add((item.path, tuple(item.exclude), item.instructions))
        elif isinstance(item, Mapping):
            seen_keys.add(
                (
                    str(item.get("path", "")).strip(),
                    tuple(str(x).strip() for x in (item.get("exclude") or [])),
                    str(item.get("instructions", "")).strip(),
                )
            )

    added_local = False
    added_policy = False
    for rule in rules:
        for pi in rule.to_path_instructions():
            dedup_key = (pi.path, tuple(pi.exclude), pi.instructions)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                output.append(pi.model_dump())
                if rule.origin == "local":
                    added_local = True
                else:
                    added_policy = True
    return (output, added_local, added_policy)


def resolve_policy_cascade(
    local_bundle: PolicyBundle,
    policy_bundle: PolicyBundle | None = None,
    *,
    template_context: PolicyTemplateContext | None = None,
) -> ResolvedPolicyCascade:
    """Resolve effective files and rules by cascading ``local_bundle`` over ``policy_bundle``."""
    if policy_bundle is not None and template_context is None:
        raise ValueError("template_context is required when policy_bundle is provided")

    warnings: list[str] = []

    def _add_warnings(items: tuple[str, ...]) -> None:
        for item in items:
            if item not in warnings:
                warnings.append(item)

    # 1. Policy config.yml base sections
    inherited_config: dict[str, Any] = {}
    config_error: tuple[str, str] | None = local_bundle.config_error
    if config_error is None and policy_bundle is not None and template_context is not None:
        if policy_bundle.config_error is not None:
            config_error = policy_bundle.config_error
        elif policy_bundle.config_file is not None:
            try:
                inherited_config, cfg_warnings = _extract_safe_policy_config(
                    policy_bundle.config_file,
                    template_context=template_context,
                )
            except PolicyInheritanceError as exc:
                config_error = (policy_bundle.config_file.source_path, str(exc))
            else:
                _add_warnings(cfg_warnings)

    # 2. Ignore file cascade: local ignore replaces the ENTIRE policy ignore, even when empty!
    ignore_source: Literal["local", "policy", "none"] = "none"
    effective_ignore_text = ""
    ignore_error: tuple[str, str] | None = None
    if local_bundle.ignore_error is not None:
        ignore_error = local_bundle.ignore_error
    elif local_bundle.ignore_file is not None:
        ignore_source = "local"
        effective_ignore_text = local_bundle.ignore_file.content
    elif policy_bundle is not None and template_context is not None:
        if policy_bundle.ignore_error is not None:
            ignore_error = policy_bundle.ignore_error
        elif policy_bundle.ignore_file is not None:
            ignore_source = "policy"
            effective_ignore_text, ig_warnings = interpolate_policy_template(
                policy_bundle.ignore_file.content,
                template_context,
            )
            _add_warnings(ig_warnings)

    ignore_set = (
        parse_ignore_file(effective_ignore_text) if ignore_source != "none" else IgnorePatternSet()
    )

    # 3. Approvability cascade: local file (or local error) wins completely over policy file.
    approvability_source: Literal["local", "policy", "none"] = "none"
    approvability_file: PolicyFileEntry | None = None
    approvability_error: tuple[str, str] | None = None
    if local_bundle.approvability_error is not None:
        approvability_error = local_bundle.approvability_error
    elif local_bundle.approvability_file is not None:
        approvability_source = "local"
        approvability_file = local_bundle.approvability_file
    elif policy_bundle is not None and template_context is not None:
        if policy_bundle.approvability_error is not None:
            approvability_error = policy_bundle.approvability_error
        elif policy_bundle.approvability_file is not None:
            rendered_app, app_warnings = interpolate_markdown_with_frontmatter(
                policy_bundle.approvability_file.content,
                template_context,
            )
            _add_warnings(app_warnings)
            approvability_source = "policy"
            approvability_file = PolicyFileEntry(
                relative_id=policy_bundle.approvability_file.relative_id,
                source_path=policy_bundle.approvability_file.source_path,
                namespace=policy_bundle.approvability_file.namespace,
                origin="policy",
                content=rendered_app,
            )

    # 4. Check Run Agents relative subfolder override cascade
    merged_cra: dict[str, PolicyFileEntry] = {}
    cra_errors: list[tuple[str, str]] = []
    local_claimed_cra = set(local_bundle.check_run_agents) | set(
        local_bundle.check_run_agent_errors
    )
    for rel_id in sorted(local_bundle.check_run_agent_errors):
        cra_errors.append(local_bundle.check_run_agent_errors[rel_id])
    for rel_id, entry in local_bundle.check_run_agents.items():
        merged_cra[rel_id] = entry

    if policy_bundle is not None and template_context is not None:
        for rel_id in sorted(policy_bundle.check_run_agent_errors):
            if rel_id not in local_claimed_cra:
                cra_errors.append(policy_bundle.check_run_agent_errors[rel_id])
        for rel_id, entry in policy_bundle.check_run_agents.items():
            if rel_id in local_claimed_cra:
                continue
            rendered_cra, cra_warn = interpolate_markdown_with_frontmatter(
                entry.content,
                template_context,
            )
            _add_warnings(cra_warn)
            merged_cra[rel_id] = PolicyFileEntry(
                relative_id=entry.relative_id,
                source_path=entry.source_path,
                namespace=entry.namespace,
                origin="policy",
                content=rendered_cra,
            )

    ordered_cra = tuple(merged_cra[key] for key in sorted(merged_cra))

    # 5. Correctness Markdown relative subfolder override cascade
    merged_corr_entries: dict[str, PolicyFileEntry] = {}
    corr_errors: list[tuple[str, str]] = []
    local_claimed_corr = set(local_bundle.correctness_files) | set(local_bundle.correctness_errors)
    for rel_id in sorted(local_bundle.correctness_errors):
        corr_errors.append(local_bundle.correctness_errors[rel_id])
    for rel_id, entry in local_bundle.correctness_files.items():
        merged_corr_entries[rel_id] = entry

    if policy_bundle is not None and template_context is not None:
        for rel_id in sorted(policy_bundle.correctness_errors):
            if rel_id not in local_claimed_corr:
                corr_errors.append(policy_bundle.correctness_errors[rel_id])
        for rel_id, entry in policy_bundle.correctness_files.items():
            if rel_id in local_claimed_corr:
                continue
            rendered_corr, corr_warn = interpolate_markdown_with_frontmatter(
                entry.content,
                template_context,
            )
            _add_warnings(corr_warn)
            merged_corr_entries[rel_id] = PolicyFileEntry(
                relative_id=entry.relative_id,
                source_path=entry.source_path,
                namespace=entry.namespace,
                origin="policy",
                content=rendered_corr,
            )

    parsed_corr: list[CorrectnessMarkdownRule] = []
    for rel_id in sorted(merged_corr_entries):
        entry = merged_corr_entries[rel_id]
        try:
            rule = parse_correctness_markdown(
                entry.content,
                relative_id=entry.relative_id,
                source_path=entry.source_path,
                source_namespace=entry.namespace,
                origin=entry.origin,
            )
        except CorrectnessParseError as exc:
            corr_errors.append((entry.source_path, str(exc)))
            continue
        _add_warnings(rule.warnings)
        parsed_corr.append(rule)

    return ResolvedPolicyCascade(
        policy_applied=policy_bundle is not None,
        policy_source=policy_bundle.source_label if policy_bundle is not None else None,
        inherited_config_overrides=inherited_config,
        config_error=config_error,
        ignore_source=ignore_source,
        effective_ignore_text=effective_ignore_text,
        ignore_set=ignore_set,
        ignore_error=ignore_error,
        approvability_source=approvability_source,
        approvability_file=approvability_file,
        approvability_error=approvability_error,
        check_run_agent_files=ordered_cra,
        check_run_agent_errors=tuple(cra_errors),
        correctness_rules=tuple(parsed_corr),
        correctness_errors=tuple(corr_errors),
        warnings=tuple(warnings),
    )


async def resolve_repository_policy_inheritance(
    settings: Settings,
    *,
    repo_full_name: str | None = None,
    default_branch: str = "main",
    workspace_root: Path | None = None,
    allowed_policy_root: Path | None = None,
    github_client: PolicyGitHubClientProtocol | None = None,
    cache: AsyncPolicyBundleCache | None = None,
    workspace_default_policy_repo: str | None = None,
    workspace_default_policy_ref: str | None = None,
    include_macroscope_compat: bool = True,
) -> ResolvedPolicyCascade:
    """High-level resolver loading local + configured Policy Repo bundles for ``settings``.

    Honors Macroscope's explicit clear rule: when a repository explicitly sets
    ``repository.policy_repo: null`` / ``""`` / ``"none"``, policy inheritance is
    disabled and does NOT fall back to ``workspace_default_policy_repo``.
    """
    local_root = (workspace_root or settings.resolved_workspace_root()).resolve()
    local_bundle = load_local_policy_bundle(
        local_root,
        origin="local",
        include_macroscope_compat=include_macroscope_compat,
    )

    repo_cfg = settings.repository
    effective_policy_repo: str | None = repo_cfg.policy_repo
    effective_policy_ref: str | None = repo_cfg.policy_ref
    effective_policy_path: str | None = repo_cfg.policy_path

    if (
        effective_policy_repo is None
        and effective_policy_path is None
        and not repo_cfg.policy_inheritance_explicitly_cleared
        and workspace_default_policy_repo
    ):
        cleaned_ws = workspace_default_policy_repo.strip()
        if cleaned_ws and cleaned_ws.lower() != "none":
            effective_policy_repo = cleaned_ws
            if effective_policy_ref is None:
                effective_policy_ref = workspace_default_policy_ref

    if effective_policy_repo is None and effective_policy_path is None:
        return resolve_policy_cascade(local_bundle, None)

    target_full_name = repo_full_name or repo_cfg.target
    if not target_full_name:
        target_full_name = f"local/{local_root.name or 'repo'}"
    template_context = PolicyTemplateContext.from_repo_full_name(
        target_full_name,
        default_branch=default_branch,
        extra_vars=repo_cfg.policy_vars,
    )

    if effective_policy_path is not None:
        if effective_policy_path.startswith("~"):
            raise PolicyInheritanceError(
                "repository.policy_path cannot use '~' home-directory expansion"
            )
        raw_policy_path = Path(effective_policy_path)
        boundary_root = (allowed_policy_root or local_root).resolve()
        if allowed_policy_root is None and (
            raw_policy_path.is_absolute() or ".." in raw_policy_path.parts
        ):
            raise PolicyInheritanceError(
                "repository.policy_path must be a relative path inside the workspace"
            )
        candidate_dir = (
            raw_policy_path if raw_policy_path.is_absolute() else (local_root / raw_policy_path)
        )
        resolved_policy_dir = candidate_dir.resolve()
        if not resolved_policy_dir.is_relative_to(boundary_root):
            raise PolicyInheritanceError(
                "repository.policy_path resolves outside the allowed workspace boundary"
            )
        policy_bundle = load_local_policy_bundle(
            resolved_policy_dir,
            origin="policy",
            source_label=resolved_policy_dir.as_posix(),
            include_macroscope_compat=include_macroscope_compat,
        )
    else:
        if effective_policy_repo is None:
            return resolve_policy_cascade(local_bundle, None)
        if github_client is None:
            raise PolicyInheritanceError(
                f"GitHub client is required to load Policy Repo '{effective_policy_repo}'."
            )
        if cache is not None:
            policy_bundle = await cache.get_or_load(
                github_client,
                effective_policy_repo,
                ref=effective_policy_ref,
                include_macroscope_compat=include_macroscope_compat,
            )
        else:
            policy_bundle = await load_github_policy_bundle(
                github_client,
                effective_policy_repo,
                ref=effective_policy_ref,
                include_macroscope_compat=include_macroscope_compat,
            )

    return resolve_policy_cascade(
        local_bundle,
        policy_bundle,
        template_context=template_context,
    )


__all__ = [
    "ALLOWED_POLICY_CONFIG_SECTIONS",
    "MAX_POLICY_BUNDLE_FILES",
    "MAX_POLICY_DIRECTORY_DEPTH",
    "MAX_POLICY_FILE_BYTES",
    "AsyncPolicyBundleCache",
    "CorrectnessMarkdownRule",
    "CorrectnessParseError",
    "IgnorePatternRule",
    "IgnorePatternSet",
    "PolicyBundle",
    "PolicyFileEntry",
    "PolicyGitHubClientProtocol",
    "PolicyInheritanceError",
    "PolicyNamespace",
    "PolicyOrigin",
    "PolicyTemplateContext",
    "ResolvedPolicyCascade",
    "interpolate_markdown_with_frontmatter",
    "interpolate_policy_template",
    "interpolate_yaml_structure",
    "load_github_policy_bundle",
    "load_local_policy_bundle",
    "merge_correctness_path_instructions",
    "parse_correctness_markdown",
    "parse_ignore_file",
    "parse_ignore_lines",
    "resolve_policy_cascade",
    "resolve_repository_policy_inheritance",
    "validate_policy_cascade_for_settings",
]
