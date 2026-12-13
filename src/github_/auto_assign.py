"""CODEOWNERS and commit-history Auto-Assign Human Reviewer engine (OP-193).

Assigns human and/or organization-team reviewers when a pull request is opened
with zero reviewers already requested or having reviewed:

1. Discovers ``.github/CODEOWNERS``, ``CODEOWNERS``, or ``docs/CODEOWNERS``
   (from the PR base branch via :class:`RepositoryHandle` or a local workspace)
   and evaluates GitHub's last-matching pattern rule across all touched files
   (including ``previous_filename`` on renames and zero-owner reset rules).
2. Falls back to commit-history expertise scoring across the PR's changed files
   (via bounded ``RepositoryHandle.list_repository_commits`` and safe
   ``shell=False`` local ``git log`` ``@users.noreply.github.com`` attribution)
   when ``CODEOWNERS`` yields no eligible reviewer.
3. Strictly excludes the PR author and bot accounts (``[bot]``, Dependabot,
   OpenRabbit, Copilot, GitHub Actions, Renovate, Macroscope).
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from cli.logging import get_logger
from configs.hierarchy import DEPENDABOT_LOGINS
from configs.settings import Settings
from github_.client import GitHubAPIError, GitHubAuthError
from github_.inline_replies import DEFAULT_OPENRABBIT_BOT_LOGINS
from github_.models import (
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestReview,
    PullRequestSummary,
)
from review_controls.eligibility import (
    evaluate_pr_review_eligibility,
    is_cross_repo_pull_request,
)
from review_controls.glob_paths import (
    has_unescaped_trailing_slash,
    matches_any_glob_path,
    normalize_repository_path,
    strip_unescaped_trailing_space,
    unescape_gitignore_segments,
)

_log = get_logger(__name__)

CODEOWNERS_CANDIDATE_PATHS: tuple[str, ...] = (
    ".github/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
)
MAX_CODEOWNERS_BYTES = 262_144
DEFAULT_MAX_AUTO_ASSIGN_REVIEWERS = 2
MAX_HISTORY_FILES_TO_QUERY = 5
MAX_HISTORY_CONCURRENCY = 3
MAX_EMAIL_LOOKUPS = 5

_GITHUB_USER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_GITHUB_TEAM_RE = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_][A-Za-z0-9_-]{0,99})$"
)
_GITHUB_NOREPLY_EMAIL_RE = re.compile(
    r"^(?:\d+\+)?([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))@users\.noreply\.github\.com$",
    re.IGNORECASE,
)
_EMAIL_OWNER_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

_WELL_KNOWN_BOT_LOGINS = frozenset(
    {
        *DEFAULT_OPENRABBIT_BOT_LOGINS,
        *DEPENDABOT_LOGINS,
        "copilot",
        "copilot-pull-request-reviewer[bot]",
        "github-actions",
        "github-actions[bot]",
        "renovate",
        "renovate[bot]",
        "macroscopeapp",
        "macroscopeapp[bot]",
    }
)

AutoAssignStatus = Literal[
    "assigned",
    "disabled",
    "not_opened_event",
    "draft_skipped",
    "cross_repo_pr_disabled",
    "filtered_out",
    "pull_request_not_open",
    "already_has_reviewer",
    "no_candidates",
    "api_error",
]
AutoAssignSource = Literal["codeowners", "commit_history", "none"]


class AutoAssignHandleProtocol(Protocol):
    """Subset of :class:`github_.repository.RepositoryHandle` used by auto-assign."""

    @property
    def owner(self) -> str: ...

    @property
    def repo(self) -> str: ...

    @property
    def full_name(self) -> str: ...

    async def get_pull_request(self, number: int) -> PullRequest: ...

    async def list_pull_files(self, number: int) -> list[PullRequestFile]: ...

    async def list_pull_reviews(self, number: int) -> list[PullRequestReview]: ...

    async def get_file_text(self, path: str, ref: str, *, max_bytes: int) -> str: ...

    async def list_repository_commits(
        self,
        *,
        path: str | None = None,
        sha: str | None = None,
        per_page: int = 30,
    ) -> list[PullRequestCommit]: ...

    async def request_pull_reviewers(
        self,
        number: int,
        *,
        reviewers: Sequence[str] = (),
        team_reviewers: Sequence[str] = (),
    ) -> PullRequest: ...


@dataclass(frozen=True)
class CodeOwnerTarget:
    """One user (``@login``), team (``@org/slug``), or email entry on a ``CODEOWNERS`` rule."""

    kind: Literal["user", "team", "email"]
    handle: str
    org: str | None = None
    team_slug: str | None = None


@dataclass(frozen=True)
class CodeOwnersRule:
    """One compiled pattern line from a ``CODEOWNERS`` file."""

    line_number: int
    raw_pattern: str
    globs: tuple[str, ...]
    owners: tuple[CodeOwnerTarget, ...]
    is_reset: bool = False


@dataclass(frozen=True)
class CodeOwnersFile:
    """Parsed ``CODEOWNERS`` ruleset supporting last-matching pattern evaluation."""

    source_path: str
    rules: tuple[CodeOwnersRule, ...]

    def owners_for_path(self, path: str) -> tuple[CodeOwnerTarget, ...]:
        """Return the owners from the **last** matching rule for ``path``."""
        normalized = normalize_repository_path(path)
        if not normalized:
            return ()
        winning: tuple[CodeOwnerTarget, ...] = ()
        for rule in self.rules:
            if matches_any_glob_path(normalized, rule.globs):
                winning = rule.owners
        return winning


@dataclass(frozen=True)
class AutoAssignResult:
    """Outcome of one automatic reviewer assignment evaluation."""

    status: AutoAssignStatus
    source: AutoAssignSource = "none"
    assigned_users: tuple[str, ...] = ()
    assigned_teams: tuple[str, ...] = ()
    codeowners_path: str | None = None
    detail: str = ""


def is_bot_reviewer_login(login: str | None) -> bool:
    """Return ``True`` when ``login`` is empty or identifies a known bot account."""
    if not login:
        return True
    cleaned = login.strip().lstrip("@").casefold()
    if not cleaned:
        return True
    return cleaned.endswith("[bot]") or cleaned in _WELL_KNOWN_BOT_LOGINS


def is_eligible_human_reviewer(
    login: str | None,
    *,
    pr_author_login: str,
    excluded_logins: Iterable[str] = (),
) -> bool:
    """Return ``True`` when ``login`` is a valid human GitHub username distinct from ``pr_author_login``."""
    if not login:
        return False
    cleaned = login.strip().lstrip("@")
    if not _GITHUB_USER_RE.fullmatch(cleaned):
        return False
    if is_bot_reviewer_login(cleaned):
        return False
    lowered = cleaned.casefold()
    if pr_author_login and lowered == pr_author_login.strip().lstrip("@").casefold():
        return False
    excluded_set = {item.strip().lstrip("@").casefold() for item in excluded_logins if item.strip()}
    return lowered not in excluded_set


def _split_codeowners_tokens(raw_line: str) -> list[str]:
    """Split a ``CODEOWNERS`` line into ``[pattern, owner1, ...]`` honoring ``\\ `` in patterns."""
    line = raw_line.rstrip("\r\n").lstrip(" \t")
    if not line or line.startswith("#"):
        return []

    tokens: list[str] = []
    current: list[str] = []
    idx = 0
    length = len(line)
    in_pattern = True

    while idx < length:
        ch = line[idx]
        if in_pattern and ch == "\\" and idx + 1 < length:
            current.append(ch)
            current.append(line[idx + 1])
            idx += 2
            continue
        if ch in (" ", "\t"):
            if current:
                tok = "".join(current)
                if not in_pattern and tok.startswith("#"):
                    break
                tokens.append(tok)
                current = []
                in_pattern = False
            idx += 1
            continue
        current.append(ch)
        idx += 1

    if current:
        tok = "".join(current)
        if in_pattern or not tok.startswith("#"):
            tokens.append(tok)
    return tokens


def _tail_has_unescaped_glob(expr: str) -> bool:
    """Return ``True`` when the final path segment of ``expr`` contains unescaped ``*``, ``?``, or ``[``."""
    has_glob = False
    idx = 0
    length = len(expr)
    while idx < length:
        ch = expr[idx]
        if ch == "\\" and idx + 1 < length:
            idx += 2
            continue
        if ch == "/":
            has_glob = False
        elif ch in ("*", "?"):
            has_glob = True
        idx += 1
    return has_glob


def _has_unsupported_codeowners_syntax(expr: str) -> bool:
    """Return ``True`` when ``expr`` contains pattern syntax GitHub ``CODEOWNERS`` skips."""
    idx = 0
    length = len(expr)
    while idx < length:
        ch = expr[idx]
        if ch == "\\":
            if idx + 1 >= length:
                return True
            idx += 2
            continue
        if ch in ("[", "]", "{", "}"):
            return True
        idx += 1
    return False


def _compile_codeowners_pattern(raw_pattern: str) -> tuple[str, ...] | None:
    expr = strip_unescaped_trailing_space(raw_pattern.lstrip(" \t"))
    if not expr or expr.startswith("!") or _has_unsupported_codeowners_syntax(expr):
        return None

    anchored = expr.startswith("/")
    while expr.startswith("/"):
        expr = expr[1:]

    dir_only = has_unescaped_trailing_slash(expr)
    while has_unescaped_trailing_slash(expr):
        expr = expr[:-1]

    if expr == "*" and not anchored and not dir_only:
        return ("*", "**/*")

    tail_has_glob = _tail_has_unescaped_glob(expr)
    segments = unescape_gitignore_segments(expr)
    if not segments:
        return None

    if segments == ["**"] and not anchored and not dir_only:
        return ("*", "**/*")
    if len(segments) >= 2 and segments[-1] == "**":
        prefix = "/".join(segments[:-1])
        return (f"{prefix}/**/*",)

    norm = "/".join(segments)
    has_internal_slash = len(segments) > 1

    globs: list[str] = []
    if anchored or has_internal_slash:
        if dir_only:
            globs.append(f"{norm}/**/*")
        elif tail_has_glob:
            globs.append(norm)
        else:
            globs.append(norm)
            globs.append(f"{norm}/**/*")
    else:
        if dir_only:
            globs.append(f"{norm}/**/*")
            globs.append(f"**/{norm}/**/*")
        elif tail_has_glob:
            globs.append(norm)
            globs.append(f"**/{norm}")
        else:
            globs.append(norm)
            globs.append(f"**/{norm}")
            globs.append(f"{norm}/**/*")
            globs.append(f"**/{norm}/**/*")

    return tuple(dict.fromkeys(globs))


def _parse_owner_token(token: str) -> CodeOwnerTarget | None:
    cleaned = token.strip()
    if not cleaned:
        return None
    if not cleaned.startswith("@"):
        noreply_match = _GITHUB_NOREPLY_EMAIL_RE.fullmatch(cleaned)
        if noreply_match is not None:
            return CodeOwnerTarget(kind="user", handle=noreply_match.group(1))
        if _EMAIL_OWNER_RE.fullmatch(cleaned):
            return CodeOwnerTarget(kind="email", handle=cleaned)
        return None
    body = cleaned[1:].strip()
    if not body:
        return None
    team_match = _GITHUB_TEAM_RE.fullmatch(body)
    if team_match is not None:
        org, slug = team_match.group(1), team_match.group(2)
        return CodeOwnerTarget(
            kind="team",
            handle=f"{org}/{slug}",
            org=org,
            team_slug=slug,
        )
    if _GITHUB_USER_RE.fullmatch(body):
        return CodeOwnerTarget(kind="user", handle=body)
    return None


def parse_codeowners(
    content: str,
    *,
    source_path: str = ".github/CODEOWNERS",
) -> CodeOwnersFile:
    """Parse a GitHub ``CODEOWNERS`` file into ordered rules."""
    cleaned = content.lstrip("\ufeff")
    rules: list[CodeOwnersRule] = []
    for idx, raw_line in enumerate(cleaned.splitlines(), start=1):
        tokens = _split_codeowners_tokens(raw_line)
        if not tokens:
            continue
        globs = _compile_codeowners_pattern(tokens[0])
        if globs is None:
            continue
        if len(tokens) == 1:
            rules.append(
                CodeOwnersRule(
                    line_number=idx,
                    raw_pattern=tokens[0],
                    globs=globs,
                    owners=(),
                    is_reset=True,
                )
            )
            continue
        owners: list[CodeOwnerTarget] = []
        seen_handles: set[tuple[str, str]] = set()
        for owner_tok in tokens[1:]:
            parsed = _parse_owner_token(owner_tok)
            if parsed is None:
                continue
            dedup_key = (parsed.kind, parsed.handle.casefold())
            if dedup_key not in seen_handles:
                seen_handles.add(dedup_key)
                owners.append(parsed)
        if not owners:
            # Lines with owner tokens where none are valid GitHub handles or emails
            # have invalid owner syntax and must not act as ownerless resets.
            continue
        rules.append(
            CodeOwnersRule(
                line_number=idx,
                raw_pattern=tokens[0],
                globs=globs,
                owners=tuple(owners),
                is_reset=False,
            )
        )
    return CodeOwnersFile(source_path=source_path, rules=tuple(rules))


def discover_local_codeowners(workspace_root: Path) -> CodeOwnersFile | None:
    """Load the first existing ``CODEOWNERS`` file under ``workspace_root`` safely."""
    if not workspace_root.is_dir():
        return None
    resolved_root = workspace_root.resolve()
    for rel_path in CODEOWNERS_CANDIDATE_PATHS:
        candidate = resolved_root / rel_path
        if not candidate.exists() and not candidate.is_symlink():
            continue
        if not candidate.is_file():
            continue
        try:
            resolved_file = candidate.resolve()
            if not resolved_file.is_relative_to(resolved_root):
                continue
            if resolved_file.stat().st_size > MAX_CODEOWNERS_BYTES:
                continue
            content = resolved_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        return parse_codeowners(content, source_path=rel_path)
    return None


async def load_repository_codeowners(
    handle: AutoAssignHandleProtocol,
    *,
    base_ref: str,
    workspace_root: Path | None = None,
) -> CodeOwnersFile | None:
    """Discover ``CODEOWNERS`` on ``base_ref`` via GitHub API, falling back to ``workspace_root``."""
    clean_ref = base_ref.strip()
    remote_not_found_count = 0
    if clean_ref:
        for rel_path in CODEOWNERS_CANDIDATE_PATHS:
            try:
                content = await handle.get_file_text(
                    rel_path,
                    clean_ref,
                    max_bytes=MAX_CODEOWNERS_BYTES,
                )
            except GitHubAPIError as exc:
                if exc.status_code == 404:
                    remote_not_found_count += 1
                    continue
                _log.warning(
                    "auto_assign.codeowners_fetch_failed",
                    repo=handle.full_name,
                    path=rel_path,
                    status_code=exc.status_code,
                )
                break
            except GitHubAuthError:
                break
            return parse_codeowners(content, source_path=rel_path)

    # Only fall back to an explicitly supplied local workspace when remote lookup
    # could not complete (not when GitHub authoritatively returned 404 for all candidates).
    if workspace_root is not None and remote_not_found_count < len(CODEOWNERS_CANDIDATE_PATHS):
        return discover_local_codeowners(workspace_root)
    return None


def select_codeowners_reviewers(
    codeowners: CodeOwnersFile,
    files: Sequence[PullRequestFile],
    *,
    pr_author_login: str,
    repo_owner: str,
    excluded_logins: Iterable[str] = (),
    max_reviewers: int = DEFAULT_MAX_AUTO_ASSIGN_REVIEWERS,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Rank eligible ``CODEOWNERS`` user and team reviewers across changed ``files``."""
    if max_reviewers < 1 or not files or not codeowners.rules:
        return ((), ())

    # key: (kind, lowered_identifier) -> (display_identifier, files_count, lines_count, first_seen_order)
    scores: dict[tuple[str, str], tuple[str, int, int, int]] = {}
    order_counter = 0

    for pr_file in files:
        candidate_paths = [pr_file.filename]
        if pr_file.previous_filename and pr_file.previous_filename != pr_file.filename:
            candidate_paths.append(pr_file.previous_filename)

        file_targets: list[CodeOwnerTarget] = []
        seen_for_file: set[tuple[str, str]] = set()
        for path in candidate_paths:
            for target in codeowners.owners_for_path(path):
                t_key = (target.kind, target.handle.casefold())
                if t_key not in seen_for_file:
                    seen_for_file.add(t_key)
                    file_targets.append(target)

        line_weight = max(1, int(pr_file.changes or (pr_file.additions + pr_file.deletions) or 1))
        for target in file_targets:
            if target.kind == "user":
                if not is_eligible_human_reviewer(
                    target.handle,
                    pr_author_login=pr_author_login,
                    excluded_logins=excluded_logins,
                ):
                    continue
                ident = target.handle
                s_key = ("user", ident.casefold())
            elif target.kind == "team":
                if (
                    not target.org
                    or not target.team_slug
                    or not repo_owner
                    or target.org.casefold() != repo_owner.strip().casefold()
                ):
                    continue
                ident = target.team_slug
                s_key = ("team", ident.casefold())
            else:
                continue

            prev = scores.get(s_key)
            if prev is None:
                scores[s_key] = (ident, 1, line_weight, order_counter)
                order_counter += 1
            else:
                scores[s_key] = (prev[0], prev[1] + 1, prev[2] + line_weight, prev[3])

    ranked = sorted(
        scores.items(),
        key=lambda item: (-item[1][1], -item[1][2], item[1][3]),
    )[:max_reviewers]

    users: list[str] = []
    teams: list[str] = []
    for (kind, _), (display, _, _, _) in ranked:
        if kind == "user":
            users.append(display)
        else:
            teams.append(display)
    return (tuple(users), tuple(teams))


async def resolve_codeowners_emails(
    codeowners: CodeOwnersFile,
    files: Sequence[PullRequestFile],
    *,
    handle: AutoAssignHandleProtocol,
    base_ref: str,
) -> CodeOwnersFile:
    """Resolve ``CODEOWNERS`` email targets matching touched ``files`` to GitHub user accounts."""
    if not files or not codeowners.rules:
        return codeowners

    email_paths: dict[str, tuple[str, list[str]]] = {}
    for pr_file in files:
        candidate_paths = [pr_file.filename]
        if pr_file.previous_filename and pr_file.previous_filename != pr_file.filename:
            candidate_paths.append(pr_file.previous_filename)
        for path in candidate_paths:
            for target in codeowners.owners_for_path(path):
                if target.kind != "email":
                    continue
                key = target.handle.casefold()
                entry = email_paths.get(key)
                if entry is None:
                    email_paths[key] = (target.handle, [path])
                elif path not in entry[1] and len(entry[1]) < 2:
                    entry[1].append(path)

    if not email_paths:
        return codeowners

    resolved_map: dict[str, str] = {}
    search_fn = getattr(handle, "search_user_login_by_email", None)

    for email_key, (raw_email, sample_paths) in list(email_paths.items())[:MAX_EMAIL_LOOKUPS]:
        login: str | None = None
        if callable(search_fn):
            try:
                candidate_login = await search_fn(raw_email)
                if isinstance(candidate_login, str) and _GITHUB_USER_RE.fullmatch(
                    candidate_login.strip()
                ):
                    login = candidate_login.strip()
            except (GitHubAPIError, GitHubAuthError):
                login = None

        if login is None:
            for sample_path in sample_paths:
                norm_path = normalize_repository_path(sample_path)
                if not norm_path or ".." in norm_path.split("/"):
                    continue
                try:
                    commits = await handle.list_repository_commits(
                        path=norm_path,
                        sha=base_ref or None,
                        per_page=15,
                    )
                except (GitHubAPIError, GitHubAuthError):
                    continue
                for commit in commits:
                    commit_author = commit.commit.author
                    raw_commit_email = commit_author.email if commit_author is not None else None
                    if not raw_commit_email or raw_commit_email.strip().casefold() != email_key:
                        continue
                    if commit.author is not None and _GITHUB_USER_RE.fullmatch(
                        commit.author.login.strip()
                    ):
                        login = commit.author.login.strip()
                        break
                if login is not None:
                    break

        if login is not None:
            resolved_map[email_key] = login

    if not resolved_map:
        return codeowners

    updated_rules: list[CodeOwnersRule] = []
    for rule in codeowners.rules:
        if not any(t.kind == "email" and t.handle.casefold() in resolved_map for t in rule.owners):
            updated_rules.append(rule)
            continue
        new_owners: list[CodeOwnerTarget] = []
        seen: set[tuple[str, str]] = set()
        for target in rule.owners:
            mapped_login = (
                resolved_map.get(target.handle.casefold()) if target.kind == "email" else None
            )
            replacement = (
                CodeOwnerTarget(kind="user", handle=mapped_login)
                if mapped_login is not None
                else target
            )
            dedup_key = (replacement.kind, replacement.handle.casefold())
            if dedup_key not in seen:
                seen.add(dedup_key)
                new_owners.append(replacement)
        updated_rules.append(
            CodeOwnersRule(
                line_number=rule.line_number,
                raw_pattern=rule.raw_pattern,
                globs=rule.globs,
                owners=tuple(new_owners),
                is_reset=rule.is_reset,
            )
        )
    return CodeOwnersFile(source_path=codeowners.source_path, rules=tuple(updated_rules))


def _is_covered_only_by_unresolved_email_owners(
    codeowners: CodeOwnersFile | None,
    pr_file: PullRequestFile,
) -> bool:
    if codeowners is None:
        return False
    candidate_paths = [pr_file.filename]
    if pr_file.previous_filename and pr_file.previous_filename != pr_file.filename:
        candidate_paths.append(pr_file.previous_filename)
    collected: list[CodeOwnerTarget] = []
    for path in candidate_paths:
        collected.extend(codeowners.owners_for_path(path))
    return bool(collected) and all(target.kind == "email" for target in collected)


def _extract_local_git_noreply_logins(
    workspace_root: Path,
    paths: Sequence[str],
    *,
    max_commits: int = 40,
) -> list[str]:
    git_entry = workspace_root / ".git"
    if not git_entry.exists():
        return []

    safe_paths: list[str] = []
    for raw in paths:
        norm = normalize_repository_path(raw)
        if not norm or norm.startswith("-") or ".." in norm.split("/"):
            continue
        safe_paths.append(norm)
    if not safe_paths:
        return []

    cmd = [
        "git",
        "-C",
        str(workspace_root.resolve()),
        "log",
        "--no-merges",
        f"-n{max(1, min(100, max_commits))}",
        "--format=%ae",
        "--",
        *safe_paths[:MAX_HISTORY_FILES_TO_QUERY],
    ]
    try:
        completed = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    if completed.returncode != 0 or not completed.stdout:
        return []

    logins: list[str] = []
    for line in completed.stdout.splitlines():
        match = _GITHUB_NOREPLY_EMAIL_RE.fullmatch(line.strip())
        if match is not None:
            logins.append(match.group(1))
    return logins


async def rank_commit_history_reviewers(
    handle: AutoAssignHandleProtocol,
    files: Sequence[PullRequestFile],
    *,
    base_ref: str,
    pr_author_login: str,
    excluded_logins: Iterable[str] = (),
    workspace_root: Path | None = None,
    max_reviewers: int = DEFAULT_MAX_AUTO_ASSIGN_REVIEWERS,
    commits_per_file: int = 15,
) -> tuple[str, ...]:
    """Score recent commit authors on touched files when ``CODEOWNERS`` yields no match."""
    if max_reviewers < 1 or not files:
        return ()

    sorted_files = sorted(
        files,
        key=lambda f: -(f.changes or (f.additions + f.deletions) or 0),
    )[:MAX_HISTORY_FILES_TO_QUERY]

    scores: dict[str, tuple[str, float, int]] = {}
    order_seq = 0

    def _add_score(login: str, weight: float) -> None:
        nonlocal order_seq
        if not is_eligible_human_reviewer(
            login,
            pr_author_login=pr_author_login,
            excluded_logins=excluded_logins,
        ):
            return
        key = login.casefold()
        existing = scores.get(key)
        if existing is None:
            scores[key] = (login, weight, order_seq)
            order_seq += 1
        else:
            scores[key] = (existing[0], existing[1] + weight, existing[2])

    semaphore = asyncio.Semaphore(MAX_HISTORY_CONCURRENCY)

    async def _query_one_file(pr_file: PullRequestFile) -> list[tuple[str, float]]:
        query_path = normalize_repository_path(pr_file.previous_filename or pr_file.filename)
        if not query_path or ".." in query_path.split("/"):
            return []
        line_scale = 1.0 + min(int(pr_file.changes or 1), 200) / 200.0
        try:
            async with semaphore:
                commits = await handle.list_repository_commits(
                    path=query_path,
                    sha=base_ref or None,
                    per_page=commits_per_file,
                )
        except (GitHubAPIError, GitHubAuthError):
            return []

        weighted: list[tuple[str, float]] = []
        for idx, commit in enumerate(commits):
            author_user = commit.author
            if author_user is None or not author_user.login:
                continue
            recency_weight = (1.0 / (1.0 + idx * 0.25)) * line_scale
            weighted.append((author_user.login.strip(), recency_weight))
        return weighted

    per_file_results = await asyncio.gather(*(_query_one_file(f) for f in sorted_files))
    for entries in per_file_results:
        for login, weight in entries:
            _add_score(login, weight)

    if not scores and workspace_root is not None:
        local_paths = [f.previous_filename or f.filename for f in sorted_files]
        noreply_logins = await asyncio.to_thread(
            _extract_local_git_noreply_logins,
            workspace_root,
            local_paths,
        )
        for idx, login in enumerate(noreply_logins):
            _add_score(login, 1.0 / (1.0 + idx * 0.2))

    ranked = sorted(
        scores.values(),
        key=lambda entry: (-entry[1], entry[2]),
    )[:max_reviewers]
    return tuple(item[0] for item in ranked)


def _pr_already_has_human_or_team_reviewer(
    pull_request: PullRequest | PullRequestSummary,
    existing_reviews: Sequence[PullRequestReview],
    *,
    pr_author_login: str,
) -> bool:
    if pull_request.requested_teams:
        return True
    for reviewer in pull_request.requested_reviewers:
        if not is_bot_reviewer_login(reviewer.login):
            return True
    author_lower = pr_author_login.strip().casefold()
    for review in existing_reviews:
        reviewer_login = review.user.login.strip()
        if not reviewer_login or is_bot_reviewer_login(reviewer_login):
            continue
        if reviewer_login.casefold() != author_lower:
            return True
    return False


async def _submit_reviewer_request_with_fallback(
    handle: AutoAssignHandleProtocol,
    pr_number: int,
    *,
    users: Sequence[str],
    teams: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    try:
        await handle.request_pull_reviewers(
            pr_number,
            reviewers=users,
            team_reviewers=teams,
        )
        return (tuple(users), tuple(teams))
    except GitHubAPIError as exc:
        # If one stale handle caused a 422 validation failure and multiple candidates exist,
        # retry individual reviewers so valid code owners are still assigned.
        if exc.status_code != 422 or (len(users) + len(teams)) <= 1:
            raise

    assigned_users: list[str] = []
    assigned_teams: list[str] = []
    for user in users:
        try:
            await handle.request_pull_reviewers(pr_number, reviewers=(user,))
            assigned_users.append(user)
        except GitHubAPIError as exc:
            if exc.status_code != 422:
                raise
    for team in teams:
        try:
            await handle.request_pull_reviewers(pr_number, team_reviewers=(team,))
            assigned_teams.append(team)
        except GitHubAPIError as exc:
            if exc.status_code != 422:
                raise
    return (tuple(assigned_users), tuple(assigned_teams))


async def maybe_auto_assign_reviewers(
    settings: Settings,
    *,
    handle: AutoAssignHandleProtocol,
    pr_number: int,
    pull_request: PullRequest | PullRequestSummary | None = None,
    event_kind: str = "pull_request_opened",
    pr_action: str | None = None,
    workspace_root: Path | None = None,
    max_reviewers: int = DEFAULT_MAX_AUTO_ASSIGN_REVIEWERS,
) -> AutoAssignResult:
    """Assign ``CODEOWNERS`` or commit-history reviewers if ``pr_number`` was opened with none."""
    if not settings.review.auto_assign_reviewer:
        return AutoAssignResult(status="disabled")

    if event_kind != "pull_request_opened" or pr_action not in {
        None,
        "opened",
        "ready_for_review",
    }:
        return AutoAssignResult(status="not_opened_event")

    try:
        canonical_pr = await handle.get_pull_request(pr_number)
    except (GitHubAPIError, GitHubAuthError) as exc:
        _log.warning(
            "auto_assign.pr_fetch_failed", repo=handle.full_name, pr=pr_number, error=str(exc)
        )
        return AutoAssignResult(status="api_error", detail=str(exc))

    # Preserve transient fork metadata if incoming webhook summary carried `head.repo`
    if (is_cross_repo_pull_request(pull_request) or is_cross_repo_pull_request(canonical_pr)) and (
        not settings.review.review_cross_repo_prs
    ):
        return AutoAssignResult(status="cross_repo_pr_disabled")

    filter_decision = evaluate_pr_review_eligibility(
        canonical_pr,
        settings.review.model_copy(
            update={
                "correctness_invocation": "automatic",
                "max_automatic_reviews_per_pr": None,
            }
        ),
        trigger="ready_for_review" if pr_action == "ready_for_review" else "automatic",
    )
    if not filter_decision.correctness_eligible:
        reason = filter_decision.correctness_reason
        if reason == "pull_request_not_open":
            return AutoAssignResult(status="pull_request_not_open")
        if reason == "cross_repo_pr_disabled":
            return AutoAssignResult(status="cross_repo_pr_disabled")
        if reason == "draft_pull_request":
            return AutoAssignResult(status="draft_skipped")
        return AutoAssignResult(status="filtered_out", detail=reason)

    try:
        existing_reviews, changed_files = await asyncio.gather(
            handle.list_pull_reviews(pr_number),
            handle.list_pull_files(pr_number),
        )
    except (GitHubAPIError, GitHubAuthError) as exc:
        _log.warning(
            "auto_assign.context_fetch_failed",
            repo=handle.full_name,
            pr=pr_number,
            error=str(exc),
        )
        return AutoAssignResult(status="api_error", detail=str(exc))

    pr_author = canonical_pr.user.login
    if _pr_already_has_human_or_team_reviewer(
        canonical_pr,
        existing_reviews,
        pr_author_login=pr_author,
    ):
        return AutoAssignResult(status="already_has_reviewer")

    if not changed_files:
        return AutoAssignResult(status="no_candidates", detail="no_changed_files")

    base_ref = canonical_pr.base.ref or canonical_pr.base.sha
    excluded = settings.review.skip_authors

    codeowners = await load_repository_codeowners(
        handle,
        base_ref=base_ref,
        workspace_root=workspace_root,
    )
    selected_users: tuple[str, ...] = ()
    selected_teams: tuple[str, ...] = ()
    chosen_source: AutoAssignSource = "none"
    codeowners_path = codeowners.source_path if codeowners is not None else None

    if codeowners is not None:
        codeowners = await resolve_codeowners_emails(
            codeowners,
            changed_files,
            handle=handle,
            base_ref=base_ref,
        )
        selected_users, selected_teams = select_codeowners_reviewers(
            codeowners,
            changed_files,
            pr_author_login=pr_author,
            repo_owner=handle.owner,
            excluded_logins=excluded,
            max_reviewers=max_reviewers,
        )
        if selected_users or selected_teams:
            chosen_source = "codeowners"

    if not selected_users and not selected_teams:
        history_files = [
            pr_file
            for pr_file in changed_files
            if not _is_covered_only_by_unresolved_email_owners(codeowners, pr_file)
        ]
        if not history_files and codeowners is not None:
            return AutoAssignResult(
                status="no_candidates",
                source="codeowners",
                codeowners_path=codeowners_path,
                detail="unresolved_email_owners",
            )
        selected_users = await rank_commit_history_reviewers(
            handle,
            history_files,
            base_ref=base_ref,
            pr_author_login=pr_author,
            excluded_logins=excluded,
            workspace_root=workspace_root,
            max_reviewers=max_reviewers,
        )
        if selected_users:
            chosen_source = "commit_history"

    if not selected_users and not selected_teams:
        return AutoAssignResult(
            status="no_candidates",
            codeowners_path=codeowners_path,
        )

    try:
        assigned_users, assigned_teams = await _submit_reviewer_request_with_fallback(
            handle,
            pr_number,
            users=selected_users,
            teams=selected_teams,
        )
    except (GitHubAPIError, GitHubAuthError) as exc:
        _log.warning(
            "auto_assign.request_failed",
            repo=handle.full_name,
            pr=pr_number,
            error=str(exc),
        )
        return AutoAssignResult(
            status="api_error",
            source=chosen_source,
            codeowners_path=codeowners_path,
            detail=str(exc),
        )

    if not assigned_users and not assigned_teams:
        return AutoAssignResult(
            status="no_candidates",
            source=chosen_source,
            codeowners_path=codeowners_path,
            detail="all_candidates_rejected_by_github",
        )

    _log.info(
        "auto_assign.assigned",
        repo=handle.full_name,
        pr=pr_number,
        source=chosen_source,
        users=list(assigned_users),
        teams=list(assigned_teams),
    )
    return AutoAssignResult(
        status="assigned",
        source=chosen_source,
        assigned_users=assigned_users,
        assigned_teams=assigned_teams,
        codeowners_path=codeowners_path,
    )


__all__ = [
    "CODEOWNERS_CANDIDATE_PATHS",
    "DEFAULT_MAX_AUTO_ASSIGN_REVIEWERS",
    "MAX_CODEOWNERS_BYTES",
    "AutoAssignHandleProtocol",
    "AutoAssignResult",
    "AutoAssignSource",
    "AutoAssignStatus",
    "CodeOwnerTarget",
    "CodeOwnersFile",
    "CodeOwnersRule",
    "discover_local_codeowners",
    "is_bot_reviewer_login",
    "is_eligible_human_reviewer",
    "load_repository_codeowners",
    "maybe_auto_assign_reviewers",
    "parse_codeowners",
    "rank_commit_history_reviewers",
    "resolve_codeowners_emails",
    "select_codeowners_reviewers",
]
