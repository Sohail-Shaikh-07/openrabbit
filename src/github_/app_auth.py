"""GitHub App RS256 JWT signing and installation access token minting (OP-177).

Implements GitHub App authentication cleanly alongside legacy PAT mode:

1. :func:`generate_app_jwt` mints short-lived RS256 JWTs signed with the App's
   RSA private key (``iat`` backdated by 60s, total lifetime capped at 600s).
2. :func:`mint_installation_access_token` exchanges an App JWT for a scoped
   installation access token via
   ``POST /app/installations/{installation_id}/access_tokens``.
3. :class:`GitHubAppInstallationAuth` caches per-installation tokens with an
   early refresh margin and per-installation async locks so concurrent requests
   deduplicate token refreshes safely.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Self

import httpx
import jwt
from jwt import PyJWTError

from cli.logging import get_logger
from configs.settings import Settings
from github_.client import DEFAULT_BASE_URL, GitHubAuthError
from github_.manifest import GitHubAppCredentials, GitHubAppCredentialsStore

_log = get_logger(__name__)

DEFAULT_JWT_EXPIRY_SECONDS = 540
MAX_JWT_EXPIRY_SECONDS = 600
DEFAULT_JWT_CLOCK_SKEW_SECONDS = 60
DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS = 60.0
DEFAULT_MAX_CACHED_INSTALLATIONS = 256


class GitHubAppConfigError(GitHubAuthError):
    """Raised when GitHub App credentials (app_id or private key) are missing or invalid."""


class GitHubAppTokenError(GitHubAuthError):
    """Raised when exchanging a GitHub App JWT for an installation token fails."""


@dataclass(frozen=True)
class InstallationAccessToken:
    """Short-lived GitHub App installation token returned by GitHub's REST API."""

    installation_id: int
    token: str
    expires_at: datetime
    permissions: dict[str, str]
    repository_selection: str | None = None

    def __repr__(self) -> str:
        return (
            f"InstallationAccessToken(installation_id={self.installation_id!r}, "
            f"expires_at={self.expires_at.isoformat()!r}, "
            f"repository_selection={self.repository_selection!r})"
        )

    def is_valid(
        self,
        *,
        min_ttl_seconds: float = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        now: datetime | None = None,
    ) -> bool:
        """Return ``True`` when the token has at least ``min_ttl_seconds`` remaining."""
        current = now if now is not None else datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return (self.expires_at - current) >= timedelta(seconds=max(0.0, min_ttl_seconds))


def _normalize_pem(private_key_pem: str) -> str:
    cleaned = private_key_pem.strip()
    if "\\n" in cleaned and "\n" not in cleaned:
        cleaned = cleaned.replace("\\n", "\n")
    if not cleaned or "PRIVATE KEY" not in cleaned:
        raise GitHubAppConfigError("GitHub App private key PEM is missing or malformed.")
    return cleaned


def _validate_app_id(app_id: int | str) -> int | str:
    if isinstance(app_id, bool):
        raise GitHubAppConfigError("GitHub App ID must be a positive integer or client ID.")
    if isinstance(app_id, int):
        if app_id <= 0:
            raise GitHubAppConfigError("GitHub App ID must be a positive integer.")
        return app_id
    stripped = str(app_id).strip()
    if not stripped:
        raise GitHubAppConfigError("GitHub App ID must be non-empty.")
    if stripped.isdigit():
        parsed = int(stripped)
        if parsed <= 0:
            raise GitHubAppConfigError("GitHub App ID must be a positive integer.")
        return parsed
    return stripped


def _parse_github_timestamp(raw_value: Any) -> datetime:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise GitHubAppTokenError("GitHub installation token response is missing 'expires_at'.")
    normalized = raw_value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise GitHubAppTokenError(
            "GitHub installation token response has invalid 'expires_at' timestamp."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def generate_app_jwt(
    app_id: int | str,
    private_key_pem: str,
    *,
    now: int | None = None,
    expiry_seconds: int = DEFAULT_JWT_EXPIRY_SECONDS,
) -> str:
    """Create a signed RS256 JWT for authenticating as a GitHub App."""
    normalized_id = _validate_app_id(app_id)
    pem = _normalize_pem(private_key_pem)
    if expiry_seconds <= 0 or expiry_seconds > MAX_JWT_EXPIRY_SECONDS:
        raise ValueError(
            f"expiry_seconds must be between 1 and {MAX_JWT_EXPIRY_SECONDS}, got {expiry_seconds}"
        )

    current_ts = int(time.time()) if now is None else int(now)
    issued_at = current_ts - DEFAULT_JWT_CLOCK_SKEW_SECONDS
    expires_at = min(current_ts + expiry_seconds, issued_at + MAX_JWT_EXPIRY_SECONDS)
    payload: dict[str, Any] = {
        "iat": issued_at,
        "exp": expires_at,
        "iss": str(normalized_id),
    }
    try:
        token = jwt.encode(payload, pem, algorithm="RS256")
    except (PyJWTError, ValueError, TypeError) as exc:
        raise GitHubAppConfigError(
            "Failed to sign GitHub App JWT with the configured RSA private key."
        ) from exc
    return str(token)


async def mint_installation_access_token(
    app_id: int | str,
    private_key_pem: str,
    installation_id: int,
    *,
    base_url: str = DEFAULT_BASE_URL,
    repositories: Sequence[str] | None = None,
    permissions: Mapping[str, str] | None = None,
    timeout_seconds: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> InstallationAccessToken:
    """Exchange a signed GitHub App JWT for an installation access token."""
    if isinstance(installation_id, bool) or installation_id <= 0:
        raise ValueError("installation_id must be a positive integer.")

    app_jwt = generate_app_jwt(app_id, private_key_pem)
    url = f"{base_url.rstrip('/')}/app/installations/{installation_id}/access_tokens"
    headers = {
        "Authorization": f"Bearer {app_jwt}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "openrabbit",
    }

    body: dict[str, Any] = {}
    if repositories is not None:
        body["repositories"] = list(repositories)
    if permissions is not None:
        body["permissions"] = dict(permissions)

    try:
        if client is not None:
            response = await client.post(
                url,
                headers=headers,
                json=body if body else None,
            )
        else:
            async with httpx.AsyncClient(
                timeout=timeout_seconds,
                transport=transport,
            ) as temp_client:
                response = await temp_client.post(
                    url,
                    headers=headers,
                    json=body if body else None,
                )
    except httpx.HTTPError as exc:
        raise GitHubAppTokenError(
            f"Network error minting GitHub installation token for installation {installation_id}."
        ) from exc

    if response.status_code >= 400:
        raise GitHubAppTokenError(
            f"GitHub rejected installation token request for installation {installation_id} "
            f"(HTTP {response.status_code})."
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise GitHubAppTokenError(
            "GitHub returned non-JSON response for installation token request."
        ) from exc

    if not isinstance(data, dict):
        raise GitHubAppTokenError("GitHub returned unexpected installation token payload.")

    raw_token = data.get("token")
    if not isinstance(raw_token, str) or not raw_token.strip():
        raise GitHubAppTokenError("GitHub installation token response is missing 'token'.")

    expires_at = _parse_github_timestamp(data.get("expires_at"))
    raw_permissions = data.get("permissions")
    parsed_permissions: dict[str, str] = (
        {str(k): str(v) for k, v in raw_permissions.items()}
        if isinstance(raw_permissions, Mapping)
        else {}
    )
    raw_repo_selection = data.get("repository_selection")
    repo_selection = str(raw_repo_selection) if isinstance(raw_repo_selection, str) else None

    _log.info(
        "github.app_token_minted",
        installation_id=installation_id,
        expires_at=expires_at.isoformat(),
    )
    return InstallationAccessToken(
        installation_id=installation_id,
        token=raw_token,
        expires_at=expires_at,
        permissions=parsed_permissions,
        repository_selection=repo_selection,
    )


class GitHubAppInstallationAuth:
    """Async provider that mints and caches per-installation GitHub App tokens."""

    def __init__(
        self,
        app_id: int | str,
        private_key_pem: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        min_ttl_seconds: float = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        max_cached_installations: int = DEFAULT_MAX_CACHED_INSTALLATIONS,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._app_id = _validate_app_id(app_id)
        self._private_key_pem = _normalize_pem(private_key_pem)
        self._base_url = base_url.rstrip("/")
        self._min_ttl_seconds = max(0.0, min_ttl_seconds)
        self._max_cached = max(1, max_cached_installations)
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._cache: dict[int, InstallationAccessToken] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def __repr__(self) -> str:
        return (
            f"GitHubAppInstallationAuth(app_id={self._app_id!r}, "
            f"cached_installations={len(self._cache)})"
        )

    @property
    def app_id(self) -> int | str:
        return self._app_id

    @classmethod
    def from_credentials(
        cls,
        credentials: GitHubAppCredentials,
        *,
        base_url: str = DEFAULT_BASE_URL,
        min_ttl_seconds: float = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        """Create an auth provider from persisted :class:`GitHubAppCredentials`."""
        return cls(
            app_id=credentials.app_id,
            private_key_pem=credentials.pem,
            base_url=base_url,
            min_ttl_seconds=min_ttl_seconds,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )

    @classmethod
    def from_store(
        cls,
        store: GitHubAppCredentialsStore,
        *,
        base_url: str = DEFAULT_BASE_URL,
        min_ttl_seconds: float = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        """Load GitHub App credentials from disk and build an auth provider."""
        credentials = store.load()
        if credentials is None:
            raise GitHubAppConfigError(
                f"No registered GitHub App credentials found at {store.path}."
            )
        return cls.from_credentials(
            credentials,
            base_url=base_url,
            min_ttl_seconds=min_ttl_seconds,
            timeout_seconds=timeout_seconds,
            transport=transport,
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        env: Mapping[str, str] | None = None,
        credentials_store: GitHubAppCredentialsStore | None = None,
        base_url: str = DEFAULT_BASE_URL,
        min_ttl_seconds: float = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        """Resolve GitHub App auth from settings/env or persisted manifest credentials."""
        env_map = dict(env) if env is not None else None
        pem = settings.resolved_github_app_private_key(env=env_map)
        app_id = settings.github.app_id

        if app_id is not None and pem is not None:
            return cls(
                app_id=app_id,
                private_key_pem=pem,
                base_url=base_url,
                min_ttl_seconds=min_ttl_seconds,
                timeout_seconds=timeout_seconds,
                transport=transport,
            )

        store = credentials_store or GitHubAppCredentialsStore(
            settings.resolved_workspace_root() / ".openrabbit" / "github_app.json"
        )
        credentials = store.load()
        if credentials is not None:
            resolved_app_id: int | str = app_id if app_id is not None else credentials.app_id
            resolved_pem = pem if pem is not None else credentials.pem
            return cls(
                app_id=resolved_app_id,
                private_key_pem=resolved_pem,
                base_url=base_url,
                min_ttl_seconds=min_ttl_seconds,
                timeout_seconds=timeout_seconds,
                transport=transport,
            )

        raise GitHubAppConfigError(
            "GitHub App credentials not configured. Complete 1-click setup at "
            "/github-app/setup or set github.app_id and GITHUB_APP_PRIVATE_KEY."
        )

    def app_jwt(self, *, now: int | None = None) -> str:
        """Generate a short-lived RS256 App JWT for app-level API endpoints."""
        return generate_app_jwt(self._app_id, self._private_key_pem, now=now)

    def invalidate(self, installation_id: int) -> None:
        """Evict any cached token for ``installation_id``."""
        self._cache.pop(installation_id, None)

    async def get_installation_token(
        self,
        installation_id: int,
        *,
        force_refresh: bool = False,
    ) -> InstallationAccessToken:
        """Return a valid cached token for ``installation_id`` or mint a fresh one."""
        if isinstance(installation_id, bool) or installation_id <= 0:
            raise ValueError("installation_id must be a positive integer.")

        current_time = self._now_fn()
        if not force_refresh:
            cached = self._cache.get(installation_id)
            if cached is not None and cached.is_valid(
                min_ttl_seconds=self._min_ttl_seconds,
                now=current_time,
            ):
                return cached

        lock = self._locks.setdefault(installation_id, asyncio.Lock())
        async with lock:
            current_time = self._now_fn()
            if not force_refresh:
                cached = self._cache.get(installation_id)
                if cached is not None and cached.is_valid(
                    min_ttl_seconds=self._min_ttl_seconds,
                    now=current_time,
                ):
                    return cached

            fresh = await mint_installation_access_token(
                self._app_id,
                self._private_key_pem,
                installation_id,
                base_url=self._base_url,
                timeout_seconds=self._timeout_seconds,
                transport=self._transport,
            )
            self._store_cached(fresh)
            return fresh

    async def get_token_string(
        self,
        installation_id: int,
        *,
        force_refresh: bool = False,
    ) -> str:
        """Return only the bearer token string for ``installation_id``."""
        token = await self.get_installation_token(
            installation_id,
            force_refresh=force_refresh,
        )
        return token.token

    def _store_cached(self, token: InstallationAccessToken) -> None:
        if token.installation_id not in self._cache and len(self._cache) >= self._max_cached:
            now = self._now_fn()
            expired_ids = [
                key
                for key, item in self._cache.items()
                if not item.is_valid(min_ttl_seconds=0.0, now=now)
            ]
            for key in expired_ids:
                self._cache.pop(key, None)
            if len(self._cache) >= self._max_cached:
                oldest_id = min(
                    self._cache,
                    key=lambda key: self._cache[key].expires_at,
                )
                self._cache.pop(oldest_id, None)
                oldest_lock = self._locks.get(oldest_id)
                if oldest_lock is not None and not oldest_lock.locked():
                    self._locks.pop(oldest_id, None)
        self._cache[token.installation_id] = token
