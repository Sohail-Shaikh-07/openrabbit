"""1-click GitHub App Manifest registration and credential store (OP-176).

Implements GitHub's App Manifest flow so self-hosted OpenRabbit operators can
register a dedicated GitHub App (bot identity, permissions, webhook URL,
private key, and webhook secret) in one click:

1. ``GET /github-app/setup`` renders an auto-submittable form posting the
   generated manifest JSON and a single-use CSRF ``state`` token to GitHub.
2. GitHub redirects back to ``GET /github-app/callback?code=...&state=...``.
3. OpenRabbit verifies ``state``, exchanges ``code`` via
   ``POST /app-manifests/{code}/conversions``, and persists credentials to
   ``.openrabbit/github_app.json`` without exposing secrets in API responses.
"""

from __future__ import annotations

import errno
import html
import json
import os
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx

GITHUB_APP_MANIFEST_PERMISSIONS: dict[str, str] = {
    "checks": "write",
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
    "statuses": "write",
    "metadata": "read",
    "members": "read",
}

GITHUB_APP_MANIFEST_EVENTS: tuple[str, ...] = (
    "check_run",
    "check_suite",
    "installation",
    "installation_repositories",
    "issue_comment",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "pull_request_review_thread",
    "push",
)


class ManifestExchangeError(RuntimeError):
    """Raised when GitHub's manifest code conversion fails or returns invalid data."""


@dataclass(frozen=True)
class GitHubAppManifestConfig:
    """Configuration for generating a GitHub App Manifest."""

    base_url: str
    app_name: str = "OpenRabbit Code Reviewer"
    github_web_url: str = "https://github.com"
    github_api_url: str = "https://api.github.com"
    organization: str | None = None
    public: bool = False
    setup_url: str | None = None

    def normalized_base_url(self) -> str:
        cleaned = self.base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        return cleaned


@dataclass(frozen=True)
class GitHubAppCredentials:
    """Credentials returned by GitHub's manifest conversion API."""

    app_id: int
    slug: str
    name: str
    html_url: str
    owner_login: str
    client_id: str
    client_secret: str
    webhook_secret: str
    pem: str
    created_at: str = ""

    def __repr__(self) -> str:
        return (
            f"GitHubAppCredentials(app_id={self.app_id!r}, slug={self.slug!r}, "
            f"owner_login={self.owner_login!r})"
        )

    def public_summary(self) -> dict[str, Any]:
        """Return safe registration metadata with all secrets omitted."""
        return {
            "registered": True,
            "app_id": self.app_id,
            "slug": self.slug,
            "name": self.name,
            "html_url": self.html_url,
            "owner_login": self.owner_login,
            "has_private_key": bool(self.pem.strip()),
            "has_webhook_secret": bool(self.webhook_secret.strip()),
            "created_at": self.created_at,
        }

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "slug": self.slug,
            "name": self.name,
            "html_url": self.html_url,
            "owner_login": self.owner_login,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "webhook_secret": self.webhook_secret,
            "pem": self.pem,
            "created_at": self.created_at,
        }

    @classmethod
    def from_storage_dict(cls, raw: dict[str, Any]) -> GitHubAppCredentials:
        return cls(
            app_id=int(raw["app_id"]),
            slug=str(raw["slug"]),
            name=str(raw["name"]),
            html_url=str(raw.get("html_url", "")),
            owner_login=str(raw.get("owner_login", "")),
            client_id=str(raw["client_id"]),
            client_secret=str(raw["client_secret"]),
            webhook_secret=str(raw["webhook_secret"]),
            pem=str(raw["pem"]),
            created_at=str(raw.get("created_at", "")),
        )


def build_github_app_manifest(config: GitHubAppManifestConfig) -> dict[str, Any]:
    """Build a GitHub App Manifest payload ready for 1-click registration."""
    base = config.normalized_base_url()
    callback_url = f"{base}/github-app/callback"
    setup_url = config.setup_url.strip() if config.setup_url else f"{base}/github-app/status"
    return {
        "name": config.app_name.strip() or "OpenRabbit Code Reviewer",
        "url": base,
        "hook_attributes": {
            "url": f"{base}/webhooks/github",
            "active": True,
        },
        "redirect_url": callback_url,
        "callback_urls": [callback_url],
        "setup_url": setup_url,
        "public": config.public,
        "default_permissions": dict(GITHUB_APP_MANIFEST_PERMISSIONS),
        "default_events": list(GITHUB_APP_MANIFEST_EVENTS),
    }


def github_manifest_target_url(config: GitHubAppManifestConfig, *, state: str) -> str:
    """Return the GitHub form action URL for manifest registration."""
    web_base = config.github_web_url.strip().rstrip("/")
    query = urlencode({"state": state})
    if config.organization and config.organization.strip():
        org = quote(config.organization.strip(), safe="")
        return f"{web_base}/organizations/{org}/settings/apps/new?{query}"
    return f"{web_base}/settings/apps/new?{query}"


def render_manifest_registration_page(
    config: GitHubAppManifestConfig,
    *,
    state: str,
) -> str:
    """Render an HTML page with a 1-click POST form to register the GitHub App."""
    manifest_json = json.dumps(build_github_app_manifest(config))
    action_url = github_manifest_target_url(config, state=state)
    escaped_action = html.escape(action_url, quote=True)
    escaped_manifest = html.escape(manifest_json, quote=True)
    escaped_name = html.escape(config.app_name)
    return (
        "<!DOCTYPE html>"
        "<html lang='en'><head><meta charset='utf-8'>"
        f"<title>Register {escaped_name}</title>"
        "</head><body>"
        f"<h1>Connect {escaped_name} to GitHub</h1>"
        "<p>Click below to create and install your self-hosted OpenRabbit GitHub App.</p>"
        f"<form id='manifest-form' action='{escaped_action}' method='post'>"
        f"<input type='hidden' name='manifest' value='{escaped_manifest}' />"
        "<button type='submit'>Register GitHub App on GitHub</button>"
        "</form>"
        "</body></html>"
    )


async def exchange_manifest_code(
    code: str,
    *,
    github_api_url: str = "https://api.github.com",
    timeout_seconds: float = 20.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GitHubAppCredentials:
    """Exchange GitHub's temporary manifest *code* for App credentials."""
    cleaned_code = code.strip()
    if not cleaned_code:
        raise ManifestExchangeError("Manifest callback code is missing.")
    api_base = github_api_url.strip().rstrip("/")
    url = f"{api_base}/app-manifests/{quote(cleaned_code, safe='')}/conversions"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "openrabbit/2.0",
    }
    async with httpx.AsyncClient(timeout=timeout_seconds, transport=transport) as client:
        response = await client.post(url, headers=headers)
    if response.status_code >= 400:
        raise ManifestExchangeError(
            f"GitHub manifest conversion failed with status {response.status_code}."
        )
    data = response.json()
    if not isinstance(data, dict):
        raise ManifestExchangeError("GitHub manifest conversion returned a non-object payload.")
    required = ("id", "slug", "name", "client_id", "client_secret", "webhook_secret", "pem")
    missing = [key for key in required if not data.get(key)]
    if missing:
        raise ManifestExchangeError(
            f"GitHub manifest conversion payload missing fields: {', '.join(missing)}"
        )
    owner = data.get("owner")
    owner_login = str(owner.get("login", "")) if isinstance(owner, dict) else ""
    return GitHubAppCredentials(
        app_id=int(data["id"]),
        slug=str(data["slug"]),
        name=str(data["name"]),
        html_url=str(data.get("html_url", "")),
        owner_login=owner_login,
        client_id=str(data["client_id"]),
        client_secret=str(data["client_secret"]),
        webhook_secret=str(data["webhook_secret"]),
        pem=str(data["pem"]),
        created_at=str(data.get("created_at") or datetime.now(UTC).isoformat()),
    )


class ManifestStateStore:
    """Bounded single-use CSRF state token store for manifest registration."""

    def __init__(self, *, ttl_seconds: float = 900.0, max_entries: int = 256) -> None:
        self._ttl_seconds = max(30.0, ttl_seconds)
        self._max_entries = max(8, max_entries)
        self._tokens: dict[str, tuple[float, bool]] = {}

    def issue(self, *, allow_replace: bool = False) -> str:
        self._prune()
        if len(self._tokens) >= self._max_entries:
            oldest = min(self._tokens, key=lambda key: self._tokens[key][0])
            self._tokens.pop(oldest, None)
        token = secrets.token_urlsafe(24)
        self._tokens[token] = (time.monotonic() + self._ttl_seconds, allow_replace)
        return token

    def consume(self, token: str | None) -> bool:
        valid, _ = self.consume_with_flags(token)
        return valid

    def consume_with_flags(self, token: str | None) -> tuple[bool, bool]:
        self._prune()
        if not token:
            return (False, False)
        entry = self._tokens.pop(token.strip(), None)
        if entry is None:
            return (False, False)
        expiry, allow_replace = entry
        return (expiry >= time.monotonic(), allow_replace)

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [key for key, (exp, _) in self._tokens.items() if exp < now]
        for key in expired:
            self._tokens.pop(key, None)


class GitHubAppCredentialsStore:
    """Persists registered GitHub App credentials under ``.openrabbit/github_app.json``."""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def save(
        self,
        credentials: GitHubAppCredentials,
        *,
        overwrite: bool = True,
    ) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not overwrite and self._path.exists():
            raise FileExistsError("GitHub App credentials already exist.")
        tmp = self._path.with_suffix(".json.tmp")
        payload = json.dumps(credentials.to_storage_dict(), indent=2)
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            if overwrite:
                os.replace(tmp, self._path)
            else:
                try:
                    os.link(tmp, self._path)
                except OSError as exc:
                    if exc.errno == errno.EEXIST or self._path.exists():
                        raise FileExistsError("GitHub App credentials already exist.") from exc
                    os.replace(tmp, self._path)
                finally:
                    tmp.unlink(missing_ok=True)
            if os.name != "nt":
                os.chmod(self._path, 0o600)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def load(self) -> GitHubAppCredentials | None:
        if not self._path.is_file():
            return None
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        try:
            return GitHubAppCredentials.from_storage_dict(raw)
        except (KeyError, TypeError, ValueError):
            return None

    def load_summary(self) -> dict[str, Any]:
        creds = self.load()
        if creds is None:
            return {"registered": False}
        return creds.public_summary()
