"""Workspace Profile, Connections, Model Providers, and Digest Settings API (OP-211).

Provides the `/api/v1/workspace` administrative and read-only endpoints powering
OpenRabbit's Workspace, Connections, Model Providers, and Scoped API Keys UI:
- Enforces ``settings:read`` for inspection and ``settings:write`` + ``admin``
  role for mutations.
- Never accepts or returns raw secrets: model API keys, Jira/Linear tokens, and
  Slack/Discord webhook URLs are referenced strictly by validated environment
  variable names (``^[A-Za-z_][A-Za-z0-9_]{0,127}$``) and reported only via
  boolean ``*_present`` readiness flags.
- Restricts Web-registered Shared Workspace MCP servers to ``streamable-http``
  over ``https://`` with SSRF host validation (never arbitrary ``stdio`` shell
  commands over HTTP).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from analytics.dora_digests import validate_digest_webhook_url
from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import (
    ALL_API_KEY_SCOPES,
    DigestCadence,
    DigestSettings,
    KnowledgeConnectorsSettings,
    KnowledgeSettings,
    McpServerSettings,
    ModelSettings,
)
from configs.settings import Settings, validate_no_inline_secrets
from github_ import GitHubAppCredentialsStore
from knowledge.registry import build_connector_registry

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_CONTROL_NO_NL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SINGLE_LINE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,80}$")
MAX_WORKSPACE_MCP_SERVERS = 25


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clean_line(value: str, *, max_len: int = 160) -> str:
    cleaned = _SINGLE_LINE_CONTROL_RE.sub("", value or "").strip()
    return cleaned[:max_len]


def _validate_env_identifier(value: str, *, field_label: str) -> str:
    stripped = value.strip()
    if not _ENV_VAR_RE.fullmatch(stripped):
        raise ValueError(
            f"{field_label} must be an environment variable identifier "
            "(e.g. OPENAI_API_KEY), never an inline secret or URL"
        )
    return stripped


class WorkspaceProfilePatch(BaseModel):
    """Partial update for workspace profile, reporting window, and global instructions."""

    model_config = ConfigDict(extra="forbid")

    workspace_name: str | None = Field(default=None, min_length=1, max_length=120)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    reporting_boundary_weekday: int | None = Field(default=None, ge=0, le=6)
    reporting_boundary_hour: int | None = Field(default=None, ge=0, le=23)
    custom_agent_instructions: str | None = Field(default=None, max_length=4000)
    include_external_contributors: bool | None = None

    @field_validator("workspace_name", "timezone")
    @classmethod
    def _clean_optional_line(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _clean_line(value, max_len=120)
        if not cleaned:
            raise ValueError("Field cannot be blank")
        return cleaned

    @field_validator("custom_agent_instructions")
    @classmethod
    def _clean_multiline(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _CONTROL_NO_NL_RE.sub("", value).strip()[:4000]


class ModelProviderUpdateRequest(BaseModel):
    """Update active workspace LLM provider configuration (env-only secret reference)."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=64)
    model_name: str = Field(min_length=1, max_length=160)
    base_model: str = Field(default="qwen2.5-coder:7b-instruct", min_length=1, max_length=160)
    base_url: str | None = Field(default=None, max_length=300)
    api_key_env: str = Field(default="OPENAI_API_KEY", min_length=1, max_length=128)

    @field_validator("api_key_env")
    @classmethod
    def _check_api_key_env(cls, value: str) -> str:
        return _validate_env_identifier(value, field_label="api_key_env")


class WorkspaceConnectorsUpdateRequest(BaseModel):
    """Update shared workspace Jira, Linear, Web Search, and MCP connector toggles."""

    model_config = ConfigDict(extra="forbid")

    mcp_enabled: bool = False
    web_search_enabled: bool = False
    web_search_mcp_server: str | None = Field(default=None, max_length=64)
    web_search_allow_private_code_queries: bool = False
    jira_enabled: bool = False
    jira_base_url: str | None = Field(default=None, max_length=300)
    jira_token_env: str = Field(default="JIRA_API_TOKEN", min_length=1, max_length=128)
    jira_write_enabled: bool = False
    linear_enabled: bool = False
    linear_token_env: str = Field(default="LINEAR_API_KEY", min_length=1, max_length=128)
    linear_write_enabled: bool = False

    @field_validator("jira_token_env")
    @classmethod
    def _check_jira_env(cls, value: str) -> str:
        return _validate_env_identifier(value, field_label="jira_token_env")

    @field_validator("linear_token_env")
    @classmethod
    def _check_linear_env(cls, value: str) -> str:
        return _validate_env_identifier(value, field_label="linear_token_env")


class CreateWorkspaceMcpServerRequest(BaseModel):
    """Register a Shared Workspace Streamable HTTP MCP server over HTTPS."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=8, max_length=512)
    auth_token_env: str | None = Field(default=None, max_length=128)
    allowed_tools: list[str] = Field(default_factory=list, max_length=50)
    timeout_seconds: int = Field(default=10, ge=1, le=120)

    @field_validator("auth_token_env")
    @classmethod
    def _check_auth_token_env(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return _validate_env_identifier(value, field_label="auth_token_env")

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        cleaned = _clean_line(value, max_len=64)
        if not cleaned or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", cleaned):
            raise ValueError(
                "Workspace MCP server name must be alphanumeric (with optional '_', '.', '-')"
            )
        return cleaned

    @field_validator("allowed_tools")
    @classmethod
    def _check_tools(cls, values: list[str]) -> list[str]:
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


class WorkspaceDigestsUpdateRequest(BaseModel):
    """Update scheduled DORA & Executive Status Slack/Discord digest configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    cadence: DigestCadence = "weekly"
    day_of_week: int = Field(default=0, ge=0, le=6)
    hour_utc: int = Field(default=9, ge=0, le=23)
    slack_webhook_url_env: str = Field(
        default="OPENRABBIT_SLACK_WEBHOOK_URL", min_length=1, max_length=128
    )
    discord_webhook_url_env: str = Field(
        default="OPENRABBIT_DISCORD_WEBHOOK_URL", min_length=1, max_length=128
    )
    include_dora: bool = True
    include_pr_velocity: bool = True
    include_executive_status: bool = True

    @field_validator("slack_webhook_url_env")
    @classmethod
    def _check_slack_env(cls, value: str) -> str:
        return _validate_env_identifier(value, field_label="slack_webhook_url_env")

    @field_validator("discord_webhook_url_env")
    @classmethod
    def _check_discord_env(cls, value: str) -> str:
        return _validate_env_identifier(value, field_label="discord_webhook_url_env")


_DEFAULT_PROFILE: dict[str, Any] = {
    "workspace_name": "OpenRabbit Workspace",
    "timezone": "UTC",
    "reporting_boundary_weekday": 0,
    "reporting_boundary_hour": 9,
    "custom_agent_instructions": "",
    "include_external_contributors": True,
}


class WorkspaceConnectionsStore:
    """SQLite persistence for workspace profile, model provider, connectors, and digests."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        initial_settings: Settings | None = None,
        allow_private_hosts: bool = False,
        resolve_dns: bool = False,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initial_settings = initial_settings or Settings()
        self._allow_private_hosts = allow_private_hosts
        self._resolve_dns = resolve_dns
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS workspace_runtime_config (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    profile_json TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    connectors_json TEXT NOT NULL,
                    digests_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """)
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT singleton_id FROM workspace_runtime_config WHERE singleton_id = 1"
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO workspace_runtime_config (
                            singleton_id, profile_json, model_json,
                            connectors_json, digests_json, updated_at
                        ) VALUES (1, ?, ?, ?, ?, ?)
                        """,
                        (
                            json.dumps(_DEFAULT_PROFILE),
                            json.dumps(self._initial_settings.model.model_dump()),
                            json.dumps(self._initial_settings.knowledge.connectors.model_dump()),
                            json.dumps(self._initial_settings.digests.model_dump()),
                            _utc_now_iso(),
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def _load_row(
        self,
        conn: sqlite3.Connection,
    ) -> tuple[dict[str, Any], ModelSettings, KnowledgeConnectorsSettings, DigestSettings, str]:
        row = conn.execute(
            "SELECT * FROM workspace_runtime_config WHERE singleton_id = 1"
        ).fetchone()
        assert row is not None
        raw_prof = json.loads(str(row["profile_json"]))
        prof = {**_DEFAULT_PROFILE, **(raw_prof if isinstance(raw_prof, dict) else {})}
        model_cfg = ModelSettings.model_validate(json.loads(str(row["model_json"])))
        conn_cfg = KnowledgeConnectorsSettings.model_validate(
            json.loads(str(row["connectors_json"]))
        )
        digest_cfg = DigestSettings.model_validate(json.loads(str(row["digests_json"])))
        return prof, model_cfg, conn_cfg, digest_cfg, str(row["updated_at"])

    def build_overview(
        self,
        *,
        github_app_summary: dict[str, Any],
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        source_env = env if env is not None else dict(os.environ)
        with contextlib.closing(self._connect()) as conn:
            prof, model_cfg, conn_cfg, digest_cfg, updated_at = self._load_row(conn)

        effective_settings = Settings(
            model=model_cfg,
            knowledge=KnowledgeSettings(connectors=conn_cfg),
            digests=digest_cfg,
        )
        health_rows = [
            {
                "name": item.name,
                "enabled": item.enabled,
                "available": item.available,
                "source_kind": item.source_kind.value,
                "reason": item.reason,
            }
            for item in build_connector_registry(effective_settings).check_health(env=source_env)
        ]

        model_key_present = (
            True
            if model_cfg.provider == "ollama"
            else bool((source_env.get(model_cfg.api_key_env) or "").strip())
        )
        slack_present = bool((source_env.get(digest_cfg.slack_webhook_url_env) or "").strip())
        discord_present = bool((source_env.get(digest_cfg.discord_webhook_url_env) or "").strip())
        jira_token_present = bool((source_env.get(conn_cfg.jira.token_env) or "").strip())
        linear_token_present = bool((source_env.get(conn_cfg.linear.token_env) or "").strip())

        return {
            "updated_at": updated_at,
            "profile": prof,
            "github_app": {
                **github_app_summary,
                "setup_path": "/github-app/setup",
                "manifest_path": "/github-app/manifest",
            },
            "model": {
                **model_cfg.model_dump(),
                "api_key_present": model_key_present,
            },
            "connectors": {
                "mcp": conn_cfg.mcp.model_dump(),
                "web_search": conn_cfg.web_search.model_dump(),
                "jira": {
                    **conn_cfg.jira.model_dump(),
                    "token_present": jira_token_present,
                },
                "linear": {
                    **conn_cfg.linear.model_dump(),
                    "token_present": linear_token_present,
                },
                "health": health_rows,
            },
            "digests": {
                "enabled": digest_cfg.enabled,
                "cadence": digest_cfg.cadence,
                "day_of_week": digest_cfg.day_of_week,
                "hour_utc": digest_cfg.hour_utc,
                "slack_webhook_url_env": digest_cfg.slack_webhook_url_env,
                "slack_webhook_present": slack_present,
                "discord_webhook_url_env": digest_cfg.discord_webhook_url_env,
                "discord_webhook_present": discord_present,
                "include_dora": digest_cfg.include_dora,
                "include_pr_velocity": digest_cfg.include_pr_velocity,
                "include_executive_status": digest_cfg.include_executive_status,
            },
            "available_scopes": list(ALL_API_KEY_SCOPES),
        }

    def update_profile(self, patch: WorkspaceProfilePatch) -> dict[str, Any]:
        fields_set = patch.model_fields_set
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                prof, _, _, _, _ = self._load_row(conn)
                for key in (
                    "workspace_name",
                    "timezone",
                    "reporting_boundary_weekday",
                    "reporting_boundary_hour",
                    "custom_agent_instructions",
                    "include_external_contributors",
                ):
                    if key in fields_set:
                        val = getattr(patch, key)
                        if val is not None:
                            prof[key] = val
                conn.execute(
                    """
                    UPDATE workspace_runtime_config
                    SET profile_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(prof), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return prof

    def update_model_provider(
        self,
        payload: ModelProviderUpdateRequest,
    ) -> dict[str, Any]:
        base_url = (
            payload.base_url.strip() if (payload.base_url and payload.base_url.strip()) else None
        )
        if base_url is not None:
            validate_digest_webhook_url(
                base_url,
                allow_private_hosts=self._allow_private_hosts,
                resolve_dns=self._resolve_dns,
            )
        raw_model = {
            "provider": payload.provider,
            "model_name": payload.model_name.strip(),
            "base_model": payload.base_model.strip(),
            "base_url": base_url,
            "api_key_env": payload.api_key_env,
        }
        validate_no_inline_secrets({"model": raw_model})
        validated = ModelSettings.model_validate(raw_model)

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE workspace_runtime_config
                    SET model_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(validated.model_dump()), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return validated.model_dump()

    def update_connectors(
        self,
        payload: WorkspaceConnectorsUpdateRequest,
    ) -> dict[str, Any]:
        jira_url = (
            payload.jira_base_url.strip()
            if (payload.jira_base_url and payload.jira_base_url.strip())
            else None
        )
        if jira_url is not None:
            validate_digest_webhook_url(
                jira_url,
                allow_private_hosts=self._allow_private_hosts,
                resolve_dns=self._resolve_dns,
            )

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, _, conn_cfg, _, _ = self._load_row(conn)
                conn_dict = conn_cfg.model_dump()
                conn_dict["mcp"]["enabled"] = payload.mcp_enabled
                conn_dict["web_search"]["enabled"] = payload.web_search_enabled
                conn_dict["web_search"]["mcp_server"] = (
                    payload.web_search_mcp_server.strip()
                    if (payload.web_search_mcp_server and payload.web_search_mcp_server.strip())
                    else None
                )
                conn_dict["web_search"][
                    "allow_private_code_queries"
                ] = payload.web_search_allow_private_code_queries
                conn_dict["jira"]["enabled"] = payload.jira_enabled
                conn_dict["jira"]["base_url"] = jira_url
                conn_dict["jira"]["token_env"] = payload.jira_token_env
                conn_dict["jira"]["write_enabled"] = payload.jira_write_enabled
                conn_dict["linear"]["enabled"] = payload.linear_enabled
                conn_dict["linear"]["token_env"] = payload.linear_token_env
                conn_dict["linear"]["write_enabled"] = payload.linear_write_enabled

                validate_no_inline_secrets({"knowledge": {"connectors": conn_dict}})
                validated = KnowledgeConnectorsSettings.model_validate(conn_dict)
                conn.execute(
                    """
                    UPDATE workspace_runtime_config
                    SET connectors_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(validated.model_dump()), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return validated.model_dump()

    def add_workspace_mcp_server(
        self,
        payload: CreateWorkspaceMcpServerRequest,
    ) -> dict[str, Any]:
        validated_url = validate_digest_webhook_url(
            payload.url,
            allow_private_hosts=self._allow_private_hosts,
            resolve_dns=self._resolve_dns,
        )
        new_server = McpServerSettings(
            name=payload.name,
            transport="streamable-http",
            url=validated_url,
            auth_token_env=payload.auth_token_env,
            allowed_tools=payload.allowed_tools,
            timeout_seconds=payload.timeout_seconds,
        )

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, _, conn_cfg, _, _ = self._load_row(conn)
                existing_servers = list(conn_cfg.mcp.servers)
                if len(existing_servers) >= MAX_WORKSPACE_MCP_SERVERS:
                    conn.execute("ROLLBACK")
                    raise ValueError(
                        f"Maximum of {MAX_WORKSPACE_MCP_SERVERS} workspace MCP servers reached."
                    )
                if any(s.name.lower() == new_server.name.lower() for s in existing_servers):
                    conn.execute("ROLLBACK")
                    raise ValueError(f"Workspace MCP server {new_server.name!r} already exists.")
                existing_servers.append(new_server)
                conn_dict = conn_cfg.model_dump()
                conn_dict["mcp"]["servers"] = [s.model_dump() for s in existing_servers]
                conn_dict["mcp"]["enabled"] = True
                validated = KnowledgeConnectorsSettings.model_validate(conn_dict)
                conn.execute(
                    """
                    UPDATE workspace_runtime_config
                    SET connectors_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(validated.model_dump()), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return new_server.model_dump()

    def remove_workspace_mcp_server(self, server_name: str) -> bool:
        target = server_name.strip().lower()
        if not target:
            return False
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, _, conn_cfg, _, _ = self._load_row(conn)
                kept = [s for s in conn_cfg.mcp.servers if s.name.lower() != target]
                if len(kept) == len(conn_cfg.mcp.servers):
                    conn.execute("ROLLBACK")
                    return False
                conn_dict = conn_cfg.model_dump()
                conn_dict["mcp"]["servers"] = [s.model_dump() for s in kept]
                validated = KnowledgeConnectorsSettings.model_validate(conn_dict)
                conn.execute(
                    """
                    UPDATE workspace_runtime_config
                    SET connectors_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(validated.model_dump()), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return True

    def update_digests(self, payload: WorkspaceDigestsUpdateRequest) -> dict[str, Any]:
        raw_digests = payload.model_dump()
        validate_no_inline_secrets({"digests": raw_digests})
        validated = DigestSettings.model_validate(raw_digests)

        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE workspace_runtime_config
                    SET digests_json = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (json.dumps(validated.model_dump()), _utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return validated.model_dump()


class LazyWorkspaceStoreHolder:
    """Defers SQLite file creation until a `/api/v1/workspace` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: WorkspaceConnectionsStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> WorkspaceConnectionsStore:
        if self._store is None:
            db_path = (
                self._settings.resolved_platform_auth_db_path().parent / "workspace_connections.db"
            )
            self._store = WorkspaceConnectionsStore(
                db_path,
                initial_settings=self._settings,
            )
        return self._store


def build_workspace_router(
    runtime: PlatformAuthRuntime,
    holder: LazyWorkspaceStoreHolder,
    creds_store: GitHubAppCredentialsStore,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/workspace` administrative settings & connections router."""
    router = APIRouter(prefix="/api/v1/workspace", tags=["workspace"])
    require_read = runtime.require_scope("settings:read")
    require_write = runtime.require_scope("settings:write")

    def _require_admin_write(request: Request) -> str:
        principal = require_write(request)
        if not principal.has_role("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin role is required to modify workspace configuration.",
            )
        return principal.user.login

    @router.get("/overview")
    async def get_workspace_overview(request: Request) -> dict[str, Any]:
        require_read(request)
        return holder.store.build_overview(
            github_app_summary=creds_store.load_summary(),
            env=runtime.env,
        )

    @router.patch("/profile")
    async def patch_workspace_profile(
        payload: WorkspaceProfilePatch,
        request: Request,
    ) -> dict[str, Any]:
        actor = _require_admin_write(request)
        profile = holder.store.update_profile(payload)
        if event_bus is not None:
            event_bus.publish("workspace.profile_updated", {"actor": actor})
        return {"profile": profile}

    @router.put("/model-provider")
    async def put_workspace_model_provider(
        payload: ModelProviderUpdateRequest,
        request: Request,
    ) -> dict[str, Any]:
        actor = _require_admin_write(request)
        try:
            updated = holder.store.update_model_provider(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        if event_bus is not None:
            event_bus.publish(
                "workspace.model_updated",
                {"actor": actor, "provider": updated["provider"]},
            )
        return {"model": updated}

    @router.put("/connectors")
    async def put_workspace_connectors(
        payload: WorkspaceConnectorsUpdateRequest,
        request: Request,
    ) -> dict[str, Any]:
        actor = _require_admin_write(request)
        try:
            updated = holder.store.update_connectors(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        if event_bus is not None:
            event_bus.publish("workspace.connectors_updated", {"actor": actor})
        return {"connectors": updated}

    @router.post("/mcp-servers", status_code=status.HTTP_201_CREATED)
    async def create_workspace_mcp_server(
        payload: CreateWorkspaceMcpServerRequest,
        request: Request,
    ) -> dict[str, Any]:
        actor = _require_admin_write(request)
        try:
            created = holder.store.add_workspace_mcp_server(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        if event_bus is not None:
            event_bus.publish(
                "workspace.mcp_server_added",
                {"actor": actor, "name": created["name"]},
            )
        return {"mcp_server": created}

    @router.delete("/mcp-servers/{server_name}")
    async def delete_workspace_mcp_server(
        server_name: str,
        request: Request,
    ) -> dict[str, Any]:
        actor = _require_admin_write(request)
        removed = holder.store.remove_workspace_mcp_server(server_name)
        if not removed:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workspace MCP server not found.",
            )
        if event_bus is not None:
            event_bus.publish(
                "workspace.mcp_server_removed",
                {"actor": actor, "name": server_name},
            )
        return {"status": "removed", "name": server_name}

    @router.put("/digests")
    async def put_workspace_digests(
        payload: WorkspaceDigestsUpdateRequest,
        request: Request,
    ) -> dict[str, Any]:
        actor = _require_admin_write(request)
        try:
            updated = holder.store.update_digests(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        if event_bus is not None:
            event_bus.publish("workspace.digests_updated", {"actor": actor})
        return {"digests": updated}

    return router
