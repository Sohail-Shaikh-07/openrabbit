"""Personal Settings, Author Overrides, Personal MCP, and Connected Apps API (OP-210).

Strictly scopes every read and write to the authenticated user's ``user_id``:
- Per-author PR review overrides (:class:`configs.schema.PersonalAuthorOverrides`)
  plus summary/notification preferences (``pr_summary_in_description``,
  ``cost_limit_comments_enabled``, ``slack_mentions_enabled``).
- Canonical PR Description HTML Summary Markers from :mod:`github_.pr_summary`.
- User-scoped Personal Outbound MCP server registrations (``https://`` SSRF-checked
  Streamable HTTP endpoints with environment-variable-only ``auth_token_env``).
- Personal Connected Apps links (``slack``, ``jira``, ``linear``).
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from analytics.dora_digests import validate_digest_webhook_url
from api.auth import AuthenticatedPrincipal
from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import (
    PersonalAuthorOverrides,
    PersonalCheckRunAgentsChoice,
    PersonalCorrectnessChoice,
    PersonalDetectionModeChoice,
    PersonalMinSeverityChoice,
    PersonalToggleChoice,
)
from configs.settings import Settings
from github_.pr_summary import (
    PR_SUMMARY_END_MARKER,
    PR_SUMMARY_SHORT_END_MARKER,
    PR_SUMMARY_SHORT_START_MARKER,
    PR_SUMMARY_START_MARKER,
)

ConnectedAppProvider = Literal["slack", "jira", "linear"]
MarkerStyleChoice = Literal["full", "short"]

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")
MAX_PERSONAL_MCP_SERVERS = 20


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean_single_line(value: str, *, max_len: int = 160) -> str:
    cleaned = _CONTROL_RE.sub("", value or "").strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


class PersonalPreferencesPatch(BaseModel):
    """Partial update for the signed-in user's personal PR review preferences."""

    model_config = ConfigDict(extra="forbid")

    correctness: PersonalCorrectnessChoice | None = None
    check_run_agents: PersonalCheckRunAgentsChoice | None = None
    detection_mode: PersonalDetectionModeChoice | None = None
    min_comment_severity: PersonalMinSeverityChoice | None = None
    review_draft_prs: PersonalToggleChoice | None = None
    auto_merge_fix_prs: PersonalToggleChoice | None = None
    summarize_prs_on_github: PersonalToggleChoice | None = None
    pr_summary_in_description: bool | None = None
    cost_limit_comments_enabled: bool | None = None
    slack_mentions_enabled: bool | None = None
    preferred_marker_style: MarkerStyleChoice | None = None


class CreatePersonalMcpServerRequest(BaseModel):
    """Register a user-scoped Personal Outbound MCP server (Streamable HTTP over HTTPS)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=8, max_length=512)
    auth_token_env: str | None = Field(default=None, max_length=128)
    allowed_tools: list[str] = Field(default_factory=list, max_length=50)
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = _clean_single_line(value, max_len=64)
        if not cleaned or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", cleaned):
            raise ValueError(
                "Personal MCP server name must be alphanumeric (with optional '_', '.', '-')"
            )
        return cleaned

    @field_validator("auth_token_env")
    @classmethod
    def _validate_auth_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        if not _ENV_VAR_NAME_RE.fullmatch(stripped):
            raise ValueError(
                "auth_token_env must be an environment variable name (e.g. PERSONAL_MCP_TOKEN), "
                "never a raw secret token"
            )
        return stripped

    @field_validator("allowed_tools")
    @classmethod
    def _validate_tools(cls, values: list[str]) -> list[str]:
        deduped: list[str] = []
        for raw in values:
            item = raw.strip()
            if not item:
                continue
            if not _TOOL_NAME_RE.fullmatch(item):
                raise ValueError(f"Invalid MCP tool identifier: {raw!r}")
            if item not in deduped:
                deduped.append(item)
        return deduped


class LinkConnectedAppRequest(BaseModel):
    """Link the signed-in user's personal Slack, Jira, or Linear identity."""

    model_config = ConfigDict(extra="forbid")

    external_handle: str = Field(min_length=1, max_length=120)
    workspace_domain: str = Field(default="", max_length=160)

    @field_validator("external_handle")
    @classmethod
    def _validate_handle(cls, value: str) -> str:
        cleaned = _clean_single_line(value, max_len=120)
        if not cleaned:
            raise ValueError("external_handle must be non-empty")
        return cleaned

    @field_validator("workspace_domain")
    @classmethod
    def _validate_domain(cls, value: str) -> str:
        return _clean_single_line(value, max_len=160)


def _summary_markers_payload() -> dict[str, Any]:
    return {
        "full": {
            "start": PR_SUMMARY_START_MARKER,
            "end": PR_SUMMARY_END_MARKER,
            "template_snippet": (
                "## Summary\n\n"
                f"{PR_SUMMARY_START_MARKER}\n"
                "_(OpenRabbit will automatically populate and update this section.)_\n"
                f"{PR_SUMMARY_END_MARKER}\n"
            ),
        },
        "short": {
            "start": PR_SUMMARY_SHORT_START_MARKER,
            "end": PR_SUMMARY_SHORT_END_MARKER,
            "template_snippet": (
                "## Summary\n\n"
                f"{PR_SUMMARY_SHORT_START_MARKER}\n"
                f"{PR_SUMMARY_SHORT_END_MARKER}\n"
            ),
        },
    }


class PersonalSettingsStore:
    """SQLite store for per-user author overrides, Personal MCP servers, and Connected Apps."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        allow_private_mcp_hosts: bool = False,
        resolve_mcp_dns: bool = False,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._allow_private_mcp_hosts = allow_private_mcp_hosts
        self._resolve_mcp_dns = resolve_mcp_dns
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS personal_author_preferences (
                    user_id TEXT PRIMARY KEY,
                    login_key TEXT NOT NULL,
                    overrides_json TEXT NOT NULL DEFAULT '{}',
                    pr_summary_in_description INTEGER NOT NULL DEFAULT 1,
                    cost_limit_comments_enabled INTEGER NOT NULL DEFAULT 1,
                    slack_mentions_enabled INTEGER NOT NULL DEFAULT 0,
                    preferred_marker_style TEXT NOT NULL DEFAULT 'full',
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_personal_prefs_login
                    ON personal_author_preferences(login_key);

                CREATE TABLE IF NOT EXISTS personal_mcp_servers (
                    server_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    transport TEXT NOT NULL DEFAULT 'streamable-http',
                    url TEXT NOT NULL,
                    auth_token_env TEXT,
                    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    UNIQUE(user_id, name)
                );

                CREATE INDEX IF NOT EXISTS idx_personal_mcp_user
                    ON personal_mcp_servers(user_id, created_at);

                CREATE TABLE IF NOT EXISTS personal_connected_apps (
                    user_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    external_handle TEXT NOT NULL,
                    workspace_domain TEXT NOT NULL DEFAULT '',
                    linked_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, provider)
                );
                """)

    def get_preferences(self, *, user_id: str, login: str) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM personal_author_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchone()

        if row is None:
            overrides = PersonalAuthorOverrides()
            return {
                "login": login,
                "overrides": overrides.model_dump(),
                "pr_summary_in_description": True,
                "cost_limit_comments_enabled": True,
                "slack_mentions_enabled": False,
                "preferred_marker_style": "full",
                "updated_at": None,
            }

        raw_ov = json.loads(str(row["overrides_json"]))
        overrides = PersonalAuthorOverrides.model_validate(
            raw_ov if isinstance(raw_ov, dict) else {}
        )
        return {
            "login": login,
            "overrides": overrides.model_dump(),
            "pr_summary_in_description": bool(int(row["pr_summary_in_description"])),
            "cost_limit_comments_enabled": bool(int(row["cost_limit_comments_enabled"])),
            "slack_mentions_enabled": bool(int(row["slack_mentions_enabled"])),
            "preferred_marker_style": str(row["preferred_marker_style"]),
            "updated_at": str(row["updated_at"]),
        }

    def update_preferences(
        self,
        *,
        user_id: str,
        login: str,
        patch: PersonalPreferencesPatch,
    ) -> dict[str, Any]:
        fields_set = patch.model_fields_set
        login_key = login.strip().lower()
        now_iso = _utc_now_iso()

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM personal_author_preferences WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                if existing is None:
                    ov_dict: dict[str, Any] = {}
                    in_desc = True
                    cost_comments = True
                    slack_mentions = False
                    marker_style = "full"
                else:
                    loaded = json.loads(str(existing["overrides_json"]))
                    ov_dict = dict(loaded) if isinstance(loaded, dict) else {}
                    in_desc = bool(int(existing["pr_summary_in_description"]))
                    cost_comments = bool(int(existing["cost_limit_comments_enabled"]))
                    slack_mentions = bool(int(existing["slack_mentions_enabled"]))
                    marker_style = str(existing["preferred_marker_style"])

                for ov_field in (
                    "correctness",
                    "check_run_agents",
                    "detection_mode",
                    "min_comment_severity",
                    "review_draft_prs",
                    "auto_merge_fix_prs",
                    "summarize_prs_on_github",
                ):
                    if ov_field in fields_set:
                        val = getattr(patch, ov_field)
                        if val is None or val == "repo_default":
                            ov_dict.pop(ov_field, None)
                        else:
                            ov_dict[ov_field] = val

                if (
                    "pr_summary_in_description" in fields_set
                    and patch.pr_summary_in_description is not None
                ):
                    in_desc = patch.pr_summary_in_description
                if (
                    "cost_limit_comments_enabled" in fields_set
                    and patch.cost_limit_comments_enabled is not None
                ):
                    cost_comments = patch.cost_limit_comments_enabled
                if (
                    "slack_mentions_enabled" in fields_set
                    and patch.slack_mentions_enabled is not None
                ):
                    slack_mentions = patch.slack_mentions_enabled
                if (
                    "preferred_marker_style" in fields_set
                    and patch.preferred_marker_style is not None
                ):
                    marker_style = patch.preferred_marker_style

                validated_ov = PersonalAuthorOverrides.model_validate(ov_dict)
                conn.execute(
                    """
                    INSERT INTO personal_author_preferences (
                        user_id, login_key, overrides_json,
                        pr_summary_in_description, cost_limit_comments_enabled,
                        slack_mentions_enabled, preferred_marker_style, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        login_key = excluded.login_key,
                        overrides_json = excluded.overrides_json,
                        pr_summary_in_description = excluded.pr_summary_in_description,
                        cost_limit_comments_enabled = excluded.cost_limit_comments_enabled,
                        slack_mentions_enabled = excluded.slack_mentions_enabled,
                        preferred_marker_style = excluded.preferred_marker_style,
                        updated_at = excluded.updated_at
                    """,
                    (
                        user_id,
                        login_key,
                        json.dumps(validated_ov.model_dump()),
                        1 if in_desc else 0,
                        1 if cost_comments else 0,
                        1 if slack_mentions else 0,
                        marker_style,
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        return self.get_preferences(user_id=user_id, login=login)

    def get_author_overrides_map(self) -> dict[str, PersonalAuthorOverrides]:
        """Return ``{github_login_lower: PersonalAuthorOverrides}`` across all users."""
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT login_key, overrides_json FROM personal_author_preferences"
            ).fetchall()
        out: dict[str, PersonalAuthorOverrides] = {}
        for r in rows:
            login_key = str(r["login_key"]).strip().lower()
            if not login_key:
                continue
            raw_ov = json.loads(str(r["overrides_json"]))
            if isinstance(raw_ov, dict):
                out[login_key] = PersonalAuthorOverrides.model_validate(raw_ov)
        return out

    def list_mcp_servers(self, *, user_id: str) -> list[dict[str, Any]]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT server_id, name, transport, url, auth_token_env,
                       allowed_tools_json, enabled, created_at
                FROM personal_mcp_servers
                WHERE user_id = ?
                ORDER BY created_at ASC, name ASC
                """,
                (user_id,),
            ).fetchall()
        return [
            {
                "server_id": str(r["server_id"]),
                "name": str(r["name"]),
                "transport": str(r["transport"]),
                "url": str(r["url"]),
                "auth_token_env": (
                    str(r["auth_token_env"]) if r["auth_token_env"] is not None else None
                ),
                "allowed_tools": list(json.loads(str(r["allowed_tools_json"]))),
                "enabled": bool(int(r["enabled"])),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def add_mcp_server(
        self,
        *,
        user_id: str,
        payload: CreatePersonalMcpServerRequest,
    ) -> dict[str, Any]:
        validated_url = validate_digest_webhook_url(
            payload.url,
            allow_private_hosts=self._allow_private_mcp_hosts,
            resolve_dns=self._resolve_mcp_dns,
        )
        server_id = str(uuid.uuid4())
        now_iso = _utc_now_iso()

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM personal_mcp_servers WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                if cnt_row is not None and int(cnt_row["cnt"]) >= MAX_PERSONAL_MCP_SERVERS:
                    conn.execute("ROLLBACK")
                    raise ValueError(
                        f"Maximum of {MAX_PERSONAL_MCP_SERVERS} personal MCP servers reached."
                    )
                dup = conn.execute(
                    "SELECT server_id FROM personal_mcp_servers WHERE user_id = ? AND name = ?",
                    (user_id, payload.name),
                ).fetchone()
                if dup is not None:
                    conn.execute("ROLLBACK")
                    raise ValueError(f"Personal MCP server {payload.name!r} already exists.")
                conn.execute(
                    """
                    INSERT INTO personal_mcp_servers (
                        server_id, user_id, name, transport, url,
                        auth_token_env, allowed_tools_json, enabled, created_at
                    ) VALUES (?, ?, ?, 'streamable-http', ?, ?, ?, ?, ?)
                    """,
                    (
                        server_id,
                        user_id,
                        payload.name,
                        validated_url,
                        payload.auth_token_env,
                        json.dumps(payload.allowed_tools),
                        1 if payload.enabled else 0,
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        return {
            "server_id": server_id,
            "name": payload.name,
            "transport": "streamable-http",
            "url": validated_url,
            "auth_token_env": payload.auth_token_env,
            "allowed_tools": list(payload.allowed_tools),
            "enabled": payload.enabled,
            "created_at": now_iso,
        }

    def set_mcp_server_enabled(
        self,
        *,
        user_id: str,
        server_id: str,
        enabled: bool,
    ) -> dict[str, Any] | None:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE personal_mcp_servers
                    SET enabled = ?
                    WHERE server_id = ? AND user_id = ?
                    """,
                    (1 if enabled else 0, server_id, user_id),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    return None
                row = conn.execute(
                    """
                    SELECT server_id, name, transport, url, auth_token_env,
                           allowed_tools_json, enabled, created_at
                    FROM personal_mcp_servers
                    WHERE server_id = ? AND user_id = ?
                    """,
                    (server_id, user_id),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        assert row is not None
        return {
            "server_id": str(row["server_id"]),
            "name": str(row["name"]),
            "transport": str(row["transport"]),
            "url": str(row["url"]),
            "auth_token_env": (
                str(row["auth_token_env"]) if row["auth_token_env"] is not None else None
            ),
            "allowed_tools": list(json.loads(str(row["allowed_tools_json"]))),
            "enabled": bool(int(row["enabled"])),
            "created_at": str(row["created_at"]),
        }

    def delete_mcp_server(self, *, user_id: str, server_id: str) -> bool:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "DELETE FROM personal_mcp_servers WHERE server_id = ? AND user_id = ?",
                    (server_id, user_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return cur.rowcount > 0

    def list_connected_apps(self, *, user_id: str) -> dict[str, dict[str, Any] | None]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT provider, external_handle, workspace_domain, linked_at
                FROM personal_connected_apps
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchall()
        result: dict[str, dict[str, Any] | None] = {
            "slack": None,
            "jira": None,
            "linear": None,
        }
        for r in rows:
            prov = str(r["provider"])
            if prov in result:
                result[prov] = {
                    "provider": prov,
                    "external_handle": str(r["external_handle"]),
                    "workspace_domain": str(r["workspace_domain"]),
                    "linked_at": str(r["linked_at"]),
                }
        return result

    def link_connected_app(
        self,
        *,
        user_id: str,
        provider: ConnectedAppProvider,
        payload: LinkConnectedAppRequest,
    ) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO personal_connected_apps (
                        user_id, provider, external_handle, workspace_domain, linked_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, provider) DO UPDATE SET
                        external_handle = excluded.external_handle,
                        workspace_domain = excluded.workspace_domain,
                        linked_at = excluded.linked_at
                    """,
                    (
                        user_id,
                        provider,
                        payload.external_handle,
                        payload.workspace_domain,
                        now_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "provider": provider,
            "external_handle": payload.external_handle,
            "workspace_domain": payload.workspace_domain,
            "linked_at": now_iso,
        }

    def unlink_connected_app(
        self,
        *,
        user_id: str,
        provider: ConnectedAppProvider,
    ) -> bool:
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "DELETE FROM personal_connected_apps WHERE user_id = ? AND provider = ?",
                    (user_id, provider),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return cur.rowcount > 0


class LazyPersonalSettingsHolder:
    """Defers SQLite file creation until a `/api/v1/personal` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: PersonalSettingsStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> PersonalSettingsStore:
        if self._store is None:
            db_path = (
                self._settings.resolved_platform_auth_db_path().parent / "personal_settings.db"
            )
            self._store = PersonalSettingsStore(db_path)
        return self._store


def _require_self_read(
    runtime: PlatformAuthRuntime,
    request: Request,
) -> AuthenticatedPrincipal:
    principal = runtime.authenticate_request(request)
    if principal.auth_method == "api_key" and not principal.has_scope("settings:read"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key requires 'settings:read' scope.",
        )
    return principal


def _require_self_write(
    runtime: PlatformAuthRuntime,
    request: Request,
) -> AuthenticatedPrincipal:
    principal = runtime.authenticate_request(request)
    if principal.auth_method == "api_key" and not principal.has_scope("settings:write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key requires 'settings:write' scope to modify personal settings.",
        )
    return principal


class TogglePersonalMcpRequest(BaseModel):
    """Enable or disable one personal MCP server."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


def build_personal_settings_router(
    runtime: PlatformAuthRuntime,
    holder: LazyPersonalSettingsHolder,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/personal` user-scoped personal settings router."""
    router = APIRouter(prefix="/api/v1/personal", tags=["personal-settings"])

    @router.get("/settings")
    async def get_my_personal_settings(request: Request) -> dict[str, Any]:
        principal = _require_self_read(runtime, request)
        uid = principal.user.user_id
        return {
            "preferences": holder.store.get_preferences(
                user_id=uid,
                login=principal.user.login,
            ),
            "summary_markers": _summary_markers_payload(),
            "mcp_servers": holder.store.list_mcp_servers(user_id=uid),
            "connected_apps": holder.store.list_connected_apps(user_id=uid),
        }

    @router.patch("/settings")
    async def update_my_personal_settings(
        payload: PersonalPreferencesPatch,
        request: Request,
    ) -> dict[str, Any]:
        principal = _require_self_write(runtime, request)
        prefs = holder.store.update_preferences(
            user_id=principal.user.user_id,
            login=principal.user.login,
            patch=payload,
        )
        if event_bus is not None:
            event_bus.publish(
                "personal.preferences_updated",
                {"user": principal.user.login},
            )
        return {"preferences": prefs}

    @router.get("/mcp-servers")
    async def list_my_personal_mcp_servers(request: Request) -> dict[str, Any]:
        principal = _require_self_read(runtime, request)
        return {"mcp_servers": holder.store.list_mcp_servers(user_id=principal.user.user_id)}

    @router.post("/mcp-servers", status_code=status.HTTP_201_CREATED)
    async def create_my_personal_mcp_server(
        payload: CreatePersonalMcpServerRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = _require_self_write(runtime, request)
        try:
            created = holder.store.add_mcp_server(
                user_id=principal.user.user_id,
                payload=payload,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return {"mcp_server": created}

    @router.patch("/mcp-servers/{server_id}")
    async def toggle_my_personal_mcp_server(
        server_id: str,
        payload: TogglePersonalMcpRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = _require_self_write(runtime, request)
        updated = holder.store.set_mcp_server_enabled(
            user_id=principal.user.user_id,
            server_id=server_id,
            enabled=payload.enabled,
        )
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Personal MCP server not found.",
            )
        return {"mcp_server": updated}

    @router.delete("/mcp-servers/{server_id}")
    async def delete_my_personal_mcp_server(
        server_id: str,
        request: Request,
    ) -> dict[str, Any]:
        principal = _require_self_write(runtime, request)
        deleted = holder.store.delete_mcp_server(
            user_id=principal.user.user_id,
            server_id=server_id,
        )
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Personal MCP server not found.",
            )
        return {"status": "deleted", "server_id": server_id}

    @router.put("/connected-apps/{provider}")
    async def link_my_connected_app(
        provider: ConnectedAppProvider,
        payload: LinkConnectedAppRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = _require_self_write(runtime, request)
        linked = holder.store.link_connected_app(
            user_id=principal.user.user_id,
            provider=provider,
            payload=payload,
        )
        return {"connected_app": linked}

    @router.delete("/connected-apps/{provider}")
    async def unlink_my_connected_app(
        provider: ConnectedAppProvider,
        request: Request,
    ) -> dict[str, Any]:
        principal = _require_self_write(runtime, request)
        removed = holder.store.unlink_connected_app(
            user_id=principal.user.user_id,
            provider=provider,
        )
        if not removed:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No linked {provider} account found.",
            )
        return {"status": "unlinked", "provider": provider}

    return router
