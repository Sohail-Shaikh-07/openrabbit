"""Authenticated Streamable HTTP ``/mcp`` FastAPI router (OP-223).

Implements the MCP Streamable HTTP transport (``POST /mcp``, ``GET /mcp``,
``DELETE /mcp``) protected by :class:`api.v1.auth_routes.PlatformAuthRuntime`
(scoped ``or_live_...`` API keys, ``or_sess_...`` bearer sessions, or
CSRF-verified browser session cookies) with bounded request bodies and
bounded ``Mcp-Session-Id`` tracking.
"""

from __future__ import annotations

import json
import secrets
from collections import OrderedDict
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from api.v1.auth_routes import PlatformAuthRuntime
from mcp_server.protocol import (
    JSONRPC_PARSE_ERROR,
    MCP_LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    OpenRabbitMcpDispatcher,
)

MCP_HTTP_PATH = "/mcp"
MCP_SESSION_HEADER = "Mcp-Session-Id"
MAX_MCP_HTTP_BYTES = 262_144
MAX_TRACKED_MCP_SESSIONS = 1024


class _BoundedMcpSessionRegistry:
    """Tracks active Streamable HTTP ``Mcp-Session-Id`` values bound to user IDs."""

    def __init__(self, max_sessions: int = MAX_TRACKED_MCP_SESSIONS) -> None:
        self._max_sessions = max_sessions
        self._owners: OrderedDict[str, str] = OrderedDict()

    def issue(self, user_id: str) -> str:
        session_id = f"mcp_{secrets.token_urlsafe(24)}"
        self._owners[session_id] = user_id
        self._owners.move_to_end(session_id)
        while len(self._owners) > self._max_sessions:
            self._owners.popitem(last=False)
        return session_id

    def validate(self, session_id: str, user_id: str) -> bool:
        owner = self._owners.get(session_id)
        if owner is None or owner != user_id:
            return False
        self._owners.move_to_end(session_id)
        return True

    def revoke(self, session_id: str, user_id: str) -> bool:
        owner = self._owners.get(session_id)
        if owner is None or owner != user_id:
            return False
        del self._owners[session_id]
        return True


async def _read_bounded_mcp_body(request: Request) -> bytes:
    raw_cl = request.headers.get("content-length")
    if raw_cl is not None:
        try:
            parsed_len = int(raw_cl.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length header.",
            ) from exc
        if parsed_len < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Negative Content-Length header.",
            )
        if parsed_len > MAX_MCP_HTTP_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="MCP JSON-RPC payload exceeds 256 KiB limit.",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_MCP_HTTP_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="MCP JSON-RPC payload exceeds 256 KiB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def build_mcp_router(
    auth_runtime: PlatformAuthRuntime,
    dispatcher: OpenRabbitMcpDispatcher,
) -> APIRouter:
    """Mount ``GET``, ``POST``, and ``DELETE`` Streamable HTTP MCP handlers at ``/mcp``."""
    router = APIRouter(tags=["mcp"])
    sessions = _BoundedMcpSessionRegistry()

    @router.get(MCP_HTTP_PATH)
    async def get_mcp_metadata(request: Request) -> Response:
        principal = auth_runtime.authenticate_request(request)
        accept = (request.headers.get("accept") or "").lower()
        if "text/event-stream" in accept and "application/json" not in accept:
            return Response(
                content=": openrabbit-mcp stream ready\n\n",
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )
        return JSONResponse(
            content={
                "server": "openrabbit-mcp",
                "transport": "streamable-http",
                "protocolVersion": MCP_LATEST_PROTOCOL_VERSION,
                "supportedProtocolVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
                "authenticatedAs": principal.user.login,
                "availableTools": [tool.name for tool in dispatcher.visible_tools(principal)],
            }
        )

    @router.post(MCP_HTTP_PATH)
    async def post_mcp_jsonrpc(request: Request) -> Response:
        principal = auth_runtime.authenticate_request(request)
        provided_session = (request.headers.get(MCP_SESSION_HEADER.lower()) or "").strip()

        raw_body = await _read_bounded_mcp_body(request)
        try:
            parsed: Any = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": JSONRPC_PARSE_ERROR,
                        "message": "Invalid JSON in MCP request body.",
                    },
                },
            )

        is_init = isinstance(parsed, dict) and parsed.get("method") == "initialize"
        response_headers: dict[str, str] = {}
        if is_init:
            issued_id = sessions.issue(principal.user.user_id)
            response_headers[MCP_SESSION_HEADER] = issued_id
        elif provided_session:
            if not sessions.validate(provided_session, principal.user.user_id):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Unknown or expired Mcp-Session-Id.",
                )
            response_headers[MCP_SESSION_HEADER] = provided_session

        rpc_response = await dispatcher.dispatch_payload(parsed, principal=principal)
        if rpc_response is None:
            return Response(status_code=status.HTTP_202_ACCEPTED, headers=response_headers)

        accept = (request.headers.get("accept") or "").lower()
        if "text/event-stream" in accept and "application/json" not in accept:
            sse_data = f"event: message\ndata: {json.dumps(rpc_response)}\n\n"
            return Response(
                content=sse_data,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", **response_headers},
            )

        return JSONResponse(content=rpc_response, headers=response_headers)

    @router.delete(MCP_HTTP_PATH)
    async def delete_mcp_session(request: Request) -> Response:
        principal = auth_runtime.authenticate_request(request)
        provided_session = (request.headers.get(MCP_SESSION_HEADER.lower()) or "").strip()
        if not provided_session or not sessions.revoke(provided_session, principal.user.user_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Unknown or expired Mcp-Session-Id.",
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router


__all__ = [
    "MAX_MCP_HTTP_BYTES",
    "MCP_HTTP_PATH",
    "MCP_SESSION_HEADER",
    "build_mcp_router",
]
