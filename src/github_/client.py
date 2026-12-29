"""Async GitHub REST client.

This is the only place in the codebase that talks to ``api.github.com``. Every
other module asks the client for typed objects. Retry behavior, timeout
defaults, and authentication all live here so they cannot drift across
consumers.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter, ValidationError
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from cli.logging import get_logger
from configs.settings import Settings
from github_.models import (
    Branch,
    CheckRun,
    CheckRunAction,
    CheckRunAnnotation,
    CheckRunConclusion,
    CheckRunOutput,
    CheckRunStatus,
    CombinedCommitStatus,
    CommentReaction,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestCommit,
    PullRequestFile,
    PullRequestMergeMethod,
    PullRequestMergeResult,
    PullRequestReview,
    PullRequestReviewComment,
    PullRequestReviewThread,
    PullRequestState,
    PullRequestSummary,
    Repository,
    RepositoryDirectoryEntry,
    RepositoryFileContent,
    Review,
    ReviewComment,
    ReviewEvent,
    ReviewThreadCommentSummary,
)

if TYPE_CHECKING:
    from github_.app_auth import GitHubAppInstallationAuth
    from github_.manifest import GitHubAppCredentialsStore

_log = get_logger(__name__)

DEFAULT_BASE_URL = "https://api.github.com"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 4
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_BASE64_ASCII_WHITESPACE = str.maketrans("", "", " \t\r\n")
_GIT_FORBIDDEN_REF_CHARS = frozenset({" ", "~", "^", ":", "?", "*", "[", "\\"})


def validate_git_branch_name(branch: str) -> str:
    """Validate ``branch`` against ``git-check-ref-format`` rules and return stripped ref."""
    cleaned = branch.strip()
    if not cleaned or len(cleaned) > 240:
        raise ValueError("git branch name must be between 1 and 240 characters")
    if cleaned.startswith("refs/"):
        raise ValueError("git branch name must not include a 'refs/' prefix")
    if (
        cleaned == "@"
        or cleaned.startswith(("-", "/", "."))
        or cleaned.endswith(("/", ".", ".lock"))
        or ".." in cleaned
        or "//" in cleaned
        or "@{" in cleaned
    ):
        raise ValueError(f"invalid git branch name: {branch!r}")
    for ch in cleaned:
        code = ord(ch)
        if code < 32 or code == 127 or ch in _GIT_FORBIDDEN_REF_CHARS:
            raise ValueError(f"invalid character in git branch name: {branch!r}")
    for segment in cleaned.split("/"):
        if not segment or segment.startswith(".") or segment.endswith(".lock"):
            raise ValueError(f"invalid segment in git branch name: {branch!r}")
    return cleaned


class GitHubAuthError(RuntimeError):
    """Raised when no GitHub token is configured or the token is rejected."""


class GitHubAPIError(RuntimeError):
    """Raised when GitHub returns a non-retryable error response."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(f"GitHub API error {status_code}: {message}")


class GitHubFileTooLargeError(GitHubAPIError):
    """Raised when a repository file exceeds the caller's ``max_bytes`` limit."""

    exceeded_max_bytes = True

    def __init__(self, *, actual_size: int, max_bytes: int) -> None:
        self.actual_size = actual_size
        self.max_bytes = max_bytes
        super().__init__(422, "repository file exceeds AST source limit")


class GitHubContentNotBase64Error(GitHubAPIError):
    """Raised when GitHub omits base64 file content (e.g. files larger than 1 MiB)."""

    def __init__(self, *, actual_size: int) -> None:
        self.actual_size = actual_size
        super().__init__(422, "repository file content is not base64 encoded")


class RawSizedText(str):
    """Decoded UTF-8 file text preserving its exact pre-decode raw byte length."""

    raw_size_bytes: int

    def __new__(cls, text: str, *, raw_size_bytes: int) -> Self:
        instance = super().__new__(cls, text)
        instance.raw_size_bytes = raw_size_bytes
        return instance


class _RetryableStatus(Exception):
    """Internal sentinel used to drive tenacity retries on retryable status codes."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"retryable status {status_code}")


_PR_SUMMARIES = TypeAdapter(list[PullRequestSummary])
_PR_FILES = TypeAdapter(list[PullRequestFile])
_PR_COMMITS = TypeAdapter(list[PullRequestCommit])
_BRANCHES = TypeAdapter(list[Branch])
_PR_REVIEWS = TypeAdapter(list[PullRequestReview])
_PR_REVIEW_COMMENTS = TypeAdapter(list[PullRequestReviewComment])
_ISSUE_COMMENTS = TypeAdapter(list[IssueComment])
_LABELS = TypeAdapter(list[Label])
_DIRECTORY_ENTRIES = TypeAdapter(list[RepositoryDirectoryEntry])
_ISSUES = TypeAdapter(list[Issue])
_CHECK_RUNS = TypeAdapter(list[CheckRun])
_COMMENT_REACTIONS = TypeAdapter(list[CommentReaction])
_CHECK_RUN_ANNOTATIONS = TypeAdapter(list[CheckRunAnnotation])


class GitHubClient:
    """Small async client over the GitHub REST API.

    Construct with :meth:`from_settings` so token resolution stays consistent
    with the rest of the codebase. The instance is an async context manager.
    """

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: httpx.AsyncBaseTransport | None = None,
        token_refresher: Callable[[bool], Awaitable[str]] | None = None,
    ) -> None:
        if not token:
            raise GitHubAuthError("a GitHub token is required")
        self._max_retries = max_retries
        self._token_refresher = token_refresher
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout_seconds,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "openrabbit",
            },
        )

    @classmethod
    async def from_app_installation(
        cls,
        installation_id: int,
        auth: GitHubAppInstallationAuth,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> GitHubClient:
        """Build a client authenticated with a cached GitHub App installation token."""
        token = await auth.get_token_string(installation_id)

        async def _refresh(force: bool) -> str:
            return await auth.get_token_string(installation_id, force_refresh=force)

        return cls(
            token=token,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            transport=transport,
            token_refresher=_refresh,
        )

    @classmethod
    async def resolve_from_settings(
        cls,
        settings: Settings,
        *,
        installation_id: int | None = None,
        env: Mapping[str, str] | None = None,
        credentials_store: GitHubAppCredentialsStore | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> GitHubClient:
        """Resolve either a GitHub App installation client or legacy PAT client."""
        from github_.app_auth import GitHubAppConfigError, GitHubAppInstallationAuth

        target_installation = installation_id or settings.github.installation_id
        if target_installation is not None:
            try:
                auth = GitHubAppInstallationAuth.from_settings(
                    settings,
                    env=env,
                    credentials_store=credentials_store,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    transport=transport,
                )
            except GitHubAppConfigError:
                if installation_id is not None:
                    raise
            else:
                return await cls.from_app_installation(
                    target_installation,
                    auth,
                    base_url=base_url,
                    timeout_seconds=timeout_seconds,
                    max_retries=max_retries,
                    transport=transport,
                )

        return cls.from_settings(
            settings,
            env=env,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            transport=transport,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        env: Mapping[str, str] | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> GitHubClient:
        """Build a client using the token resolution rules from :class:`Settings`."""
        env_map = dict(env) if env is not None else None
        token = settings.resolved_github_token(env=env_map)
        if not token:
            raise GitHubAuthError(
                "no GitHub token found. Set GITHUB_TOKEN, OPENRABBIT_GITHUB__TOKEN, "
                "or the token_env named in .openrabbit/config.yml. On Windows, "
                "OpenRabbit also checks the persistent User/Machine environment; "
                "restart the terminal after setx if needed."
            )
        return cls(
            token=token,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # -------- High-level API --------

    async def get_repository(self, owner: str, repo: str) -> Repository:
        data = await self._get(f"/repos/{owner}/{repo}")
        return Repository.model_validate(data)

    async def get_file_text(
        self,
        owner: str,
        repo: str,
        path: str,
        ref: str,
        *,
        max_bytes: int,
    ) -> str:
        """Load bounded UTF-8 repository content at an exact Git reference."""
        encoded_path = quote(path, safe="/")
        data = await self._get(
            f"/repos/{owner}/{repo}/contents/{encoded_path}",
            params={"ref": ref},
        )
        try:
            item = RepositoryFileContent.model_validate(data)
        except ValidationError:
            raise GitHubAPIError(422, "repository file content payload is invalid") from None
        if item.type != "file":
            raise GitHubAPIError(422, "repository content is not a file")
        if item.size > max_bytes:
            raise GitHubFileTooLargeError(actual_size=item.size, max_bytes=max_bytes)
        if item.encoding != "base64" or item.content is None:
            raise GitHubContentNotBase64Error(actual_size=item.size)
        try:
            decoded = base64.b64decode(
                item.content.translate(_BASE64_ASCII_WHITESPACE),
                validate=True,
            )
        except (ValueError, binascii.Error) as exc:
            raise GitHubAPIError(422, "repository file content is invalid base64") from exc
        if len(decoded) > max_bytes:
            raise GitHubFileTooLargeError(actual_size=len(decoded), max_bytes=max_bytes)
        return RawSizedText(
            decoded.decode("utf-8", errors="replace"),
            raw_size_bytes=len(decoded),
        )

    async def list_directory_contents(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
    ) -> list[RepositoryDirectoryEntry]:
        """List direct entries inside a repository directory at an optional Git ref."""
        cleaned = path.strip().strip("/")
        encoded_path = quote(cleaned, safe="/")
        endpoint = (
            f"/repos/{owner}/{repo}/contents/{encoded_path}"
            if encoded_path
            else f"/repos/{owner}/{repo}/contents"
        )
        params = {"ref": ref} if ref else None
        data = await self._get(endpoint, params=params)
        if not isinstance(data, list):
            raise GitHubAPIError(422, "repository content is not a directory")
        try:
            return _DIRECTORY_ENTRIES.validate_python(data)
        except ValidationError:
            raise GitHubAPIError(422, "repository directory content payload is invalid") from None

    async def list_branches(
        self,
        owner: str,
        repo: str,
        *,
        per_page: int = 100,
    ) -> list[Branch]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/branches",
            params={"per_page": per_page},
        )
        return _BRANCHES.validate_python(pages)

    async def list_labels(
        self,
        owner: str,
        repo: str,
        *,
        per_page: int = 100,
    ) -> list[Label]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/labels",
            params={"per_page": per_page},
        )
        return _LABELS.validate_python(pages)

    async def add_issue_labels(
        self,
        owner: str,
        repo: str,
        number: int,
        labels: list[str],
    ) -> list[Label]:
        data = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/labels",
            json={"labels": labels},
        )
        return _LABELS.validate_python(data)

    async def list_pull_requests(
        self,
        owner: str,
        repo: str,
        *,
        state: PullRequestState = "open",
        per_page: int = 100,
        max_items: int | None = None,
    ) -> list[PullRequestSummary]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/pulls",
            params={"state": state, "per_page": per_page},
            max_items=max_items,
        )
        return _PR_SUMMARIES.validate_python(pages)

    async def get_pull_request(self, owner: str, repo: str, number: int) -> PullRequest:
        data = await self._get(f"/repos/{owner}/{repo}/pulls/{number}")
        return PullRequest.model_validate(data)

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str = "",
        draft: bool = False,
    ) -> PullRequest:
        """Open a new pull request merging ``head`` into ``base`` on ``owner/repo``."""
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("create_pull_request requires a non-empty title")
        clean_head = validate_git_branch_name(head)
        clean_base = validate_git_branch_name(base)
        if clean_head == clean_base:
            raise ValueError("create_pull_request head and base branches must differ")
        payload: dict[str, Any] = {
            "title": clean_title,
            "head": clean_head,
            "base": clean_base,
            "body": body,
            "draft": draft,
        }
        try:
            data = await self._request(
                "POST",
                f"/repos/{owner}/{repo}/pulls",
                json=payload,
            )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "create pull request unavailable") from exc
        return PullRequest.model_validate(data)

    async def merge_pull_request(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        commit_title: str | None = None,
        commit_message: str | None = None,
        sha: str | None = None,
        merge_method: PullRequestMergeMethod = "squash",
    ) -> PullRequestMergeResult:
        """Merge an open pull request via GitHub's REST merge endpoint."""
        if number < 1:
            raise ValueError("pull request number must be a positive integer")
        payload: dict[str, Any] = {"merge_method": merge_method}
        if commit_title is not None and commit_title.strip():
            payload["commit_title"] = commit_title.strip()
        if commit_message is not None:
            payload["commit_message"] = commit_message
        if sha is not None and sha.strip():
            payload["sha"] = sha.strip()
        try:
            data = await self._request(
                "PUT",
                f"/repos/{owner}/{repo}/pulls/{number}/merge",
                json=payload,
            )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "merge pull request unavailable") from exc
        return PullRequestMergeResult.model_validate(data)

    async def get_collaborator_permission(
        self,
        owner: str,
        repo: str,
        username: str,
    ) -> str:
        """Return ``username``'s repository permission level (``admin``/``maintain``/``write``/...)."""
        cleaned = username.strip().lstrip("@")
        if not cleaned or "/" in cleaned:
            raise ValueError("username must be a valid GitHub handle")
        encoded_user = quote(cleaned, safe="")
        try:
            data = await self._get(f"/repos/{owner}/{repo}/collaborators/{encoded_user}/permission")
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "collaborator permission unavailable") from exc
        if not isinstance(data, dict):
            raise GitHubAPIError(422, "expected collaborator permission object")
        return str(data.get("permission") or "none").strip().lower()

    async def get_combined_commit_status(
        self,
        owner: str,
        repo: str,
        ref: str,
    ) -> CombinedCommitStatus:
        """Fetch combined commit status contexts for ``ref``."""
        clean_ref = ref.strip()
        if not clean_ref:
            raise ValueError("ref must be non-empty")
        encoded_ref = quote(clean_ref, safe="")
        try:
            data = await self._get(f"/repos/{owner}/{repo}/commits/{encoded_ref}/status")
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "combined commit status unavailable") from exc
        return CombinedCommitStatus.model_validate(data)

    async def commit_files_to_branch(
        self,
        owner: str,
        repo: str,
        *,
        branch: str,
        base_commit_sha: str,
        files: Mapping[str, str],
        message: str,
        force_update_openrabbit_branch: bool = False,
    ) -> str:
        """Create an atomic Git commit from ``base_commit_sha`` and point ``branch`` at it."""
        clean_branch = validate_git_branch_name(branch)
        clean_base_sha = base_commit_sha.strip()
        if len(clean_base_sha) != 40 or any(
            ch not in "0123456789abcdefABCDEF" for ch in clean_base_sha
        ):
            raise ValueError(
                f"base_commit_sha must be a 40-hex commit SHA, got {base_commit_sha!r}"
            )
        clean_message = message.strip()
        if not clean_message:
            raise ValueError("commit message must not be empty")
        if not files:
            raise ValueError("commit_files_to_branch requires at least one file")
        if force_update_openrabbit_branch and not clean_branch.startswith("openrabbit/"):
            raise ValueError("force branch update is restricted to openrabbit/* branches")

        validated_files: list[tuple[str, str]] = []
        for raw_path, content in files.items():
            norm = "/".join(seg for seg in raw_path.replace("\\", "/").strip().split("/") if seg)
            parts = norm.split("/") if norm else []
            if (
                not parts
                or ":" in norm
                or "\x00" in norm
                or any(part in {".", ".."} or part.casefold() == ".git" for part in parts)
                or (
                    len(parts) >= 2
                    and parts[0].casefold() == ".github"
                    and parts[1].casefold() == "workflows"
                )
            ):
                raise ValueError(f"unsafe commit file path rejected: {raw_path!r}")
            validated_files.append((norm, content))

        try:
            base_commit_data = await self._get(
                f"/repos/{owner}/{repo}/git/commits/{clean_base_sha}"
            )
            tree_obj = base_commit_data.get("tree") if isinstance(base_commit_data, dict) else None
            base_tree_sha = tree_obj.get("sha") if isinstance(tree_obj, dict) else None
            if not isinstance(base_tree_sha, str) or not base_tree_sha.strip():
                raise GitHubAPIError(422, "expected base git commit tree sha")

            base_tree = base_tree_sha.strip()
            existing_modes = await self._resolve_existing_tree_modes(
                owner,
                repo,
                base_tree_sha=base_tree,
                paths=[rel_path for rel_path, _ in validated_files],
            )

            tree_entries: list[dict[str, str]] = []
            for rel_path, content in validated_files:
                existing_mode = existing_modes.get(rel_path)
                if existing_mode is None:
                    file_mode = "100644"
                elif existing_mode in {"100644", "100755"}:
                    file_mode = existing_mode
                else:
                    raise GitHubAPIError(
                        422,
                        f"cannot overwrite non-regular git entry ({existing_mode}) at {rel_path!r}",
                    )
                encoded_blob = base64.b64encode(content.encode("utf-8")).decode("ascii")
                blob_data = await self._request(
                    "POST",
                    f"/repos/{owner}/{repo}/git/blobs",
                    json={"content": encoded_blob, "encoding": "base64"},
                )
                blob_sha = blob_data.get("sha") if isinstance(blob_data, dict) else None
                if not isinstance(blob_sha, str) or not blob_sha.strip():
                    raise GitHubAPIError(422, "expected created git blob sha")
                tree_entries.append(
                    {
                        "path": rel_path,
                        "mode": file_mode,
                        "type": "blob",
                        "sha": blob_sha.strip(),
                    }
                )

            created_tree = await self._request(
                "POST",
                f"/repos/{owner}/{repo}/git/trees",
                json={"base_tree": base_tree, "tree": tree_entries},
            )
            new_tree_sha = created_tree.get("sha") if isinstance(created_tree, dict) else None
            if not isinstance(new_tree_sha, str) or not new_tree_sha.strip():
                raise GitHubAPIError(422, "expected created git tree sha")

            created_commit = await self._request(
                "POST",
                f"/repos/{owner}/{repo}/git/commits",
                json={
                    "message": clean_message,
                    "tree": new_tree_sha.strip(),
                    "parents": [clean_base_sha],
                },
            )
            new_commit_sha = created_commit.get("sha") if isinstance(created_commit, dict) else None
            if not isinstance(new_commit_sha, str) or not new_commit_sha.strip():
                raise GitHubAPIError(422, "expected created git commit sha")
            commit_sha = new_commit_sha.strip()

            try:
                await self._request(
                    "POST",
                    f"/repos/{owner}/{repo}/git/refs",
                    json={"ref": f"refs/heads/{clean_branch}", "sha": commit_sha},
                )
            except GitHubAPIError as exc:
                if exc.status_code != 422 or not force_update_openrabbit_branch:
                    raise
                encoded_branch = quote(clean_branch, safe="/")
                await self._request(
                    "PATCH",
                    f"/repos/{owner}/{repo}/git/refs/heads/{encoded_branch}",
                    json={"sha": commit_sha, "force": True},
                )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "git commit push unavailable") from exc

        return commit_sha

    async def _resolve_existing_tree_modes(
        self,
        owner: str,
        repo: str,
        *,
        base_tree_sha: str,
        paths: Sequence[str],
    ) -> dict[str, str]:
        """Look up existing Git tree modes (e.g. ``100755``) for ``paths`` under ``base_tree_sha``."""
        wanted = set(paths)
        if not wanted:
            return {}
        try:
            tree_data = await self._get(
                f"/repos/{owner}/{repo}/git/trees/{base_tree_sha}",
                params={"recursive": "1"},
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                return {}
            raise

        modes: dict[str, str] = {}
        raw_entries = tree_data.get("tree") if isinstance(tree_data, dict) else None
        if isinstance(raw_entries, list):
            for entry in raw_entries:
                if not isinstance(entry, dict):
                    continue
                e_path = entry.get("path")
                e_mode = entry.get("mode")
                if isinstance(e_path, str) and e_path in wanted and isinstance(e_mode, str):
                    modes[e_path] = e_mode.strip()

        truncated = bool(tree_data.get("truncated")) if isinstance(tree_data, dict) else False
        if truncated:
            for rel_path in paths:
                if rel_path in modes:
                    continue
                walked_mode = await self._lookup_single_tree_path_mode(
                    owner,
                    repo,
                    root_tree_sha=base_tree_sha,
                    rel_path=rel_path,
                )
                if walked_mode is not None:
                    modes[rel_path] = walked_mode
        return modes

    async def _lookup_single_tree_path_mode(
        self,
        owner: str,
        repo: str,
        *,
        root_tree_sha: str,
        rel_path: str,
    ) -> str | None:
        segments = [seg for seg in rel_path.split("/") if seg]
        cur_sha = root_tree_sha
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            tree_data = await self._get(f"/repos/{owner}/{repo}/git/trees/{cur_sha}")
            raw_entries = tree_data.get("tree") if isinstance(tree_data, dict) else None
            if not isinstance(raw_entries, list):
                return None
            matched_entry: dict[str, Any] | None = None
            for entry in raw_entries:
                if isinstance(entry, dict) and entry.get("path") == seg:
                    matched_entry = entry
                    break
            if matched_entry is None:
                return None
            if is_last:
                mode = matched_entry.get("mode")
                return mode.strip() if isinstance(mode, str) else None
            if matched_entry.get("type") != "tree":
                return None
            next_sha = matched_entry.get("sha")
            if not isinstance(next_sha, str) or not next_sha.strip():
                return None
            cur_sha = next_sha.strip()
        return None

    async def delete_branch_ref(self, owner: str, repo: str, branch: str) -> None:
        """Delete an ``openrabbit/*`` branch reference after a Fix PR is merged."""
        clean_branch = validate_git_branch_name(branch)
        if not clean_branch.startswith("openrabbit/"):
            raise ValueError("delete_branch_ref is restricted to openrabbit/* branches")
        encoded_branch = quote(clean_branch, safe="/")
        try:
            await self._request_raw(
                "DELETE",
                f"/repos/{owner}/{repo}/git/refs/heads/{encoded_branch}",
            )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "delete branch ref unavailable") from exc

    async def update_pull_request(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
    ) -> PullRequest:
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        if not payload:
            raise ValueError("update_pull_request requires at least title or body")
        data = await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/pulls/{number}",
            json=payload,
        )
        return PullRequest.model_validate(data)

    async def get_issue(self, owner: str, repo: str, number: int) -> Issue:
        data = await self._get(f"/repos/{owner}/{repo}/issues/{number}")
        return Issue.model_validate(data)

    async def search_issues(
        self,
        owner: str,
        repo: str,
        query: str,
        *,
        per_page: int = 20,
    ) -> list[Issue]:
        q = f"repo:{owner}/{repo} is:issue {query}".strip()
        try:
            data = await self._get(
                "/search/issues",
                params={"q": q, "per_page": per_page},
            )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "issue search unavailable") from exc
        items = data.get("items", []) if isinstance(data, dict) else []
        if not isinstance(items, list):
            raise GitHubAPIError(422, "expected issue search items array")
        return _ISSUES.validate_python(items)

    async def list_pull_files(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        per_page: int = 100,
    ) -> list[PullRequestFile]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/pulls/{number}/files",
            params={"per_page": per_page},
        )
        return _PR_FILES.validate_python(pages)

    async def list_pull_commits(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        per_page: int = 100,
    ) -> list[PullRequestCommit]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/pulls/{number}/commits",
            params={"per_page": per_page},
        )
        return _PR_COMMITS.validate_python(pages)

    async def search_user_login_by_email(self, email: str) -> str | None:
        """Resolve an email address to a unique GitHub username via ``/search/users``."""
        clean_email = email.strip()
        if not clean_email or any(ch in clean_email for ch in (" ", "\t", "\r", "\n", '"')):
            return None
        try:
            data = await self._get(
                "/search/users",
                params={"q": f"{clean_email} in:email", "per_page": 2},
            )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "user search unavailable") from exc
        items = data.get("items", []) if isinstance(data, dict) else []
        if not isinstance(items, list):
            raise GitHubAPIError(422, "expected user search items array")
        logins: list[str] = []
        seen: set[str] = set()
        for raw_item in items:
            if not isinstance(raw_item, dict):
                continue
            raw_login = raw_item.get("login")
            if isinstance(raw_login, str) and raw_login.strip():
                login = raw_login.strip()
                key = login.casefold()
                if key not in seen:
                    seen.add(key)
                    logins.append(login)
        return logins[0] if len(logins) == 1 else None

    async def list_repository_commits(
        self,
        owner: str,
        repo: str,
        *,
        path: str | None = None,
        sha: str | None = None,
        per_page: int = 30,
    ) -> list[PullRequestCommit]:
        """Fetch a single bounded page of commits on ``owner/repo`` (optionally scoped to ``path``)."""
        params: dict[str, Any] = {"per_page": max(1, min(100, per_page))}
        if path and path.strip():
            params["path"] = path.strip().lstrip("/")
        if sha and sha.strip():
            params["sha"] = sha.strip()
        try:
            data = await self._get(f"/repos/{owner}/{repo}/commits", params=params)
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "repository commits unavailable") from exc
        if not isinstance(data, list):
            raise GitHubAPIError(422, "expected repository commits array")
        return _PR_COMMITS.validate_python(data)

    async def request_pull_reviewers(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        reviewers: Sequence[str] = (),
        team_reviewers: Sequence[str] = (),
    ) -> PullRequest:
        """Request human and/or team reviewers on a pull request."""
        if number < 1:
            raise ValueError("pull request number must be a positive integer")
        clean_users = list(
            dict.fromkeys(
                item.strip().lstrip("@") for item in reviewers if item.strip().lstrip("@")
            )
        )
        clean_teams = list(
            dict.fromkeys(
                item.strip().lstrip("@") for item in team_reviewers if item.strip().lstrip("@")
            )
        )
        if not clean_users and not clean_teams:
            raise ValueError("request_pull_reviewers requires at least one user or team reviewer")
        payload: dict[str, Any] = {}
        if clean_users:
            payload["reviewers"] = clean_users
        if clean_teams:
            payload["team_reviewers"] = clean_teams
        try:
            data = await self._request(
                "POST",
                f"/repos/{owner}/{repo}/pulls/{number}/requested_reviewers",
                json=payload,
            )
        except _RetryableStatus as exc:
            raise GitHubAPIError(exc.status_code, "request pull reviewers unavailable") from exc
        return PullRequest.model_validate(data)

    async def list_pull_reviews(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        per_page: int = 100,
    ) -> list[PullRequestReview]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/pulls/{number}/reviews",
            params={"per_page": per_page},
        )
        return _PR_REVIEWS.validate_python(pages)

    async def list_pull_review_comments(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        per_page: int = 100,
    ) -> list[PullRequestReviewComment]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/pulls/{number}/comments",
            params={"per_page": per_page},
        )
        return _PR_REVIEW_COMMENTS.validate_python(pages)

    async def get_pull_review_comment(
        self,
        owner: str,
        repo: str,
        comment_id: int,
    ) -> PullRequestReviewComment:
        if comment_id < 1:
            raise ValueError("comment_id must be a positive integer")
        data = await self._get(f"/repos/{owner}/{repo}/pulls/comments/{comment_id}")
        return PullRequestReviewComment.model_validate(data)

    async def create_pull_review_comment_reply(
        self,
        owner: str,
        repo: str,
        number: int,
        comment_id: int,
        *,
        body: str,
    ) -> PullRequestReviewComment:
        if comment_id < 1:
            raise ValueError("comment_id must be a positive integer")
        if not body or not body.strip():
            raise ValueError("reply body must not be empty")
        data = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{number}/comments/{comment_id}/replies",
            json={"body": body},
        )
        return PullRequestReviewComment.model_validate(data)

    async def list_pull_review_threads(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        per_page: int = 100,
        max_pages: int = 20,
    ) -> list[PullRequestReviewThread]:
        """Query GitHub GraphQL for PR review threads and their ``isResolved`` state."""
        query = """
        query($owner: String!, $repo: String!, $number: Int!, $perPage: Int!, $cursor: String) {
          repository(owner: $owner, name: $repo) {
            pullRequest(number: $number) {
              reviewThreads(first: $perPage, after: $cursor) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  id
                  isResolved
                  isOutdated
                  path
                  line
                  comments(first: 20) {
                    nodes {
                      databaseId
                      body
                      author {
                        login
                      }
                    }
                  }
                }
              }
            }
          }
        }
        """
        base = str(self._client.base_url).rstrip("/")
        graphql_path = f"{base[:-7]}/api/graphql" if base.endswith("/api/v3") else "/graphql"
        page_size = max(1, min(100, per_page))
        cursor: str | None = None
        threads: list[PullRequestReviewThread] = []

        for _ in range(max(1, max_pages)):
            payload = {
                "query": query,
                "variables": {
                    "owner": owner,
                    "repo": repo,
                    "number": number,
                    "perPage": page_size,
                    "cursor": cursor,
                },
            }
            raw = await self._request("POST", graphql_path, json=payload)
            if not isinstance(raw, dict):
                raise GitHubAPIError(422, "expected GraphQL JSON object")
            errors = raw.get("errors")
            if isinstance(errors, list) and errors:
                first_msg = (
                    str(errors[0].get("message", "GraphQL error"))
                    if isinstance(errors[0], dict)
                    else "GraphQL error"
                )
                raise GitHubAPIError(422, first_msg[:300])
            repo_data = (
                (raw.get("data") or {}).get("repository")
                if isinstance(raw.get("data"), dict)
                else None
            )
            pr_data = repo_data.get("pullRequest") if isinstance(repo_data, dict) else None
            thread_conn = pr_data.get("reviewThreads") if isinstance(pr_data, dict) else None
            if not isinstance(thread_conn, dict):
                raise GitHubAPIError(404, "pull request reviewThreads unavailable")

            nodes = thread_conn.get("nodes") or []
            if isinstance(nodes, list):
                for node in nodes:
                    if not isinstance(node, dict) or not node.get("id"):
                        continue
                    comment_nodes = (
                        (node.get("comments") or {}).get("nodes")
                        if isinstance(node.get("comments"), dict)
                        else []
                    )
                    summaries: list[ReviewThreadCommentSummary] = []
                    if isinstance(comment_nodes, list):
                        for cnode in comment_nodes:
                            if not isinstance(cnode, dict):
                                continue
                            db_id = cnode.get("databaseId")
                            if not isinstance(db_id, int) or isinstance(db_id, bool) or db_id <= 0:
                                continue
                            author_obj = cnode.get("author")
                            login = (
                                str(author_obj.get("login") or "")
                                if isinstance(author_obj, dict)
                                else ""
                            )
                            summaries.append(
                                ReviewThreadCommentSummary(
                                    id=db_id,
                                    author_login=login,
                                    body=str(cnode.get("body") or ""),
                                )
                            )
                    raw_line = node.get("line")
                    threads.append(
                        PullRequestReviewThread(
                            node_id=str(node["id"]),
                            is_resolved=bool(node.get("isResolved", False)),
                            is_outdated=bool(node.get("isOutdated", False)),
                            path=str(node["path"]) if isinstance(node.get("path"), str) else None,
                            line=(
                                raw_line
                                if isinstance(raw_line, int)
                                and not isinstance(raw_line, bool)
                                and raw_line > 0
                                else None
                            ),
                            comments=summaries,
                        )
                    )

            page_info = thread_conn.get("pageInfo")
            if isinstance(page_info, dict) and page_info.get("hasNextPage") is True:
                end_cursor = page_info.get("endCursor")
                if not isinstance(end_cursor, str) or not end_cursor:
                    raise GitHubAPIError(422, "GraphQL reviewThreads pagination cursor missing")
                cursor = end_cursor
            else:
                break
        else:
            raise GitHubAPIError(422, "pull request reviewThreads exceeded pagination limit")

        return threads

    async def list_issue_comments(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        per_page: int = 100,
    ) -> list[IssueComment]:
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            params={"per_page": per_page},
        )
        return _ISSUE_COMMENTS.validate_python(pages)

    async def list_pull_review_comment_reactions(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        *,
        per_page: int = 100,
    ) -> list[CommentReaction]:
        if comment_id < 1:
            raise ValueError("comment_id must be a positive integer")
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/pulls/comments/{comment_id}/reactions",
            params={"per_page": per_page},
        )
        return _COMMENT_REACTIONS.validate_python(pages)

    async def list_issue_comment_reactions(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        *,
        per_page: int = 100,
    ) -> list[CommentReaction]:
        if comment_id < 1:
            raise ValueError("comment_id must be a positive integer")
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/issues/comments/{comment_id}/reactions",
            params={"per_page": per_page},
        )
        return _COMMENT_REACTIONS.validate_python(pages)

    async def create_review(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        body: str,
        event: ReviewEvent,
        comments: list[ReviewComment] | None = None,
        commit_id: str | None = None,
    ) -> Review:
        payload: dict[str, Any] = {"body": body, "event": event}
        if comments:
            payload["comments"] = [c.model_dump(exclude_none=True) for c in comments]
        if commit_id:
            payload["commit_id"] = commit_id
        data = await self._request(
            "POST", f"/repos/{owner}/{repo}/pulls/{number}/reviews", json=payload
        )
        return Review.model_validate(data)

    async def create_issue_comment(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        body: str,
    ) -> IssueComment:
        data = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            json={"body": body},
        )
        return IssueComment.model_validate(data)

    async def update_issue_comment(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        *,
        body: str,
    ) -> IssueComment:
        data = await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/issues/comments/{comment_id}",
            json={"body": body},
        )
        return IssueComment.model_validate(data)

    async def create_check_run(
        self,
        owner: str,
        repo: str,
        *,
        name: str,
        head_sha: str,
        status: CheckRunStatus = "in_progress",
        conclusion: CheckRunConclusion | None = None,
        details_url: str | None = None,
        external_id: str | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
        output: CheckRunOutput | None = None,
        actions: list[CheckRunAction] | None = None,
    ) -> CheckRun:
        if status == "completed" and conclusion is None:
            raise ValueError("conclusion is required when check run status is 'completed'")
        if status != "completed" and conclusion is not None:
            raise ValueError("conclusion may only be provided when status is 'completed'")
        if output is not None and len(output.annotations) > 50:
            raise ValueError("GitHub Check Runs API accepts at most 50 annotations per request")

        payload: dict[str, Any] = {
            "name": name,
            "head_sha": head_sha,
            "status": status,
        }
        if conclusion is not None:
            payload["conclusion"] = conclusion
        if details_url is not None:
            payload["details_url"] = details_url
        if external_id is not None:
            payload["external_id"] = external_id
        if started_at is not None:
            payload["started_at"] = started_at
        if completed_at is not None:
            payload["completed_at"] = completed_at
        if output is not None:
            payload["output"] = output.model_dump(exclude_none=True)
        if actions:
            payload["actions"] = [a.model_dump(exclude_none=True) for a in actions[:3]]

        data = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/check-runs",
            json=payload,
        )
        return CheckRun.model_validate(data)

    async def update_check_run(
        self,
        owner: str,
        repo: str,
        check_run_id: int,
        *,
        name: str | None = None,
        status: CheckRunStatus | None = None,
        conclusion: CheckRunConclusion | None = None,
        details_url: str | None = None,
        external_id: str | None = None,
        completed_at: str | None = None,
        output: CheckRunOutput | None = None,
        actions: list[CheckRunAction] | None = None,
    ) -> CheckRun:
        if status == "completed" and conclusion is None:
            raise ValueError("conclusion is required when check run status is 'completed'")
        if status is not None and status != "completed" and conclusion is not None:
            raise ValueError("conclusion may only be provided when status is 'completed'")
        if output is not None and len(output.annotations) > 50:
            raise ValueError("GitHub Check Runs API accepts at most 50 annotations per request")

        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if status is not None:
            payload["status"] = status
        if conclusion is not None:
            payload["conclusion"] = conclusion
        if details_url is not None:
            payload["details_url"] = details_url
        if external_id is not None:
            payload["external_id"] = external_id
        if completed_at is not None:
            payload["completed_at"] = completed_at
        if output is not None:
            payload["output"] = output.model_dump(exclude_none=True)
        if actions is not None:
            payload["actions"] = [a.model_dump(exclude_none=True) for a in actions[:3]]

        data = await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/check-runs/{check_run_id}",
            json=payload,
        )
        return CheckRun.model_validate(data)

    async def list_check_runs_for_ref(
        self,
        owner: str,
        repo: str,
        ref: str,
        *,
        check_name: str | None = None,
        per_page: int = 100,
    ) -> list[CheckRun]:
        encoded_ref = quote(ref, safe="")
        params: dict[str, Any] = {"per_page": per_page}
        if check_name is not None:
            params["check_name"] = check_name

        collected: list[Any] = []
        next_path: str | None = f"/repos/{owner}/{repo}/commits/{encoded_ref}/check-runs"
        next_params: Mapping[str, Any] | None = params
        while next_path is not None:
            response = await self._request_raw("GET", next_path, params=next_params)
            body = response.json()
            if not isinstance(body, dict) or not isinstance(body.get("check_runs"), list):
                raise GitHubAPIError(response.status_code, "expected check_runs object")
            collected.extend(body["check_runs"])
            next_url = _next_link(response.headers.get("Link", ""))
            if next_url is None:
                next_path = None
            else:
                next_path = next_url
                next_params = None
        return _CHECK_RUNS.validate_python(collected)

    async def list_check_run_annotations(
        self,
        owner: str,
        repo: str,
        check_run_id: int,
        *,
        per_page: int = 50,
    ) -> list[CheckRunAnnotation]:
        """Fetch inline failure/warning annotations recorded on ``check_run_id``."""
        if check_run_id < 1:
            raise ValueError("check_run_id must be a positive integer")
        pages = await self._get_paginated(
            f"/repos/{owner}/{repo}/check-runs/{check_run_id}/annotations",
            params={"per_page": max(1, min(100, per_page))},
            max_items=100,
        )
        return _CHECK_RUN_ANNOTATIONS.validate_python(pages)

    # -------- HTTP plumbing --------

    async def _get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def _get_paginated(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        max_items: int | None = None,
    ) -> list[Any]:
        results: list[Any] = []
        next_path: str | None = path
        next_params: Mapping[str, Any] | None = params
        while next_path is not None:
            response = await self._request_raw("GET", next_path, params=next_params)
            page = response.json()
            if not isinstance(page, list):
                raise GitHubAPIError(response.status_code, "expected a JSON array")
            results.extend(page)
            if max_items is not None and len(results) >= max_items:
                return results[:max_items]
            next_url = _next_link(response.headers.get("Link", ""))
            if next_url is None:
                next_path = None
            else:
                # Subsequent pages already carry every query parameter on the URL.
                next_path = next_url
                next_params = None
        return results

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
    ) -> Any:
        response = await self._request_raw(method, path, params=params, json=json)
        return response.json()

    async def _request_raw(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
    ) -> httpx.Response:
        refreshed_on_401 = False
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
            retry=retry_if_exception_type((httpx.TransportError, _RetryableStatus)),
            reraise=True,
        ):
            with attempt:
                if self._token_refresher is not None:
                    current_token = await self._token_refresher(False)
                    self._client.headers["Authorization"] = f"Bearer {current_token}"
                response = await self._client.request(method, path, params=params, json=json)
                if (
                    response.status_code == 401
                    and self._token_refresher is not None
                    and not refreshed_on_401
                ):
                    refreshed_on_401 = True
                    fresh_token = await self._token_refresher(True)
                    self._client.headers["Authorization"] = f"Bearer {fresh_token}"
                    response = await self._client.request(method, path, params=params, json=json)
                if response.status_code in RETRY_STATUS_CODES:
                    _log.warning(
                        "github.retry",
                        status=response.status_code,
                        method=method,
                        path=path,
                    )
                    raise _RetryableStatus(response.status_code)
                if response.status_code == 401:
                    raise GitHubAuthError("GitHub rejected the configured token")
                if response.status_code >= 400:
                    raise GitHubAPIError(response.status_code, response.text[:500])
                return response
        # Unreachable: tenacity always either returns or raises above.
        raise RuntimeError("retry loop exited without a response")  # pragma: no cover


def _next_link(link_header: str) -> str | None:
    """Parse a GitHub ``Link`` header and return the ``rel="next"`` URL if any."""
    if not link_header:
        return None
    for entry in link_header.split(","):
        entry = entry.strip()
        if not entry.startswith("<"):
            continue
        url, _, rest = entry.partition(">;")
        url = url[1:]
        if 'rel="next"' in rest:
            return url
    return None
