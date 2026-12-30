"""Unit, integration, RBAC, and secret-safety tests for `/api/v1/workspace` API (OP-211)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    PlatformAuthStore,
    PlatformEventBus,
    WorkspaceConnectionsStore,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _build_workspace_test_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "ws-boot-" + "token-456"
    fake_anthropic = "sk-ant-" + "synthetic-runtime-test"
    fake_linear = "lin_api_" + "synthetic_runtime_test"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_WS_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    ws_store = WorkspaceConnectionsStore(
        tmp_path / "ws.db",
        initial_settings=settings,
        allow_private_hosts=False,
        resolve_dns=False,
    )
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        workspace_store=ws_store,
        event_bus=bus,
        auth_env={
            "TEST_WS_BOOT": boot_tok,
            "ANTHROPIC_API_KEY": fake_anthropic,
            "LINEAR_API_KEY": fake_linear,
        },
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "ws-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus


def test_workspace_overview_profile_model_connectors_digests_and_security(
    tmp_path: Path,
) -> None:
    client, csrf, auth_store, bus = _build_workspace_test_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}

    # Overview reports boolean readiness without leaking env values
    ov = client.get("/api/v1/workspace/overview")
    assert ov.status_code == 200
    ov_data = ov.json()
    assert ov_data["model"]["provider"] == "ollama"
    assert ov_data["model"]["api_key_present"] is True
    assert ov_data["github_app"]["setup_path"] == "/github-app/setup"
    assert "synthetic-runtime-test" not in ov.text

    # Update profile
    prof = client.patch(
        "/api/v1/workspace/profile",
        json={
            "workspace_name": "OpenRabbit Core Org",
            "timezone": "Asia/Kolkata",
            "reporting_boundary_weekday": 1,
            "custom_agent_instructions": "Prefer contextlib.closing for SQLite.",
        },
        headers=headers,
    )
    assert prof.status_code == 200
    assert prof.json()["profile"]["workspace_name"] == "OpenRabbit Core Org"

    # Reject raw secret smuggled into api_key_env (422) and private base_url SSRF (400)
    bad_key_env = client.put(
        "/api/v1/workspace/model-provider",
        json={
            "provider": "anthropic",
            "model_name": "claude-sonnet-4-5",
            "api_key_env": "sk-ant-raw-inline-key",
        },
        headers=headers,
    )
    assert bad_key_env.status_code == 422

    bad_base_url = client.put(
        "/api/v1/workspace/model-provider",
        json={
            "provider": "openai-compatible",
            "model_name": "qwen2.5-coder",
            "base_url": "http://127.0.0.1:8000/v1",
            "api_key_env": "GATEWAY_KEY",
        },
        headers=headers,
    )
    assert bad_base_url.status_code == 400

    # Valid Anthropic switch reflects api_key_present=True from auth_env
    ok_model = client.put(
        "/api/v1/workspace/model-provider",
        json={
            "provider": "anthropic",
            "model_name": "claude-sonnet-4-5",
            "base_model": "claude-sonnet-4-5",
            "api_key_env": "ANTHROPIC_API_KEY",
        },
        headers=headers,
    )
    assert ok_model.status_code == 200
    ov_after = client.get("/api/v1/workspace/overview").json()
    assert ov_after["model"]["provider"] == "anthropic"
    assert ov_after["model"]["api_key_present"] is True

    # Add Shared Workspace MCP server (reject SSRF, accept valid https://)
    assert (
        client.post(
            "/api/v1/workspace/mcp-servers",
            json={"name": "local-ssrf", "url": "https://169.254.169.254/mcp"},
            headers=headers,
        ).status_code
        == 400
    )
    add_mcp = client.post(
        "/api/v1/workspace/mcp-servers",
        json={
            "name": "context7",
            "url": "https://mcp.context7.com/mcp",
            "allowed_tools": ["get-library-docs"],
        },
        headers=headers,
    )
    assert add_mcp.status_code == 201

    # Update workspace connectors (reject SSRF Jira base_url, accept valid HTTPS)
    assert (
        client.put(
            "/api/v1/workspace/connectors",
            json={
                "jira_enabled": True,
                "jira_base_url": "http://localhost:8080",
                "jira_token_env": "JIRA_API_TOKEN",
            },
            headers=headers,
        ).status_code
        == 400
    )
    upd_conn = client.put(
        "/api/v1/workspace/connectors",
        json={
            "mcp_enabled": True,
            "linear_enabled": True,
            "linear_token_env": "LINEAR_API_KEY",
            "jira_enabled": True,
            "jira_base_url": "https://acme.atlassian.net",
            "jira_token_env": "JIRA_API_TOKEN",
        },
        headers=headers,
    )
    assert upd_conn.status_code == 200

    # Update scheduled digests (reject literal webhook URL in env field)
    assert (
        client.put(
            "/api/v1/workspace/digests",
            json={
                "enabled": True,
                "slack_webhook_url_env": "https://hooks.slack.com/services/T/B/X",
            },
            headers=headers,
        ).status_code
        == 422
    )
    upd_dig = client.put(
        "/api/v1/workspace/digests",
        json={
            "enabled": True,
            "cadence": "biweekly",
            "day_of_week": 0,
            "hour_utc": 10,
            "slack_webhook_url_env": "OPENRABBIT_SLACK_WEBHOOK_URL",
            "discord_webhook_url_env": "OPENRABBIT_DISCORD_WEBHOOK_URL",
        },
        headers=headers,
    )
    assert upd_dig.status_code == 200
    assert upd_dig.json()["digests"]["cadence"] == "biweekly"

    # Non-admin viewer can read overview (settings:read) but cannot mutate workspace settings (403)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=707,
        login="viewer-ws",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    v_sess = auth_store.create_session(user_id=viewer.user_id)
    v_client = TestClient(client.app)
    v_client.cookies.set(SESSION_COOKIE_NAME, v_sess.raw_token)
    assert v_client.get("/api/v1/workspace/overview").status_code == 200
    assert (
        v_client.patch(
            "/api/v1/workspace/profile",
            json={"workspace_name": "Hijack"},
            headers={CSRF_HEADER_NAME: v_sess.csrf_token},
        ).status_code
        == 403
    )

    # Remove Workspace MCP server
    assert (
        client.delete("/api/v1/workspace/mcp-servers/context7", headers=headers).status_code == 200
    )
    event_types = {e.event_type for e in bus.recent_events(limit=25)}
    assert "workspace.profile_updated" in event_types
    assert "workspace.model_updated" in event_types
    assert "workspace.digests_updated" in event_types
