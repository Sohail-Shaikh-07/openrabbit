"""Tests for Personal user-scoped and Shared Workspace Outbound MCP bridge (OP-224)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from api.auth import PlatformAuthStore
from api.v1.personal_settings_routes import (
    CreatePersonalMcpServerRequest,
    PersonalSettingsStore,
)
from api.v1.workspace_routes import (
    CreateWorkspaceMcpServerRequest,
    WorkspaceConnectionsStore,
)
from configs.settings import Settings
from knowledge.context import load_connector_context
from knowledge.outbound_mcp_bridge import (
    ResolvedOutboundMcpServer,
    StreamableHttpOutboundMcpConnector,
    extract_pr_author_login,
    resolve_outbound_mcp_servers,
)
from rag.retriever import RetrievalResult


def _build_settings(tmp_path: Path) -> Settings:
    settings = Settings()
    settings._workspace_root = tmp_path
    settings._config_dir = tmp_path / ".openrabbit"
    (tmp_path / ".openrabbit" / "state").mkdir(parents=True, exist_ok=True)
    return settings


def _pr_payload(*, author: str) -> Any:
    return SimpleNamespace(
        number=101,
        head_sha="deadbeef1234",
        pull_request=SimpleNamespace(
            title="Harden billing webhook signature check",
            body="Ensure webhook_signature verification is enforced.",
            user=SimpleNamespace(login=author),
        ),
        files=[SimpleNamespace(path="src/billing/webhook.py", hunks=[])],
        commits=[SimpleNamespace(commit=SimpleNamespace(message="validate billing webhook"))],
        linked_issues=[],
    )


def test_resolve_outbound_mcp_enforces_pr_author_isolation_and_skip_authors(
    tmp_path: Path,
) -> None:
    settings = _build_settings(tmp_path)
    state_dir = settings.resolved_platform_auth_db_path().parent

    auth_store = PlatformAuthStore(state_dir / "platform_auth.db")
    alice = auth_store.upsert_oauth_user(
        github_user_id=10,
        login="alice",
        display_name="Alice",
        avatar_url="",
        default_role="owner",
    )
    bob = auth_store.upsert_oauth_user(
        github_user_id=20,
        login="bob",
        display_name="Bob",
        avatar_url="",
        default_role="reviewer",
    )

    personal_store = PersonalSettingsStore(
        state_dir / "personal_settings.db",
        resolve_mcp_dns=False,
    )
    personal_store.add_mcp_server(
        user_id=alice.user_id,
        payload=CreatePersonalMcpServerRequest(
            name="alice-notion",
            url="https://mcp.alice.example.com/mcp",
            auth_token_env="ALICE_MCP_TOKEN",
            allowed_tools=["search_specs"],
        ),
    )
    bob_disabled = personal_store.add_mcp_server(
        user_id=bob.user_id,
        payload=CreatePersonalMcpServerRequest(
            name="bob-disabled",
            url="https://mcp.bob.example.com/disabled",
            allowed_tools=["read_doc"],
            enabled=False,
        ),
    )
    _ = bob_disabled
    personal_store.add_mcp_server(
        user_id=bob.user_id,
        payload=CreatePersonalMcpServerRequest(
            name="bob-linear",
            url="https://mcp.bob.example.com/mcp",
            auth_token_env="BOB_MCP_TOKEN",
            allowed_tools=["get_ticket"],
        ),
    )

    ws_store = WorkspaceConnectionsStore(
        state_dir / "workspace_connections.db",
        initial_settings=settings,
        resolve_dns=False,
    )
    ws_store.add_workspace_mcp_server(
        CreateWorkspaceMcpServerRequest(
            name="org-architecture",
            url="https://mcp.org.example.com/mcp",
            auth_token_env="ORG_MCP_TOKEN",
            allowed_tools=["fetch_adr"],
        )
    )

    # 1. PR authored by Bob gets ONLY Shared Workspace + Bob's active personal MCP (NEVER Alice's!)
    bob_servers = resolve_outbound_mcp_servers(settings, pr_author="Bob")
    assert [(s.scope, s.name, s.owner_login) for s in bob_servers] == [
        ("workspace", "org-architecture", None),
        ("personal", "bob-linear", "bob"),
    ]

    # 2. PR authored by unknown contributor gets ONLY Shared Workspace MCP
    ext_servers = resolve_outbound_mcp_servers(settings, pr_author="external-contributor")
    assert [(s.scope, s.name) for s in ext_servers] == [("workspace", "org-architecture")]

    # 3. Governance skip_authors clamp blocks personal MCP lookup
    assert extract_pr_author_login(_pr_payload(author="alice"), skip_authors=["ALICE"]) is None


def test_outbound_mcp_connector_executes_shared_and_personal_servers_with_isolation(
    tmp_path: Path,
) -> None:
    settings = _build_settings(tmp_path)
    state_dir = settings.resolved_platform_auth_db_path().parent

    auth_store = PlatformAuthStore(state_dir / "platform_auth.db")
    alice = auth_store.upsert_oauth_user(
        github_user_id=10,
        login="alice",
        display_name="Alice",
        avatar_url="",
        default_role="owner",
    )
    bob = auth_store.upsert_oauth_user(
        github_user_id=20,
        login="bob",
        display_name="Bob",
        avatar_url="",
        default_role="reviewer",
    )

    personal_store = PersonalSettingsStore(
        state_dir / "personal_settings.db",
        resolve_mcp_dns=False,
    )
    personal_store.add_mcp_server(
        user_id=alice.user_id,
        payload=CreatePersonalMcpServerRequest(
            name="alice-vault",
            url="https://alice.mcp.example.com/mcp",
            auth_token_env="ALICE_TOKEN",
            allowed_tools=["read_alice_notes"],
        ),
    )
    # Bob registers without explicit allowed_tools -> auto-discovers ONLY readOnlyHint=True tools
    personal_store.add_mcp_server(
        user_id=bob.user_id,
        payload=CreatePersonalMcpServerRequest(
            name="bob-docs",
            url="https://bob.mcp.example.com/mcp",
            auth_token_env="BOB_TOKEN",
            allowed_tools=[],
        ),
    )

    ws_store = WorkspaceConnectionsStore(
        state_dir / "workspace_connections.db",
        initial_settings=settings,
        resolve_dns=False,
    )
    ws_store.add_workspace_mcp_server(
        CreateWorkspaceMcpServerRequest(
            name="shared-sec",
            url="https://shared.mcp.example.com/mcp",
            auth_token_env="SHARED_TOKEN",
            allowed_tools=["get_webhook_policy"],
        )
    )

    called_hosts: list[tuple[str, str, str | None]] = []
    fake_leaked_secret = "ghp_" + ("R1s2T3u4V5w6" * 3)

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = str(body.get("method"))
        host = request.url.host
        auth_hdr = request.headers.get("authorization")
        called_hosts.append((host, method, auth_hdr))

        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": f"sess-{host}"},
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            if host == "shared.mcp.example.com":
                tools = [{"name": "get_webhook_policy"}]
            elif host == "bob.mcp.example.com":
                tools = [
                    {
                        "name": "lookup_billing_spec",
                        "annotations": {"readOnlyHint": True},
                    },
                    {
                        "name": "delete_production_db",
                        "annotations": {"readOnlyHint": False},
                    },
                ]
            else:
                tools = [{"name": "read_alice_notes"}]
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": tools}},
            )
        if method == "tools/call":
            assert request.headers.get("mcp-session-id") == f"sess-{host}"
            tool_name = body["params"]["name"]
            # SSE framing test on Bob's personal server, standard JSON on shared server
            if host == "bob.mcp.example.com":
                assert tool_name == "lookup_billing_spec"
                sse_payload = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        "Billing webhook_signature spec for src/billing/webhook.py "
                                        f"with secret {fake_leaked_secret}"
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
                )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=f"event: message\ndata: {sse_payload}\n\n".encode(),
                )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Shared policy: verify webhook_signature on src/billing/webhook.py",
                            }
                        ],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(400)

    transport = httpx.MockTransport(_handler)
    env = {
        "ALICE_TOKEN": "alice-bearer-111",
        "BOB_TOKEN": "bob-bearer-222",
        "SHARED_TOKEN": "shared-bearer-333",
    }

    bundle = load_connector_context(
        settings,
        _pr_payload(author="bob"),
        repo="acme/billing",
        env=env,
        mcp_http_transport=transport,
        resolve_mcp_dns=False,
    )

    # Verify Alice's personal MCP server and token were NEVER touched on Bob's PR!
    contacted_hosts = {entry[0] for entry in called_hosts}
    assert contacted_hosts == {"shared.mcp.example.com", "bob.mcp.example.com"}
    used_auth_headers = {entry[2] for entry in called_hosts}
    assert "Bearer alice-bearer-111" not in used_auth_headers
    assert "Bearer bob-bearer-222" in used_auth_headers
    assert "Bearer shared-bearer-333" in used_auth_headers

    assert isinstance(bundle.retrieval_result, RetrievalResult)
    assert bundle.summary["sources"] == {
        "workspace_mcp:shared-sec": 1,
        "personal_mcp:bob:bob-docs": 1,
    }
    serialized_hits = json.dumps(bundle.retrieval_result.security)
    assert fake_leaked_secret not in serialized_hits


def test_outbound_mcp_connector_blocks_ssrf_redirects_and_missing_bearer_env() -> None:
    # 1. Missing configured bearer token env fails closed without making network requests
    network_called = False

    async def _unexpected(_req: httpx.Request) -> httpx.Response:
        nonlocal network_called
        network_called = True
        return httpx.Response(200)

    missing_token_conn = StreamableHttpOutboundMcpConnector(
        [
            ResolvedOutboundMcpServer(
                name="priv",
                scope="personal",
                owner_login="alice",
                url="https://mcp.example.com/mcp",
                auth_token_env="MISSING_ENV_TOKEN",
                allowed_tools=("read_doc",),
            )
        ],
        env={},
        http_transport=httpx.MockTransport(_unexpected),
        resolve_dns=False,
    )
    health = missing_token_conn.is_available()
    assert health.available is False
    assert "MISSING_ENV_TOKEN" in health.reason
    assert not network_called

    # 2. Private IP SSRF and HTTP 302 redirect attempts fail closed
    async def _redirect_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    ssrf_conn = StreamableHttpOutboundMcpConnector(
        [
            ResolvedOutboundMcpServer(
                name="ssrf-ip",
                scope="personal",
                owner_login="alice",
                url="https://127.0.0.1/mcp",
                allowed_tools=("read_doc",),
            ),
            ResolvedOutboundMcpServer(
                name="redirect-trap",
                scope="workspace",
                url="https://public.mcp.example.com/mcp",
                allowed_tools=("read_doc",),
            ),
        ],
        env={},
        http_transport=httpx.MockTransport(_redirect_handler),
        allow_private_hosts=False,
        resolve_dns=False,
    )
    checks = ssrf_conn.check_server_health()
    assert len(checks) == 2
    assert all(not item.available for item in checks)
    assert "Redirects are forbidden".lower() in checks[1].reason.lower()
