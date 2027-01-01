"""Inbound OpenRabbit Model Context Protocol (MCP) server (OP-223).

Exposes OpenRabbit's local diff reviewer, PR inspector, Quality Gate evaluator,
12-language CodeGraph ripple analyzer, DORA/Executive Status engine, and
repository learnings over both stdio (``openrabbit mcp-server``) and
authenticated Streamable HTTP (``/mcp``).
"""

from __future__ import annotations

from mcp_server.protocol import (
    MCP_LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpToolDefinition,
    OpenRabbitMcpDispatcher,
)
from mcp_server.stdio_runner import run_mcp_stdio_blocking, serve_mcp_stdio

__all__ = [
    "MCP_LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpToolDefinition",
    "OpenRabbitMcpDispatcher",
    "run_mcp_stdio_blocking",
    "serve_mcp_stdio",
]
