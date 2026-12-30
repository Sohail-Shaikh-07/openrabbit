"""Platform authentication, GitHub OAuth + PKCE, RBAC, API keys, and sessions store (OP-207)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import httpx

from configs.schema import ALL_API_KEY_SCOPES, ApiKeyScope, PlatformRole

SESSION_COOKIE_NAME = "openrabbit_session"
CSRF_HEADER_NAME = "X-OpenRabbit-CSRF"
SESSION_TOKEN_PREFIX = "or_sess_"
API_KEY_TOKEN_PREFIX = "or_live_"
OAUTH_STATE_TTL_SECONDS = 600
MAX_API_KEYS_PER_USER = 25

GITHUB_OAUTH_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_API_USER_URL = "https://api.github.com/user"
GITHUB_API_USER_ORGS_URL = "https://api.github.com/user/orgs"

AuthMethod = Literal["cookie", "bearer_session", "api_key"]

ROLE_RANK: dict[PlatformRole, int] = {
    "viewer": 1,
    "reviewer": 2,
    "admin": 3,
    "owner": 4,
}

ROLE_ALLOWED_SCOPES: dict[PlatformRole, frozenset[ApiKeyScope]] = {
    "viewer": frozenset(
        {
            "reviews:read",
            "settings:read",
            "analytics:read",
            "security:read",
        }
    ),
    "reviewer": frozenset(
        {
            "reviews:read",
            "reviews:write",
            "settings:read",
            "analytics:read",
            "approvability:write",
            "security:read",
        }
    ),
    "admin": frozenset(ALL_API_KEY_SCOPES),
    "owner": frozenset(ALL_API_KEY_SCOPES),
}

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})$")


class PlatformAuthError(Exception):
    """Base error for platform authentication and authorization operations."""


class OAuthExchangeError(PlatformAuthError):
    """Raised when GitHub OAuth code exchange or profile verification fails."""


class LastOwnerRemovalError(PlatformAuthError):
    """Raised when attempting to demote or disable the sole remaining workspace owner."""


class RolePermissionError(PlatformAuthError):
    """Raised when an actor attempts a role change beyond their authority."""


@dataclass(frozen=True)
class PlatformUser:
    """Stored workspace user record."""

    user_id: str
    github_user_id: int | None
    login: str
    display_name: str
    avatar_url: str
    role: PlatformRole
    disabled: bool
    created_at: str
    last_login_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "github_user_id": self.github_user_id,
            "login": self.login,
            "display_name": self.display_name,
            "avatar_url": self.avatar_url,
            "role": self.role,
            "disabled": self.disabled,
            "created_at": self.created_at,
            "last_login_at": self.last_login_at,
        }


@dataclass(frozen=True)
class PlatformSessionRecord:
    """Public metadata for an active browser or bearer session (never contains raw token)."""

    session_id: str
    user_id: str
    user_agent: str
    client_ip_masked: str
    created_at: str
    last_active_at: str
    expires_at: str
    is_current: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "user_agent": self.user_agent,
            "client_ip_masked": self.client_ip_masked,
            "created_at": self.created_at,
            "last_active_at": self.last_active_at,
            "expires_at": self.expires_at,
            "is_current": self.is_current,
        }


@dataclass(frozen=True)
class IssuedSession:
    """Newly created session with one-time raw token and derived CSRF token."""

    record: PlatformSessionRecord
    raw_token: str
    csrf_token: str


@dataclass(frozen=True)
class PlatformApiKeyRecord:
    """Public metadata for a scoped API key (never contains raw key secret)."""

    key_id: str
    user_id: str
    name: str
    key_prefix: str
    scopes: tuple[ApiKeyScope, ...]
    created_at: str
    last_used_at: str | None
    expires_at: str | None
    revoked_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "user_id": self.user_id,
            "name": self.name,
            "key_prefix": self.key_prefix,
            "scopes": list(self.scopes),
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class IssuedApiKey:
    """Newly minted scoped API key returning ``raw_key`` once at creation time."""

    record: PlatformApiKeyRecord
    raw_key: str


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Resolved request identity, effective scopes, and auth transport metadata."""

    user: PlatformUser
    auth_method: AuthMethod
    scopes: frozenset[ApiKeyScope]
    session_id: str | None = None
    api_key_id: str | None = None
    csrf_token: str | None = None

    def has_role(self, minimum_role: PlatformRole) -> bool:
        return ROLE_RANK[self.user.role] >= ROLE_RANK[minimum_role]

    def has_scope(self, scope: ApiKeyScope) -> bool:
        return scope in self.scopes


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _clean_text(value: str | None, *, max_len: int = 200) -> str:
    cleaned = _CONTROL_RE.sub("", value or "").strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def sanitize_relative_redirect(target: str | None) -> str:
    """Validate an internal post-login redirect path and reject open redirects."""
    if not target:
        return "/"
    cleaned = target.strip()
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or cleaned.startswith("/\\")
        or "\\" in cleaned
        or _CONTROL_RE.search(cleaned) is not None
    ):
        return "/"
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        return "/"
    return cleaned[:512]


def mask_client_ip(raw_ip: str | None) -> str:
    """Mask client IP addresses before persisting session audit metadata."""
    if not raw_ip:
        return "unknown"
    candidate = raw_ip.strip()
    if candidate in {"testclient", "localhost"}:
        return "local"
    try:
        parsed = ipaddress.ip_address(candidate)
    except ValueError:
        return "unknown"
    if parsed.is_loopback:
        return "local"
    if isinstance(parsed, ipaddress.IPv4Address):
        octets = parsed.exploded.split(".")
        return f"{octets[0]}.{octets[1]}.{octets[2]}.xxx"
    hextets = parsed.exploded.split(":")
    return f"{hextets[0]}:{hextets[1]}:{hextets[2]}::xxxx"


def generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, s256_code_challenge)`` per RFC 7636."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_github_oauth_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    require_org_scope: bool = False,
) -> str:
    """Construct GitHub's OAuth 2.0 authorization URL with PKCE S256."""
    scopes = "read:user read:org" if require_org_scope else "read:user"
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": scopes,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{GITHUB_OAUTH_AUTHORIZE_URL}?{query}"


@dataclass(frozen=True)
class GitHubVerifiedIdentity:
    """Verified GitHub user identity returned after OAuth code exchange."""

    github_user_id: int
    login: str
    display_name: str
    avatar_url: str
    organizations: tuple[str, ...] = ()


async def exchange_github_oauth_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    required_orgs: Sequence[str] = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> GitHubVerifiedIdentity:
    """Exchange a GitHub OAuth code + PKCE verifier and verify user/org identity."""
    async with httpx.AsyncClient(
        timeout=15.0,
        follow_redirects=False,
        transport=transport,
    ) as client:
        try:
            token_resp = await client.post(
                GITHUB_OAUTH_TOKEN_URL,
                headers={"Accept": "application/json"},
                json={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
            )
        except httpx.HTTPError as exc:
            raise OAuthExchangeError("Failed to contact GitHub OAuth token endpoint.") from exc

        if token_resp.status_code != 200:
            raise OAuthExchangeError(
                f"GitHub OAuth token endpoint returned HTTP {token_resp.status_code}."
            )

        try:
            token_payload = token_resp.json()
        except ValueError as exc:
            raise OAuthExchangeError("GitHub OAuth token response was not valid JSON.") from exc

        if not isinstance(token_payload, dict):
            raise OAuthExchangeError("GitHub OAuth token response had unexpected structure.")

        access_token = token_payload.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            err_code = _clean_text(str(token_payload.get("error") or "oauth_failed"), max_len=64)
            raise OAuthExchangeError(f"GitHub OAuth code exchange rejected ({err_code}).")

        auth_headers = {
            "Authorization": f"Bearer {access_token.strip()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

        try:
            user_resp = await client.get(GITHUB_API_USER_URL, headers=auth_headers)
        except httpx.HTTPError as exc:
            raise OAuthExchangeError("Failed to fetch GitHub user profile.") from exc

        if user_resp.status_code != 200:
            raise OAuthExchangeError(
                f"GitHub user profile endpoint returned HTTP {user_resp.status_code}."
            )

        user_data = user_resp.json()
        if not isinstance(user_data, dict):
            raise OAuthExchangeError("GitHub user profile response was invalid.")

        account_type = str(user_data.get("type") or "User")
        if account_type.lower() != "user":
            raise OAuthExchangeError("Bot or organization accounts cannot sign in interactively.")

        gh_id = user_data.get("id")
        login = _clean_text(str(user_data.get("login") or ""), max_len=40)
        if not isinstance(gh_id, int) or isinstance(gh_id, bool) or gh_id <= 0 or not login:
            raise OAuthExchangeError("GitHub user profile lacked valid id or login.")

        org_logins: list[str] = []
        normalized_required = {o.strip().lower() for o in required_orgs if o.strip()}
        if normalized_required:
            try:
                orgs_resp = await client.get(
                    GITHUB_API_USER_ORGS_URL,
                    params={"per_page": 100},
                    headers=auth_headers,
                )
            except httpx.HTTPError as exc:
                raise OAuthExchangeError(
                    "Failed to verify GitHub organization membership."
                ) from exc
            if orgs_resp.status_code != 200:
                raise OAuthExchangeError(
                    "GitHub organization membership check failed; ensure read:org is granted."
                )
            orgs_data = orgs_resp.json()
            if not isinstance(orgs_data, list):
                raise OAuthExchangeError("GitHub organization response was invalid.")
            for entry in orgs_data:
                if isinstance(entry, dict) and isinstance(entry.get("login"), str):
                    org_logins.append(entry["login"].strip().lower())
            if not (set(org_logins) & normalized_required):
                raise PermissionError(
                    "GitHub user is not a member of any allowed workspace organization."
                )

        avatar = _clean_text(str(user_data.get("avatar_url") or ""), max_len=300)
        if avatar and not avatar.startswith("https://"):
            avatar = ""

        return GitHubVerifiedIdentity(
            github_user_id=gh_id,
            login=login,
            display_name=_clean_text(str(user_data.get("name") or login), max_len=120),
            avatar_url=avatar,
            organizations=tuple(org_logins),
        )


class PlatformAuthStore:
    """SQLite persistence for workspace users, OAuth states, sessions, and API keys."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._csrf_secret: bytes = b""
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            try:
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS platform_meta (
                        meta_key TEXT PRIMARY KEY,
                        meta_value TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS platform_users (
                        user_id TEXT PRIMARY KEY,
                        github_user_id INTEGER UNIQUE,
                        login_key TEXT NOT NULL UNIQUE,
                        login TEXT NOT NULL,
                        display_name TEXT NOT NULL DEFAULT '',
                        avatar_url TEXT NOT NULL DEFAULT '',
                        role TEXT NOT NULL,
                        disabled INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        last_login_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS platform_oauth_states (
                        state_hash TEXT PRIMARY KEY,
                        code_verifier TEXT NOT NULL,
                        redirect_after TEXT NOT NULL,
                        expires_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS platform_sessions (
                        session_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL REFERENCES platform_users(user_id) ON DELETE CASCADE,
                        token_sha256 TEXT NOT NULL UNIQUE,
                        user_agent TEXT NOT NULL DEFAULT '',
                        client_ip_masked TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        last_active_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        revoked_at TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_platform_sessions_user
                        ON platform_sessions(user_id, revoked_at, expires_at);

                    CREATE TABLE IF NOT EXISTS platform_api_keys (
                        key_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL REFERENCES platform_users(user_id) ON DELETE CASCADE,
                        name TEXT NOT NULL,
                        key_prefix TEXT NOT NULL,
                        token_sha256 TEXT NOT NULL UNIQUE,
                        scopes_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        last_used_at TEXT,
                        expires_at TEXT,
                        revoked_at TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_platform_api_keys_user
                        ON platform_api_keys(user_id, revoked_at);
                    """)
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT meta_value FROM platform_meta WHERE meta_key = 'csrf_hmac_hex'"
                ).fetchone()
                if row is None:
                    secret_hex = secrets.token_hex(32)
                    conn.execute(
                        "INSERT INTO platform_meta (meta_key, meta_value) VALUES ('csrf_hmac_hex', ?)",
                        (secret_hex,),
                    )
                else:
                    secret_hex = str(row["meta_value"])
                conn.execute("COMMIT")
                self._csrf_secret = bytes.fromhex(secret_hex)
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def derive_csrf_token(self, *, session_id: str, token_sha256: str) -> str:
        """Deterministically derive the session-bound CSRF token without storing plaintext."""
        msg = f"openrabbit-csrf-v1:{session_id}:{token_sha256}".encode()
        return hmac.new(self._csrf_secret, msg, hashlib.sha256).hexdigest()

    def verify_csrf_token(
        self,
        *,
        session_id: str,
        provided_csrf: str | None,
    ) -> bool:
        if not provided_csrf or not provided_csrf.strip():
            return False
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT token_sha256 FROM platform_sessions
                WHERE session_id = ? AND revoked_at IS NULL
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            return False
        expected = self.derive_csrf_token(
            session_id=session_id,
            token_sha256=str(row["token_sha256"]),
        )
        return hmac.compare_digest(provided_csrf.strip(), expected)

    def create_oauth_state(
        self,
        *,
        redirect_after: str = "/",
        now: datetime | None = None,
    ) -> tuple[str, str]:
        """Issue a single-use CSRF ``state`` and PKCE ``S256`` ``code_challenge``."""
        now_utc = _utc_now(now)
        state_raw = secrets.token_urlsafe(32)
        state_hash = _sha256_hex(state_raw)
        verifier, challenge = generate_pkce_pair()
        safe_redirect = sanitize_relative_redirect(redirect_after)
        expires_iso = (now_utc + timedelta(seconds=OAUTH_STATE_TTL_SECONDS)).isoformat()

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM platform_oauth_states WHERE expires_at <= ?",
                    (now_utc.isoformat(),),
                )
                conn.execute(
                    """
                    INSERT INTO platform_oauth_states (
                        state_hash, code_verifier, redirect_after, expires_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (state_hash, verifier, safe_redirect, expires_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return state_raw, challenge

    def consume_oauth_state(
        self,
        state_raw: str | None,
        *,
        now: datetime | None = None,
    ) -> tuple[str, str] | None:
        """Atomically consume a single-use OAuth state and return ``(code_verifier, redirect_after)``."""
        if not state_raw or not state_raw.strip():
            return None
        now_iso = _utc_now(now).isoformat()
        state_hash = _sha256_hex(state_raw.strip())

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM platform_oauth_states WHERE expires_at <= ?",
                    (now_iso,),
                )
                row = conn.execute(
                    """
                    SELECT code_verifier, redirect_after
                    FROM platform_oauth_states
                    WHERE state_hash = ? AND expires_at > ?
                    """,
                    (state_hash, now_iso),
                ).fetchone()
                conn.execute(
                    "DELETE FROM platform_oauth_states WHERE state_hash = ?",
                    (state_hash,),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        if row is None:
            return None
        return (str(row["code_verifier"]), str(row["redirect_after"]))

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> PlatformUser:
        return PlatformUser(
            user_id=str(row["user_id"]),
            github_user_id=(
                int(row["github_user_id"]) if row["github_user_id"] is not None else None
            ),
            login=str(row["login"]),
            display_name=str(row["display_name"]),
            avatar_url=str(row["avatar_url"]),
            role=row["role"],
            disabled=bool(int(row["disabled"])),
            created_at=str(row["created_at"]),
            last_login_at=str(row["last_login_at"]),
        )

    def upsert_oauth_user(
        self,
        *,
        github_user_id: int,
        login: str,
        display_name: str,
        avatar_url: str,
        bootstrap_admin_logins: Sequence[str] = (),
        default_role: PlatformRole = "viewer",
        now: datetime | None = None,
    ) -> PlatformUser:
        """Create or update a GitHub OAuth user, preserving existing role/disabled flags."""
        clean_login = _clean_text(login, max_len=40)
        if not clean_login:
            raise ValueError("User login must be non-empty")
        login_key = clean_login.lower()
        bootstrap_set = {item.strip().lower() for item in bootstrap_admin_logins if item.strip()}
        initial_role: PlatformRole = "owner" if login_key in bootstrap_set else default_role
        now_iso = _utc_now(now).isoformat()

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """
                    SELECT * FROM platform_users
                    WHERE github_user_id = ? OR login_key = ?
                    ORDER BY CASE WHEN github_user_id = ? THEN 0 ELSE 1 END
                    LIMIT 1
                    """,
                    (github_user_id, login_key, github_user_id),
                ).fetchone()
                if existing is not None:
                    if bool(int(existing["disabled"])):
                        conn.execute("ROLLBACK")
                        raise PermissionError("User account is disabled.")
                    user_id = str(existing["user_id"])
                    role: PlatformRole = (
                        "owner"
                        if (login_key in bootstrap_set and existing["role"] != "owner")
                        else existing["role"]
                    )
                    conn.execute(
                        """
                        UPDATE platform_users
                        SET github_user_id = ?, login_key = ?, login = ?,
                            display_name = ?, avatar_url = ?, role = ?, last_login_at = ?
                        WHERE user_id = ?
                        """,
                        (
                            github_user_id,
                            login_key,
                            clean_login,
                            _clean_text(display_name or clean_login, max_len=120),
                            _clean_text(avatar_url, max_len=300),
                            role,
                            now_iso,
                            user_id,
                        ),
                    )
                else:
                    user_id = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO platform_users (
                            user_id, github_user_id, login_key, login,
                            display_name, avatar_url, role, disabled, created_at, last_login_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            user_id,
                            github_user_id,
                            login_key,
                            clean_login,
                            _clean_text(display_name or clean_login, max_len=120),
                            _clean_text(avatar_url, max_len=300),
                            initial_role,
                            now_iso,
                            now_iso,
                        ),
                    )
                row = conn.execute(
                    "SELECT * FROM platform_users WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        assert row is not None
        return self._row_to_user(row)

    def upsert_bootstrap_operator(
        self,
        *,
        login: str = "operator",
        now: datetime | None = None,
    ) -> PlatformUser:
        """Upsert a local self-hosted bootstrap owner account."""
        clean_login = _clean_text(login or "operator", max_len=39)
        if not _LOGIN_RE.fullmatch(clean_login):
            raise ValueError("Bootstrap operator login must be an alphanumeric slug")
        login_key = clean_login.lower()
        now_iso = _utc_now(now).isoformat()

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM platform_users WHERE login_key = ?",
                    (login_key,),
                ).fetchone()
                if existing is not None:
                    if bool(int(existing["disabled"])):
                        conn.execute("ROLLBACK")
                        raise PermissionError("User account is disabled.")
                    user_id = str(existing["user_id"])
                    conn.execute(
                        """
                        UPDATE platform_users
                        SET role = 'owner', last_login_at = ?
                        WHERE user_id = ?
                        """,
                        (now_iso, user_id),
                    )
                else:
                    user_id = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO platform_users (
                            user_id, github_user_id, login_key, login,
                            display_name, avatar_url, role, disabled, created_at, last_login_at
                        ) VALUES (?, NULL, ?, ?, ?, '', 'owner', 0, ?, ?)
                        """,
                        (user_id, login_key, clean_login, clean_login, now_iso, now_iso),
                    )
                row = conn.execute(
                    "SELECT * FROM platform_users WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        assert row is not None
        return self._row_to_user(row)

    def create_session(
        self,
        *,
        user_id: str,
        ttl_hours: int = 168,
        user_agent: str | None = None,
        client_ip: str | None = None,
        now: datetime | None = None,
    ) -> IssuedSession:
        """Create a hashed browser/API session and return the one-time raw token."""
        now_utc = _utc_now(now)
        now_iso = now_utc.isoformat()
        expires_iso = (now_utc + timedelta(hours=max(1, int(ttl_hours)))).isoformat()
        session_id = str(uuid.uuid4())
        raw_token = f"{SESSION_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        token_sha = _sha256_hex(raw_token)
        ua_clean = _clean_text(user_agent, max_len=180)
        ip_masked = mask_client_ip(client_ip)

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO platform_sessions (
                        session_id, user_id, token_sha256, user_agent, client_ip_masked,
                        created_at, last_active_at, expires_at, revoked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        session_id,
                        user_id,
                        token_sha,
                        ua_clean,
                        ip_masked,
                        now_iso,
                        now_iso,
                        expires_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        record = PlatformSessionRecord(
            session_id=session_id,
            user_id=user_id,
            user_agent=ua_clean,
            client_ip_masked=ip_masked,
            created_at=now_iso,
            last_active_at=now_iso,
            expires_at=expires_iso,
            is_current=True,
        )
        return IssuedSession(
            record=record,
            raw_token=raw_token,
            csrf_token=self.derive_csrf_token(session_id=session_id, token_sha256=token_sha),
        )

    def authenticate_session_token(
        self,
        raw_token: str,
        *,
        auth_method: Literal["cookie", "bearer_session"],
        now: datetime | None = None,
    ) -> AuthenticatedPrincipal | None:
        """Validate a session token in constant time and update ``last_active_at``."""
        cleaned = (raw_token or "").strip()
        if not cleaned.startswith(SESSION_TOKEN_PREFIX):
            return None
        token_sha = _sha256_hex(cleaned)
        now_iso = _utc_now(now).isoformat()

        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    s.session_id, s.token_sha256, s.expires_at, s.revoked_at,
                    u.user_id, u.github_user_id, u.login, u.display_name,
                    u.avatar_url, u.role, u.disabled, u.created_at, u.last_login_at
                FROM platform_sessions s
                JOIN platform_users u ON u.user_id = s.user_id
                WHERE s.token_sha256 = ?
                """,
                (token_sha,),
            ).fetchone()
            if row is None:
                return None
            if not hmac.compare_digest(str(row["token_sha256"]), token_sha):
                return None
            if row["revoked_at"] is not None or str(row["expires_at"]) <= now_iso:
                return None
            if bool(int(row["disabled"])):
                return None
            conn.execute(
                "UPDATE platform_sessions SET last_active_at = ? WHERE session_id = ?",
                (now_iso, str(row["session_id"])),
            )

        user = self._row_to_user(row)
        session_id = str(row["session_id"])
        return AuthenticatedPrincipal(
            user=user,
            auth_method=auth_method,
            scopes=ROLE_ALLOWED_SCOPES[user.role],
            session_id=session_id,
            csrf_token=self.derive_csrf_token(session_id=session_id, token_sha256=token_sha),
        )

    def list_active_sessions(
        self,
        *,
        user_id: str,
        current_session_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[PlatformSessionRecord, ...]:
        now_iso = _utc_now(now).isoformat()
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT session_id, user_id, user_agent, client_ip_masked,
                       created_at, last_active_at, expires_at
                FROM platform_sessions
                WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?
                ORDER BY last_active_at DESC, created_at DESC
                """,
                (user_id, now_iso),
            ).fetchall()
        return tuple(
            PlatformSessionRecord(
                session_id=str(r["session_id"]),
                user_id=str(r["user_id"]),
                user_agent=str(r["user_agent"]),
                client_ip_masked=str(r["client_ip_masked"]),
                created_at=str(r["created_at"]),
                last_active_at=str(r["last_active_at"]),
                expires_at=str(r["expires_at"]),
                is_current=(str(r["session_id"]) == current_session_id),
            )
            for r in rows
        )

    def revoke_session(
        self,
        *,
        user_id: str,
        session_id: str,
        now: datetime | None = None,
    ) -> bool:
        now_iso = _utc_now(now).isoformat()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE platform_sessions
                    SET revoked_at = ?
                    WHERE session_id = ? AND user_id = ? AND revoked_at IS NULL
                    """,
                    (now_iso, session_id, user_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return cur.rowcount > 0

    def revoke_other_sessions(
        self,
        *,
        user_id: str,
        keep_session_id: str,
        now: datetime | None = None,
    ) -> int:
        now_iso = _utc_now(now).isoformat()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE platform_sessions
                    SET revoked_at = ?
                    WHERE user_id = ? AND session_id != ? AND revoked_at IS NULL
                    """,
                    (now_iso, user_id, keep_session_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return int(cur.rowcount)

    def create_api_key(
        self,
        *,
        user: PlatformUser,
        name: str,
        scopes: Sequence[ApiKeyScope],
        expires_in_days: int | None = None,
        now: datetime | None = None,
    ) -> IssuedApiKey:
        """Mint a new scoped API key clamped to ``user.role`` permissions."""
        clean_name = _clean_text(name, max_len=80)
        if not clean_name:
            raise ValueError("API key name must be non-empty")
        if not scopes:
            raise ValueError("At least one API key scope is required")

        dedup_scopes: list[ApiKeyScope] = []
        allowed = ROLE_ALLOWED_SCOPES[user.role]
        for sc in scopes:
            if sc not in ALL_API_KEY_SCOPES:
                raise ValueError(f"Unknown API key scope: {sc!r}")
            if sc not in allowed:
                raise RolePermissionError(f"Role '{user.role}' cannot grant API key scope '{sc}'.")
            if sc not in dedup_scopes:
                dedup_scopes.append(sc)

        now_utc = _utc_now(now)
        now_iso = now_utc.isoformat()
        expires_iso: str | None = None
        if expires_in_days is not None:
            if not (1 <= int(expires_in_days) <= 3650):
                raise ValueError("expires_in_days must be between 1 and 3650")
            expires_iso = (now_utc + timedelta(days=int(expires_in_days))).isoformat()

        raw_secret = secrets.token_urlsafe(32)
        raw_key = f"{API_KEY_TOKEN_PREFIX}{raw_secret}"
        key_prefix = raw_key[:16]
        token_sha = _sha256_hex(raw_key)
        key_id = str(uuid.uuid4())
        scopes_json = json.dumps(dedup_scopes)

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                active_count_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM platform_api_keys
                    WHERE user_id = ? AND revoked_at IS NULL
                    """,
                    (user.user_id,),
                ).fetchone()
                if (
                    active_count_row is not None
                    and int(active_count_row["cnt"]) >= MAX_API_KEYS_PER_USER
                ):
                    conn.execute("ROLLBACK")
                    raise ValueError(
                        f"Maximum of {MAX_API_KEYS_PER_USER} active API keys per user reached."
                    )
                conn.execute(
                    """
                    INSERT INTO platform_api_keys (
                        key_id, user_id, name, key_prefix, token_sha256,
                        scopes_json, created_at, last_used_at, expires_at, revoked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL)
                    """,
                    (
                        key_id,
                        user.user_id,
                        clean_name,
                        key_prefix,
                        token_sha,
                        scopes_json,
                        now_iso,
                        expires_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        record = PlatformApiKeyRecord(
            key_id=key_id,
            user_id=user.user_id,
            name=clean_name,
            key_prefix=key_prefix,
            scopes=tuple(dedup_scopes),
            created_at=now_iso,
            last_used_at=None,
            expires_at=expires_iso,
            revoked_at=None,
        )
        return IssuedApiKey(record=record, raw_key=raw_key)

    def authenticate_api_key(
        self,
        raw_key: str,
        *,
        now: datetime | None = None,
    ) -> AuthenticatedPrincipal | None:
        """Verify an ``or_live_...`` API key and clamp scopes to the owner's current role."""
        cleaned = (raw_key or "").strip()
        if not cleaned.startswith(API_KEY_TOKEN_PREFIX):
            return None
        token_sha = _sha256_hex(cleaned)
        now_iso = _utc_now(now).isoformat()

        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    k.key_id, k.token_sha256, k.scopes_json, k.expires_at, k.revoked_at,
                    u.user_id, u.github_user_id, u.login, u.display_name,
                    u.avatar_url, u.role, u.disabled, u.created_at, u.last_login_at
                FROM platform_api_keys k
                JOIN platform_users u ON u.user_id = k.user_id
                WHERE k.token_sha256 = ?
                """,
                (token_sha,),
            ).fetchone()
            if row is None:
                return None
            if not hmac.compare_digest(str(row["token_sha256"]), token_sha):
                return None
            if row["revoked_at"] is not None:
                return None
            if row["expires_at"] is not None and str(row["expires_at"]) <= now_iso:
                return None
            if bool(int(row["disabled"])):
                return None
            conn.execute(
                "UPDATE platform_api_keys SET last_used_at = ? WHERE key_id = ?",
                (now_iso, str(row["key_id"])),
            )

        user = self._row_to_user(row)
        raw_scopes = json.loads(str(row["scopes_json"]))
        valid_scopes = frozenset(s for s in raw_scopes if s in ALL_API_KEY_SCOPES)
        effective_scopes = valid_scopes & ROLE_ALLOWED_SCOPES[user.role]
        return AuthenticatedPrincipal(
            user=user,
            auth_method="api_key",
            scopes=effective_scopes,
            api_key_id=str(row["key_id"]),
        )

    def list_api_keys(self, *, user_id: str) -> tuple[PlatformApiKeyRecord, ...]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT key_id, user_id, name, key_prefix, scopes_json,
                       created_at, last_used_at, expires_at, revoked_at
                FROM platform_api_keys
                WHERE user_id = ?
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
        records: list[PlatformApiKeyRecord] = []
        for r in rows:
            parsed_scopes = tuple(
                s for s in json.loads(str(r["scopes_json"])) if s in ALL_API_KEY_SCOPES
            )
            records.append(
                PlatformApiKeyRecord(
                    key_id=str(r["key_id"]),
                    user_id=str(r["user_id"]),
                    name=str(r["name"]),
                    key_prefix=str(r["key_prefix"]),
                    scopes=parsed_scopes,
                    created_at=str(r["created_at"]),
                    last_used_at=str(r["last_used_at"]) if r["last_used_at"] else None,
                    expires_at=str(r["expires_at"]) if r["expires_at"] else None,
                    revoked_at=str(r["revoked_at"]) if r["revoked_at"] else None,
                )
            )
        return tuple(records)

    def revoke_api_key(
        self,
        *,
        user_id: str,
        key_id: str,
        now: datetime | None = None,
    ) -> bool:
        now_iso = _utc_now(now).isoformat()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE platform_api_keys
                    SET revoked_at = ?
                    WHERE key_id = ? AND user_id = ? AND revoked_at IS NULL
                    """,
                    (now_iso, key_id, user_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return cur.rowcount > 0

    def list_users(self) -> tuple[PlatformUser, ...]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM platform_users ORDER BY created_at ASC, login_key ASC"
            ).fetchall()
        return tuple(self._row_to_user(r) for r in rows)

    def update_user_role_or_status(
        self,
        *,
        actor: AuthenticatedPrincipal,
        target_user_id: str,
        new_role: PlatformRole | None = None,
        disabled: bool | None = None,
        now: datetime | None = None,
    ) -> PlatformUser | None:
        """Atomically update a user's role or disabled state with owner anti-lockout guards."""
        if not actor.has_role("admin") or not actor.has_scope("admin:manage"):
            raise RolePermissionError("Admin role and 'admin:manage' scope are required.")
        if new_role is not None and new_role not in ROLE_RANK:
            raise ValueError(f"Unsupported platform role: {new_role!r}")

        now_iso = _utc_now(now).isoformat()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                target_row = conn.execute(
                    "SELECT * FROM platform_users WHERE user_id = ?",
                    (target_user_id,),
                ).fetchone()
                if target_row is None:
                    conn.execute("ROLLBACK")
                    return None

                current_role: PlatformRole = target_row["role"]
                current_disabled = bool(int(target_row["disabled"]))
                effective_role: PlatformRole = new_role if new_role is not None else current_role
                effective_disabled = disabled if disabled is not None else current_disabled

                if actor.user.role != "owner":
                    if current_role == "owner":
                        conn.execute("ROLLBACK")
                        raise RolePermissionError("Admins cannot modify workspace owners.")
                    if effective_role == "owner":
                        conn.execute("ROLLBACK")
                        raise RolePermissionError(
                            "Only workspace owners can promote a user to owner."
                        )

                if (
                    current_role == "owner"
                    and not current_disabled
                    and (effective_role != "owner" or effective_disabled)
                ):
                    other_owners = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM platform_users
                        WHERE role = 'owner' AND disabled = 0 AND user_id != ?
                        """,
                        (target_user_id,),
                    ).fetchone()
                    if other_owners is None or int(other_owners["cnt"]) == 0:
                        conn.execute("ROLLBACK")
                        raise LastOwnerRemovalError(
                            "Cannot demote or disable the last active workspace owner."
                        )

                conn.execute(
                    """
                    UPDATE platform_users
                    SET role = ?, disabled = ?
                    WHERE user_id = ?
                    """,
                    (effective_role, 1 if effective_disabled else 0, target_user_id),
                )
                if effective_disabled:
                    conn.execute(
                        """
                        UPDATE platform_sessions
                        SET revoked_at = ?
                        WHERE user_id = ? AND revoked_at IS NULL
                        """,
                        (now_iso, target_user_id),
                    )
                updated_row = conn.execute(
                    "SELECT * FROM platform_users WHERE user_id = ?",
                    (target_user_id,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        assert updated_row is not None
        return self._row_to_user(updated_row)
