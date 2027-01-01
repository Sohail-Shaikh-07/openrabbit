"""Stdio JSON-RPC 2.0 runner for ``openrabbit mcp-server`` (OP-223).

Supports both newline-delimited JSON-RPC frames (MCP 2024-11-05 / 2025-03-26)
and ``Content-Length`` header-framed JSON-RPC messages while ensuring no log
output ever contaminates ``stdout``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import BinaryIO

from configs.settings import Settings
from mcp_server.protocol import (
    JSONRPC_INVALID_REQUEST,
    JSONRPC_PARSE_ERROR,
    OpenRabbitMcpDispatcher,
)

MAX_STDIO_MESSAGE_BYTES = 1_048_576


def _write_newline_frame(out_stream: BinaryIO, payload: object) -> None:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
    out_stream.write(encoded)
    out_stream.flush()


def _write_content_length_frame(out_stream: BinaryIO, payload: object) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    out_stream.write(header)
    out_stream.write(body)
    out_stream.flush()


async def serve_mcp_stdio(
    dispatcher: OpenRabbitMcpDispatcher,
    *,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> None:
    """Process MCP JSON-RPC frames from ``in_stream`` until EOF."""
    reader = in_stream if in_stream is not None else sys.stdin.buffer
    writer = out_stream if out_stream is not None else sys.stdout.buffer

    while True:
        first_line = await asyncio.to_thread(reader.readline, MAX_STDIO_MESSAGE_BYTES + 64)
        if not first_line:
            break
        if len(first_line) > MAX_STDIO_MESSAGE_BYTES:
            _write_newline_frame(
                writer,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": JSONRPC_INVALID_REQUEST,
                        "message": "MCP stdio frame exceeds 1 MiB limit.",
                    },
                },
            )
            continue

        stripped = first_line.strip()
        if not stripped:
            continue

        lower_header = stripped.lower()
        if lower_header.startswith(b"content-length:"):
            # LSP / header-framed MCP message
            try:
                length_val = int(stripped.split(b":", 1)[1].strip().decode("ascii"))
            except ValueError:
                _write_content_length_frame(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": JSONRPC_PARSE_ERROR,
                            "message": "Malformed Content-Length header.",
                        },
                    },
                )
                continue

            # Consume remaining headers up to blank line
            while True:
                hdr_line = await asyncio.to_thread(reader.readline, 8192)
                if not hdr_line or hdr_line in {b"\r\n", b"\n"}:
                    break

            if length_val < 0 or length_val > MAX_STDIO_MESSAGE_BYTES:
                _write_content_length_frame(
                    writer,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": JSONRPC_INVALID_REQUEST,
                            "message": "Content-Length out of allowed bounds.",
                        },
                    },
                )
                continue

            raw_body = await asyncio.to_thread(reader.read, length_val)
            if not raw_body:
                break
            await _handle_raw_frame(
                dispatcher,
                raw_body,
                writer=writer,
                use_content_length=True,
            )
        else:
            await _handle_raw_frame(
                dispatcher,
                stripped,
                writer=writer,
                use_content_length=False,
            )


async def _handle_raw_frame(
    dispatcher: OpenRabbitMcpDispatcher,
    raw_bytes: bytes,
    *,
    writer: BinaryIO,
    use_content_length: bool,
) -> None:
    write_fn = _write_content_length_frame if use_content_length else _write_newline_frame
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        write_fn(
            writer,
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": JSONRPC_PARSE_ERROR, "message": "Invalid JSON payload."},
            },
        )
        return

    response = await dispatcher.dispatch_payload(parsed, principal=None)
    if response is not None:
        write_fn(writer, response)


def run_mcp_stdio_blocking(
    settings: Settings,
    *,
    dispatcher: OpenRabbitMcpDispatcher | None = None,
) -> None:
    """Run the OpenRabbit stdio MCP server synchronously until stdin closes."""
    active_dispatcher = dispatcher or OpenRabbitMcpDispatcher(
        settings,
        allow_custom_workspace=True,
    )
    asyncio.run(serve_mcp_stdio(active_dispatcher))


__all__ = [
    "MAX_STDIO_MESSAGE_BYTES",
    "run_mcp_stdio_blocking",
    "serve_mcp_stdio",
]
