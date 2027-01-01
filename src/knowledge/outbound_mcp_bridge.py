"""Personal user-scoped and Shared Workspace Outbound MCP runtime bridge (OP-224).

Resolves Shared Workspace Streamable HTTP MCP servers alongside strictly
PR-author-scoped Personal Outbound MCP servers (`PersonalSettingsStore` +
`PlatformAuthStore`) and fetches untrusted review context over HTTPS JSON-RPC
2.0 with connect-time SSRF validation, `follow_redirects=False`, environment-only
bearer token resolution, and secret redaction.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
from collections.abc import Coroutine, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from analytics.dora_digests import validate_digest_webhook_url
from configs.settings import Settings
from knowledge.connectors import (
    KnowledgeConnectorHealth,
    KnowledgeConnectorRequest,
    KnowledgeItem,
    KnowledgeSourceKind,
    normalize_knowledge_items,
    sanitize_knowledge_text,
)
from knowledge.mcp_runtime import McpServerHealth, mcp_sdk_available

OutboundMcpScope = Literal["workspace", "personal"]

MCP_OUTBOUND_PROTOCOL_VERSION = "2025-03-26"
MCP_SESSION_HEADER = "Mcp-Session-Id"
MAX_OUTBOUND_MCP_RESPONSE_BYTES = 262_144
MAX_AUTO_READONLY_TOOLS = 3


def _redact_secrets(text: str) -> str:
    from security_engine.secrets import redact_secrets_in_text

    return redact_secrets_in_text(text)


@dataclass(frozen=True)
class ResolvedOutboundMcpServer:
    """One resolved Shared Workspace or PR-author-scoped Personal HTTPS MCP server."""

    name: str
    scope: OutboundMcpScope
    url: str
    owner_login: str | None = None
    auth_token_env: str | None = None
    allowed_tools: tuple[str, ...] = ()
    timeout_seconds: int = 10

    @property
    def provider_label(self) -> str:
        if self.scope == "personal" and self.owner_login:
            return f"personal_mcp:{self.owner_login}:{self.name}"
        return f"workspace_mcp:{self.name}"


def extract_pr_author_login(
    pr_payload: Any,
    *,
    skip_authors: Sequence[str] = (),
) -> str | None:
    """Return the pull request author login unless suppressed by `skip_authors`."""
    pr = getattr(pr_payload, "pull_request", None)
    user = getattr(pr, "user", None)
    raw_login = getattr(user, "login", None)
    if not isinstance(raw_login, str):
        return None
    cleaned = raw_login.strip()
    if not cleaned:
        return None
    skipped_set = {item.strip().lower() for item in skip_authors if item and item.strip()}
    if cleaned.lower() in skipped_set:
        return None
    return cleaned


def _load_workspace_db_mcp_servers(settings: Settings) -> list[ResolvedOutboundMcpServer]:
    state_dir = settings.resolved_platform_auth_db_path().parent
    ws_db = state_dir / "workspace_connections.db"
    if not ws_db.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(ws_db)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT connectors_json FROM workspace_runtime_config WHERE singleton_id = 1"
            ).fetchone()
    except sqlite3.Error:
        return []
    if row is None:
        return []
    try:
        parsed = json.loads(str(row["connectors_json"]))
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, Mapping):
        return []
    mcp_cfg = parsed.get("mcp")
    if not isinstance(mcp_cfg, Mapping) or not bool(mcp_cfg.get("enabled", False)):
        return []
    raw_servers = mcp_cfg.get("servers")
    if not isinstance(raw_servers, list):
        return []

    resolved: list[ResolvedOutboundMcpServer] = []
    for entry in raw_servers:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("transport") or "").strip() != "streamable-http":
            continue
        url = str(entry.get("url") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not name or not url.lower().startswith("https://"):
            continue
        raw_tools = entry.get("allowed_tools")
        tools = (
            tuple(str(t).strip() for t in raw_tools if isinstance(t, str) and t.strip())
            if isinstance(raw_tools, list)
            else ()
        )
        raw_auth_env = entry.get("auth_token_env")
        auth_env = (
            str(raw_auth_env).strip()
            if isinstance(raw_auth_env, str) and raw_auth_env.strip()
            else None
        )
        raw_timeout = entry.get("timeout_seconds", 10)
        timeout_sec = (
            max(1, min(120, int(raw_timeout)))
            if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool)
            else 10
        )
        resolved.append(
            ResolvedOutboundMcpServer(
                name=name,
                scope="workspace",
                url=url,
                owner_login=None,
                auth_token_env=auth_env,
                allowed_tools=tools,
                timeout_seconds=timeout_sec,
            )
        )
    return resolved


def _load_personal_db_mcp_servers_for_author(
    settings: Settings,
    *,
    pr_author: str,
) -> list[ResolvedOutboundMcpServer]:
    author_key = pr_author.strip().lower()
    if not author_key:
        return []
    auth_db = settings.resolved_platform_auth_db_path()
    personal_db = auth_db.parent / "personal_settings.db"
    if not auth_db.is_file() or not personal_db.is_file():
        return []

    try:
        with contextlib.closing(sqlite3.connect(auth_db)) as conn:
            conn.row_factory = sqlite3.Row
            user_row = conn.execute(
                """
                SELECT user_id, login, disabled
                FROM platform_users
                WHERE login_key = ?
                """,
                (author_key,),
            ).fetchone()
    except sqlite3.Error:
        return []

    if user_row is None or bool(int(user_row["disabled"])):
        return []
    matched_user_id = str(user_row["user_id"])
    canonical_login = str(user_row["login"])

    try:
        with contextlib.closing(sqlite3.connect(personal_db)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT name, transport, url, auth_token_env, allowed_tools_json
                FROM personal_mcp_servers
                WHERE user_id = ? AND enabled = 1
                ORDER BY created_at ASC, name ASC
                """,
                (matched_user_id,),
            ).fetchall()
    except sqlite3.Error:
        return []

    resolved: list[ResolvedOutboundMcpServer] = []
    for row in rows:
        if str(row["transport"] or "").strip() != "streamable-http":
            continue
        name = str(row["name"] or "").strip()
        url = str(row["url"] or "").strip()
        if not name or not url.lower().startswith("https://"):
            continue
        raw_env = row["auth_token_env"]
        auth_env = str(raw_env).strip() if isinstance(raw_env, str) and raw_env.strip() else None
        try:
            loaded_tools = json.loads(str(row["allowed_tools_json"] or "[]"))
        except (ValueError, TypeError):
            loaded_tools = []
        tools = (
            tuple(str(t).strip() for t in loaded_tools if isinstance(t, str) and t.strip())
            if isinstance(loaded_tools, list)
            else ()
        )
        resolved.append(
            ResolvedOutboundMcpServer(
                name=name,
                scope="personal",
                url=url,
                owner_login=canonical_login,
                auth_token_env=auth_env,
                allowed_tools=tools,
                timeout_seconds=settings.knowledge.connectors.mcp.timeout_seconds,
            )
        )
    return resolved


def resolve_outbound_mcp_servers(
    settings: Settings,
    *,
    pr_author: str | None = None,
    include_config_http_fallback: bool = True,
) -> list[ResolvedOutboundMcpServer]:
    """Resolve active Shared Workspace and PR-author-scoped Personal HTTPS MCP servers."""
    servers: list[ResolvedOutboundMcpServer] = []
    seen_workspace_names: set[str] = set()

    # 1. Config-defined streamable-http servers when either auth_token_env is used
    #    or the optional `mcp` Python SDK is absent (so native httpx handles them).
    mcp_cfg = settings.knowledge.connectors.mcp
    if include_config_http_fallback and mcp_cfg.enabled:
        sdk_installed = mcp_sdk_available()
        for srv in mcp_cfg.servers:
            if srv.transport != "streamable-http" or not srv.url:
                continue
            if not srv.url.lower().startswith("https://"):
                continue
            if sdk_installed and srv.auth_token_env is None:
                # Handled by McpConnectorRuntime; record name to prevent duplicate calls
                seen_workspace_names.add(srv.name.lower())
                continue
            seen_workspace_names.add(srv.name.lower())
            servers.append(
                ResolvedOutboundMcpServer(
                    name=srv.name,
                    scope="workspace",
                    url=srv.url,
                    owner_login=None,
                    auth_token_env=srv.auth_token_env,
                    allowed_tools=tuple(srv.allowed_tools),
                    timeout_seconds=srv.timeout_seconds,
                )
            )

    # 2. Web-Platform Shared Workspace MCP servers persisted in workspace_connections.db
    for ws_srv in _load_workspace_db_mcp_servers(settings):
        key = ws_srv.name.lower()
        if key in seen_workspace_names:
            continue
        seen_workspace_names.add(key)
        servers.append(ws_srv)

    # 3. PR-author-scoped Personal Outbound MCP servers persisted in personal_settings.db
    if pr_author and pr_author.strip():
        servers.extend(
            _load_personal_db_mcp_servers_for_author(settings, pr_author=pr_author.strip())
        )

    return servers


def _parse_streamable_jsonrpc_body(raw_bytes: bytes, content_type: str) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type.lower():
        data_lines: list[str] = []
        last_obj: dict[str, Any] | None = None
        for line in text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
            elif not line.strip() and data_lines:
                candidate = "\n".join(data_lines)
                data_lines = []
                with contextlib.suppress(json.JSONDecodeError):
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict):
                        last_obj = parsed
        if data_lines:
            candidate = "\n".join(data_lines)
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    last_obj = parsed
        if last_obj is not None:
            return last_obj
    parsed_json = json.loads(text)
    if not isinstance(parsed_json, dict):
        raise ValueError("MCP response must be a JSON-RPC object")
    return parsed_json


def _extract_tool_text(result: Mapping[str, Any]) -> str:
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for entry in content:
            if isinstance(entry, Mapping) and isinstance(entry.get("text"), str):
                parts.append(entry["text"])
    if not parts and isinstance(result.get("structuredContent"), Mapping | list):
        parts.append(json.dumps(result["structuredContent"], sort_keys=True))
    return "\n".join(p.strip() for p in parts if p and p.strip())


def _select_allowed_tools(
    server: ResolvedOutboundMcpServer,
    listed_tools: Sequence[Mapping[str, Any]],
) -> tuple[list[str], list[str]]:
    """Return `(selected_tool_names, missing_explicit_tools)`."""
    by_name: dict[str, Mapping[str, Any]] = {}
    for entry in listed_tools:
        raw_name = entry.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            by_name[raw_name.strip()] = entry

    if server.allowed_tools:
        missing = [name for name in server.allowed_tools if name not in by_name]
        selected = [name for name in server.allowed_tools if name in by_name]
        return selected, missing

    # Personal MCP servers without an explicit tool list may ONLY invoke tools
    # that explicitly declare `annotations.readOnlyHint == true`.
    if server.scope == "personal":
        readonly: list[str] = []
        for name, meta in by_name.items():
            annotations = meta.get("annotations")
            if isinstance(annotations, Mapping) and annotations.get("readOnlyHint") is True:
                readonly.append(name)
                if len(readonly) >= MAX_AUTO_READONLY_TOOLS:
                    break
        return readonly, []

    return [], []


class StreamableHttpOutboundMcpConnector:
    """Native Streamable HTTP MCP client enforcing SSRF, env-only auth, and author scoping."""

    name = "outbound_mcp"
    source_kind = KnowledgeSourceKind.MCP

    def __init__(
        self,
        servers: Sequence[ResolvedOutboundMcpServer],
        *,
        env: Mapping[str, str] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        allow_private_hosts: bool = False,
        resolve_dns: bool = True,
        max_items: int = 8,
    ) -> None:
        self._servers = tuple(servers)
        self._env = env
        self._http_transport = http_transport
        self._allow_private_hosts = allow_private_hosts
        self._resolve_dns = resolve_dns
        self._max_items = max(1, min(50, max_items))

    def _resolve_bearer_token(self, env_var: str | None) -> tuple[str | None, str | None]:
        """Return `(bearer_token, missing_error_reason)` without leaking values."""
        if not env_var:
            return None, None
        source = self._env if self._env is not None else os.environ
        raw = source.get(env_var)
        if raw is None or not raw.strip():
            return None, f"missing bearer token environment variable {env_var}"
        return raw.strip(), None

    def is_available(self) -> KnowledgeConnectorHealth:
        if not self._servers:
            return KnowledgeConnectorHealth(
                name=self.name,
                source_kind=self.source_kind,
                available=False,
                reason="no outbound MCP servers configured",
            )
        health = self.check_server_health()
        available = [h for h in health if h.available]
        if available:
            noun = "server" if len(available) == 1 else "servers"
            return KnowledgeConnectorHealth(
                name=self.name,
                source_kind=self.source_kind,
                available=True,
                reason=f"{len(available)} outbound MCP {noun} available",
            )
        reason = "; ".join(h.reason for h in health) or "no outbound MCP servers available"
        return KnowledgeConnectorHealth(
            name=self.name,
            source_kind=self.source_kind,
            available=False,
            reason=reason,
        )

    def check_server_health(self) -> list[McpServerHealth]:
        results: list[McpServerHealth] = []
        for server in self._servers:
            try:
                res = _run_async(
                    asyncio.wait_for(
                        self._probe_server(server),
                        timeout=float(server.timeout_seconds),
                    )
                )
            except TimeoutError:
                res = McpServerHealth(
                    name=server.provider_label,
                    available=False,
                    reason=f"{server.provider_label} timed out",
                )
            except Exception as exc:
                safe_msg = sanitize_knowledge_text(_redact_secrets(str(exc)), max_chars=160)
                res = McpServerHealth(
                    name=server.provider_label,
                    available=False,
                    reason=f"{server.provider_label} unavailable: {safe_msg}",
                )
            results.append(res)
        return results

    def retrieve(self, request: KnowledgeConnectorRequest) -> Sequence[KnowledgeItem]:
        if not self._servers:
            return []
        budget = min(request.max_items, self._max_items)
        collected: list[KnowledgeItem] = []
        for server in self._servers:
            if len(collected) >= budget:
                break
            try:
                items = _run_async(
                    asyncio.wait_for(
                        self._fetch_from_server(
                            server,
                            request,
                            max_items=budget - len(collected),
                        ),
                        timeout=float(server.timeout_seconds),
                    )
                )
            except Exception:
                items = []
            collected.extend(items)
        return normalize_knowledge_items(collected, max_items=budget)

    async def _post_jsonrpc(
        self,
        client: httpx.AsyncClient,
        url: str,
        payload: dict[str, Any],
        *,
        headers: Mapping[str, str],
    ) -> tuple[dict[str, Any] | None, str | None]:
        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if 300 <= resp.status_code < 400:
                raise ValueError("Outbound MCP redirects are forbidden")
            if resp.status_code == 202:
                return None, resp.headers.get(MCP_SESSION_HEADER)
            if resp.status_code >= 400:
                raise ValueError(f"HTTP {resp.status_code} from outbound MCP server")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_OUTBOUND_MCP_RESPONSE_BYTES:
                    raise ValueError("Outbound MCP response exceeded 256 KiB limit")
                chunks.append(chunk)
            session_id = resp.headers.get(MCP_SESSION_HEADER)
            content_type = resp.headers.get("content-type", "application/json")
        raw = b"".join(chunks)
        if not raw.strip():
            return None, session_id
        return _parse_streamable_jsonrpc_body(raw, content_type), session_id

    async def _open_and_list_tools(
        self,
        client: httpx.AsyncClient,
        server: ResolvedOutboundMcpServer,
        *,
        base_headers: dict[str, str],
    ) -> tuple[str, dict[str, str], list[Mapping[str, Any]]]:
        validated_url = validate_digest_webhook_url(
            server.url,
            allow_private_hosts=self._allow_private_hosts,
            resolve_dns=self._resolve_dns,
        )
        init_rpc, session_id = await self._post_jsonrpc(
            client,
            validated_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_OUTBOUND_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "openrabbit-outbound-mcp", "version": "2.4.0"},
                },
            },
            headers=base_headers,
        )
        if not isinstance(init_rpc, Mapping) or "error" in init_rpc:
            raise ValueError("MCP initialize handshake failed")

        active_headers = dict(base_headers)
        if session_id and session_id.strip():
            active_headers[MCP_SESSION_HEADER] = session_id.strip()

        with contextlib.suppress(Exception):
            await self._post_jsonrpc(
                client,
                validated_url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=active_headers,
            )

        tools_rpc, _ = await self._post_jsonrpc(
            client,
            validated_url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=active_headers,
        )
        if not isinstance(tools_rpc, Mapping) or "error" in tools_rpc:
            raise ValueError("MCP tools/list request failed")
        raw_result = tools_rpc.get("result")
        raw_tools = raw_result.get("tools") if isinstance(raw_result, Mapping) else None
        tools = (
            [t for t in raw_tools if isinstance(t, Mapping)] if isinstance(raw_tools, list) else []
        )
        return validated_url, active_headers, tools

    async def _probe_server(self, server: ResolvedOutboundMcpServer) -> McpServerHealth:
        if server.scope == "workspace" and not server.allowed_tools:
            return McpServerHealth(
                name=server.provider_label,
                available=False,
                reason=f"{server.provider_label} has no approved allowed_tools configured",
            )
        token, missing_reason = self._resolve_bearer_token(server.auth_token_env)
        if missing_reason is not None:
            return McpServerHealth(
                name=server.provider_label,
                available=False,
                reason=f"{server.provider_label} {missing_reason}",
            )
        headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"

        async with httpx.AsyncClient(
            transport=self._http_transport,
            follow_redirects=False,
            timeout=float(server.timeout_seconds),
        ) as client:
            _, _, listed = await self._open_and_list_tools(
                client,
                server,
                base_headers=headers,
            )
        selected, missing = _select_allowed_tools(server, listed)
        if missing:
            return McpServerHealth(
                name=server.provider_label,
                available=False,
                reason=f"{server.provider_label} missing allowed tools: {', '.join(missing)}",
            )
        if not selected:
            return McpServerHealth(
                name=server.provider_label,
                available=False,
                reason=f"{server.provider_label} exposes no approved read-only tools",
            )
        return McpServerHealth(name=server.provider_label, available=True, reason="available")

    async def _fetch_from_server(
        self,
        server: ResolvedOutboundMcpServer,
        request: KnowledgeConnectorRequest,
        *,
        max_items: int,
    ) -> list[KnowledgeItem]:
        if server.scope == "workspace" and not server.allowed_tools:
            return []
        token, missing_reason = self._resolve_bearer_token(server.auth_token_env)
        if missing_reason is not None:
            return []
        headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"

        query = request.query or " ".join((*request.changed_paths, *request.changed_symbols))
        tool_args: dict[str, object] = {
            "query": query.strip(),
            "repo": request.repo,
            "pr_number": request.pr_number,
            "head_sha": request.head_sha,
            "changed_paths": list(request.changed_paths),
            "changed_symbols": list(request.changed_symbols),
        }

        items: list[KnowledgeItem] = []
        async with httpx.AsyncClient(
            transport=self._http_transport,
            follow_redirects=False,
            timeout=float(server.timeout_seconds),
        ) as client:
            validated_url, active_headers, listed = await self._open_and_list_tools(
                client,
                server,
                base_headers=headers,
            )
            selected, missing = _select_allowed_tools(server, listed)
            if missing or not selected:
                return []

            for call_idx, tool_name in enumerate(selected, start=10):
                if len(items) >= max_items:
                    break
                rpc_resp, _ = await self._post_jsonrpc(
                    client,
                    validated_url,
                    {
                        "jsonrpc": "2.0",
                        "id": call_idx,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": tool_args},
                    },
                    headers=active_headers,
                )
                if not isinstance(rpc_resp, Mapping) or "error" in rpc_resp:
                    continue
                result_obj = rpc_resp.get("result")
                if not isinstance(result_obj, Mapping) or bool(result_obj.get("isError", False)):
                    continue
                body = _redact_secrets(_extract_tool_text(result_obj))
                if not body.strip():
                    continue
                items.append(
                    KnowledgeItem(
                        source_id=f"{server.provider_label}:tool:{tool_name}",
                        source_kind=KnowledgeSourceKind.MCP,
                        title=f"{server.provider_label} tool {tool_name}",
                        body=body,
                        url=validated_url,
                        metadata={
                            "provider": server.provider_label,
                            "mcp_scope": server.scope,
                            "server": server.name,
                            "owner": server.owner_login or "workspace",
                            "operation": f"tool:{tool_name}",
                            "trust": "untrusted",
                        },
                    )
                )
        return items


def _run_async[T](coroutine: Coroutine[Any, Any, T]) -> T:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future: Future[T] = executor.submit(asyncio.run, coroutine)
        return future.result()


__all__ = [
    "MAX_AUTO_READONLY_TOOLS",
    "MAX_OUTBOUND_MCP_RESPONSE_BYTES",
    "MCP_OUTBOUND_PROTOCOL_VERSION",
    "OutboundMcpScope",
    "ResolvedOutboundMcpServer",
    "StreamableHttpOutboundMcpConnector",
    "extract_pr_author_login",
    "resolve_outbound_mcp_servers",
]
