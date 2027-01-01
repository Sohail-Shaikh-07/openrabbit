"""Tests for Inbound OpenRabbit MCP Server (stdio and Streamable HTTP ``/mcp``, OP-223)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from api.auth import PlatformAuthStore
from api.server import create_app
from api.v1.inspector_routes import InspectorFindingInput, UpsertInspectorReportRequest
from cli.main import app
from configs.settings import Settings
from mcp_server.protocol import (
    MCP_FORBIDDEN_ERROR,
    MCP_LATEST_PROTOCOL_VERSION,
    OpenRabbitMcpDispatcher,
)
from mcp_server.stdio_runner import serve_mcp_stdio
from rag.code_graph import CodeGraphStore

_RUNNER = CliRunner()


def _build_settings(tmp_path: Path) -> Settings:
    settings = Settings()
    settings._workspace_root = tmp_path
    settings._config_dir = tmp_path / ".openrabbit"
    (tmp_path / ".openrabbit" / "state").mkdir(parents=True, exist_ok=True)
    return settings


async def _fake_local_review(
    settings: Settings,
    *,
    local_mode: Any = "local",
    base_ref: str | None = None,
    workspace: Path | None = None,
    include_untracked: bool = True,
    run_agents: bool = True,
) -> dict[str, object]:
    del settings, workspace, include_untracked, run_agents
    fake_secret = "ghp_" + ("K9m8N7p6Q5r4" * 3)
    return {
        "local_review": True,
        "target_kind": str(getattr(local_mode, "value", local_mode)),
        "branch": "feature/mcp",
        "base_ref": base_ref or "HEAD",
        "repo": "Sohail-Shaikh-07/openrabbit",
        "number": 0,
        "head_sha": "abcdef123456",
        "files_changed": 2,
        "hunks": 3,
        "commits": 1,
        "skipped_paths_count": 0,
        "confidence_score": {"display": "3/5", "merge_risk": "medium"},
        "quality_gate_evaluation": {
            "overall_grade": "D",
            "passed": False,
            "status": "failed",
            "conditions": [],
        },
        "findings": [
            {
                "file": "src/config.py",
                "line": 12,
                "severity": "critical",
                "category": "security",
                "title": "[SEC001] Committed token",
                "reason": f"Exposed secret {fake_secret}",
                "suggestion": "Move token to environment variable.",
                "confidence": 0.98,
            }
        ],
    }


def test_mcp_dispatcher_executes_all_six_tools_and_redacts_secrets(tmp_path: Path) -> None:
    settings = _build_settings(tmp_path)

    # Seed workspace .openrabbit/code_graph.db to test local CodeGraph fallback
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "sample.py").write_text(
        "async def run_local_review() -> dict[str, object]:\n    return {}\n",
        encoding="utf-8",
    )
    CodeGraphStore.for_repository(tmp_path).sync_repository(tmp_path)

    dispatcher = OpenRabbitMcpDispatcher(
        settings,
        local_review_runner=_fake_local_review,
        allow_custom_workspace=True,
    )

    # 1. initialize + notification + ping + tools/list
    init_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
        )
    )
    assert isinstance(init_resp, dict)
    assert init_resp["result"]["protocolVersion"] == "2024-11-05"
    assert init_resp["result"]["serverInfo"]["name"] == "openrabbit-mcp"

    notif_resp = asyncio.run(
        dispatcher.dispatch_payload({"jsonrpc": "2.0", "method": "notifications/initialized"})
    )
    assert notif_resp is None

    tools_resp = asyncio.run(
        dispatcher.dispatch_payload({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    )
    assert isinstance(tools_resp, dict)
    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert tool_names == [
        "review_local_changes",
        "get_pr_findings",
        "evaluate_quality_gate",
        "query_code_graph",
        "get_dora_status",
        "list_repo_learnings",
    ]

    # 2. review_local_changes scrubs secrets
    rev_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "review_local_changes",
                    "arguments": {"mode": "staged", "workspace": str(tmp_path)},
                },
            }
        )
    )
    assert isinstance(rev_resp, dict)
    assert rev_resp["result"]["isError"] is False
    raw_text = rev_resp["result"]["content"][0]["text"]
    assert "K9m8N7p6Q5r4" not in raw_text
    assert rev_resp["result"]["structuredContent"]["handoff"]["total_tasks"] == 1

    # 3. get_pr_findings
    pr_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "get_pr_findings",
                    "arguments": {
                        "repository": "Sohail-Shaikh-07/openrabbit",
                        "pr_number": 308,
                        "unresolved_only": True,
                    },
                },
            }
        )
    )
    assert isinstance(pr_resp, dict)
    assert pr_resp["result"]["isError"] is True
    assert "No inspector report" in pr_resp["result"]["content"][0]["text"]

    dispatcher._inspector_holder.store.upsert_report(
        "Sohail-Shaikh-07/openrabbit",
        308,
        UpsertInspectorReportRequest(
            title="Add MCP server",
            head_sha="abcdef123456",
            findings=[
                InspectorFindingInput(
                    finding_id="f-high",
                    file="src/mcp.py",
                    line=18,
                    severity="high",
                    category="security",
                    title="Validate session header",
                ),
                InspectorFindingInput(
                    finding_id="f-low",
                    file="src/mcp.py",
                    line=40,
                    severity="low",
                    category="style",
                    title="Minor docstring tweak",
                ),
            ],
        ),
        viewer="local-operator",
    )
    pr_seeded = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {
                    "name": "get_pr_findings",
                    "arguments": {
                        "repository": "Sohail-Shaikh-07/openrabbit",
                        "pr_number": 308,
                        "unresolved_only": True,
                        "min_severity": "high",
                    },
                },
            }
        )
    )
    assert isinstance(pr_seeded, dict)
    assert pr_seeded["result"]["isError"] is False
    assert pr_seeded["result"]["structuredContent"]["returned_findings_count"] == 1
    assert pr_seeded["result"]["structuredContent"]["findings"][0]["finding_id"] == "f-high"

    # 4. evaluate_quality_gate (ad-hoc findings)
    qg_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "evaluate_quality_gate",
                    "arguments": {
                        "repository": "Sohail-Shaikh-07/openrabbit",
                        "findings": [
                            {
                                "file": "src/app.py",
                                "line": 4,
                                "severity": "critical",
                                "category": "security",
                                "title": "[SEC002] Hardcoded AWS key",
                            }
                        ],
                    },
                },
            }
        )
    )
    assert isinstance(qg_resp, dict)
    assert qg_resp["result"]["structuredContent"]["evaluation"]["passed"] is False

    # 5. query_code_graph (hits local .openrabbit/code_graph.db fallback)
    cg_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "query_code_graph",
                    "arguments": {
                        "repository": "acme/custom-repo",
                        "symbol": "run_local_review",
                    },
                },
            }
        )
    )
    assert isinstance(cg_resp, dict)
    assert cg_resp["result"]["structuredContent"]["source"] == "workspace_code_graph_db"
    assert len(cg_resp["result"]["structuredContent"]["definitions"]) == 1

    # 6. get_dora_status & list_repo_learnings
    dora_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "get_dora_status",
                    "arguments": {
                        "repository": "Sohail-Shaikh-07/openrabbit",
                        "effort_mode": "shipped",
                    },
                },
            }
        )
    )
    assert isinstance(dora_resp, dict)
    assert "dora" in dora_resp["result"]["structuredContent"]

    learn_resp = asyncio.run(
        dispatcher.dispatch_payload(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "list_repo_learnings",
                    "arguments": {"repository": "Sohail-Shaikh-07/openrabbit"},
                },
            }
        )
    )
    assert isinstance(learn_resp, dict)
    assert "learnings" in learn_resp["result"]["structuredContent"]


def test_mcp_stdio_runner_supports_newline_and_content_length_framing(
    tmp_path: Path,
) -> None:
    settings = _build_settings(tmp_path)
    dispatcher = OpenRabbitMcpDispatcher(
        settings,
        local_review_runner=_fake_local_review,
        allow_custom_workspace=True,
    )

    # 1. Newline-delimited framing
    nl_req = (
        json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}).encode("utf-8")
        + b"\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
        + b"\n"
    )
    nl_out = io.BytesIO()
    asyncio.run(serve_mcp_stdio(dispatcher, in_stream=io.BytesIO(nl_req), out_stream=nl_out))
    lines = [ln for ln in nl_out.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"jsonrpc": "2.0", "id": 10, "result": {}}

    # 2. Content-Length framing
    body = json.dumps({"jsonrpc": "2.0", "id": 11, "method": "initialize"}).encode("utf-8")
    cl_req = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
    cl_out = io.BytesIO()
    asyncio.run(serve_mcp_stdio(dispatcher, in_stream=io.BytesIO(cl_req), out_stream=cl_out))
    raw_reply = cl_out.getvalue()
    assert raw_reply.startswith(b"Content-Length: ")
    _, json_part = raw_reply.split(b"\r\n\r\n", 1)
    parsed_reply = json.loads(json_part.decode("utf-8"))
    assert parsed_reply["id"] == 11
    assert parsed_reply["result"]["protocolVersion"] == MCP_LATEST_PROTOCOL_VERSION

    # 3. CLI `openrabbit mcp-server` entrypoint with EOF stdin exits cleanly without stdout noise
    cli_res = _RUNNER.invoke(
        app,
        ["mcp-server", "--workspace", str(tmp_path)],
        input='{"jsonrpc":"2.0","id":99,"method":"ping"}\n',
    )
    assert cli_res.exit_code == 0, cli_res.stderr
    assert json.loads(cli_res.stdout.strip()) == {"jsonrpc": "2.0", "id": 99, "result": {}}


def test_streamable_http_mcp_enforces_auth_scopes_sessions_and_ui_isolation(
    tmp_path: Path,
) -> None:
    settings = _build_settings(tmp_path)
    settings.platform_auth.enabled = True
    ui_dist = tmp_path / "web-dist"
    ui_dist.mkdir()
    (ui_dist / "index.html").write_text("<html><body>SPA</body></html>", encoding="utf-8")

    auth_store = PlatformAuthStore(tmp_path / ".openrabbit" / "state" / "platform_auth.db")
    # First bootstrap owner user so reviewer_user doesn't become first-user auto-owner
    full_owner = auth_store.upsert_oauth_user(
        github_user_id=502,
        login="owner-bob",
        display_name="Bob",
        avatar_url="",
        default_role="owner",
    )
    reviewer_user = auth_store.upsert_oauth_user(
        github_user_id=501,
        login="reviewer-alice",
        display_name="Alice",
        avatar_url="",
        default_role="reviewer",
    )
    # Issue a key restricted ONLY to reviews:read (no analytics:read or security:read)
    limited_key = auth_store.create_api_key(
        user=reviewer_user,
        name="ide-reviews-only",
        scopes=["reviews:read"],
    )
    full_key = auth_store.create_api_key(
        user=full_owner,
        name="ide-full",
        scopes=["reviews:read", "security:read", "analytics:read"],
    )

    fastapi_app = create_app(
        settings,
        auth_store=auth_store,
        mcp_local_review_runner=_fake_local_review,
        serve_ui=True,
        ui_dist_dir=ui_dist,
    )
    client = TestClient(fastapi_app)

    # 1. Unauthenticated /mcp fails closed with 401 JSON (never SPA index.html)
    unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert unauth.status_code == 401
    assert "SPA" not in unauth.text

    # 2. Limited key sees only reviews:read tools in GET /mcp and tools/list
    limited_headers = {"Authorization": f"Bearer {limited_key.raw_key}"}
    meta = client.get("/mcp", headers=limited_headers)
    assert meta.status_code == 200
    assert set(meta.json()["availableTools"]) == {
        "review_local_changes",
        "get_pr_findings",
        "query_code_graph",
        "list_repo_learnings",
    }

    # Calling get_dora_status (analytics:read) with reviews:read key returns -32003
    forbidden_call = client.post(
        "/mcp",
        headers=limited_headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "get_dora_status",
                "arguments": {"repository": "Sohail-Shaikh-07/openrabbit"},
            },
        },
    )
    assert forbidden_call.status_code == 200
    assert forbidden_call.json()["error"]["code"] == MCP_FORBIDDEN_ERROR

    # Remote HTTP caller cannot pass arbitrary host 'workspace' path
    ws_escape = client.post(
        "/mcp",
        headers=limited_headers,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "review_local_changes",
                "arguments": {"mode": "local", "workspace": "/etc"},
            },
        },
    )
    assert ws_escape.status_code == 200
    assert ws_escape.json()["result"]["isError"] is True
    assert "restricted to local stdio" in ws_escape.json()["result"]["content"][0]["text"]

    # 3. Full key initializes an Mcp-Session-Id, sends notification (202), and deletes session (204)
    full_headers = {"Authorization": f"Bearer {full_key.raw_key}"}
    init_http = client.post(
        "/mcp",
        headers=full_headers,
        json={"jsonrpc": "2.0", "id": 10, "method": "initialize"},
    )
    assert init_http.status_code == 200
    mcp_session_id = init_http.headers.get("Mcp-Session-Id")
    assert mcp_session_id and mcp_session_id.startswith("mcp_")

    # Cross-user session hijacking attempt fails with 404
    hijack = client.post(
        "/mcp",
        headers={**limited_headers, "Mcp-Session-Id": mcp_session_id},
        json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
    )
    assert hijack.status_code == 404

    notif_http = client.post(
        "/mcp",
        headers={**full_headers, "Mcp-Session-Id": mcp_session_id},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_http.status_code == 202

    del_http = client.delete(
        "/mcp",
        headers={**full_headers, "Mcp-Session-Id": mcp_session_id},
    )
    assert del_http.status_code == 204
