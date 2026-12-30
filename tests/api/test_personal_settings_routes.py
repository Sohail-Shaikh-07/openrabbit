"""Unit, integration, and user-isolation tests for `/api/v1/personal` API (OP-210)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    PersonalSettingsStore,
    PlatformAuthStore,
    PlatformEventBus,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def test_fresh_process_personal_settings_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import agents, analytics, api, configs, github_; "
            "assert callable(api.build_personal_settings_router)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def _build_env(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PersonalSettingsStore, PlatformEventBus]:
    boot_tok = "personal-boot-" + "token-789"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_PERSONAL_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    personal_store = PersonalSettingsStore(
        tmp_path / "personal.db",
        allow_private_mcp_hosts=False,
        resolve_mcp_dns=False,
    )
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        personal_store=personal_store,
        event_bus=bus,
        auth_env={"TEST_PERSONAL_BOOT": boot_tok},
    )
    owner_client = TestClient(app)
    resp = owner_client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "alice"},
    )
    assert resp.status_code == 200
    return owner_client, resp.json()["csrf_token"], auth_store, personal_store, bus


def test_personal_preferences_markers_mcp_ssrf_connected_apps_and_user_isolation(
    tmp_path: Path,
) -> None:
    alice_client, alice_csrf, auth_store, personal_store, bus = _build_env(tmp_path)
    alice_headers = {CSRF_HEADER_NAME: alice_csrf}

    # Initial GET returns repo_default overrides + canonical HTML summary markers
    init = alice_client.get("/api/v1/personal/settings")
    assert init.status_code == 200
    init_body = init.json()
    assert init_body["preferences"]["overrides"]["detection_mode"] == "repo_default"
    assert (
        "<!-- OpenRabbit's pull request summary starts here -->"
        in init_body["summary_markers"]["full"]["start"]
    )
    assert "<!-- openrabbit:summary:start -->" in init_body["summary_markers"]["short"]["start"]

    # Update Alice's personal author overrides
    upd = alice_client.patch(
        "/api/v1/personal/settings",
        json={
            "detection_mode": "ultra",
            "review_draft_prs": "on",
            "auto_merge_fix_prs": "off",
            "slack_mentions_enabled": True,
            "preferred_marker_style": "short",
        },
        headers=alice_headers,
    )
    assert upd.status_code == 200
    prefs = upd.json()["preferences"]
    assert prefs["overrides"]["detection_mode"] == "ultra"
    assert prefs["overrides"]["review_draft_prs"] == "on"
    assert prefs["overrides"]["auto_merge_fix_prs"] == "off"
    assert prefs["slack_mentions_enabled"] is True
    assert prefs["preferred_marker_style"] == "short"

    # Author overrides map exposes Alice's overrides for hierarchy resolver consumption
    ov_map = personal_store.get_author_overrides_map()
    assert ov_map["alice"].detection_mode == "ultra"

    # Resetting an override back to repo_default works cleanly
    reset = alice_client.patch(
        "/api/v1/personal/settings",
        json={"detection_mode": "repo_default"},
        headers=alice_headers,
    )
    assert reset.status_code == 200
    assert reset.json()["preferences"]["overrides"]["detection_mode"] == "repo_default"

    # Personal MCP SSRF & inline-secret guards
    for bad_url in (
        "http://mcp.example.com/mcp",
        "https://localhost:8080/mcp",
        "https://127.0.0.1/mcp",
        "https://169.254.169.254/latest",
    ):
        bad_mcp = alice_client.post(
            "/api/v1/personal/mcp-servers",
            json={"name": "bad-srv", "url": bad_url},
            headers=alice_headers,
        )
        assert bad_mcp.status_code == 400

    # Raw secret passed in auth_token_env instead of an env var identifier -> 422
    bad_secret_env = alice_client.post(
        "/api/v1/personal/mcp-servers",
        json={
            "name": "secret-leak",
            "url": "https://mcp.example.com/mcp",
            "auth_token_env": "Bearer sk-12345-raw-token",
        },
        headers=alice_headers,
    )
    assert bad_secret_env.status_code == 422

    # Valid Personal MCP registration
    created_mcp = alice_client.post(
        "/api/v1/personal/mcp-servers",
        json={
            "name": "linear-personal",
            "url": "https://mcp.linear.app/sse",
            "auth_token_env": "PERSONAL_LINEAR_TOKEN",
            "allowed_tools": ["list_issues", "get_issue"],
        },
        headers=alice_headers,
    )
    assert created_mcp.status_code == 201
    alice_srv_id = created_mcp.json()["mcp_server"]["server_id"]

    # Link Slack and Jira connected apps for Alice
    link_slack = alice_client.put(
        "/api/v1/personal/connected-apps/slack",
        json={"external_handle": "@alice", "workspace_domain": "acme.slack.com"},
        headers=alice_headers,
    )
    assert link_slack.status_code == 200
    assert link_slack.json()["connected_app"]["external_handle"] == "@alice"

    # Second user Bob (viewer role!) can manage his OWN personal settings,
    # and is strictly isolated from Alice's overrides, MCP servers, and connected apps!
    bob = auth_store.upsert_oauth_user(
        github_user_id=555,
        login="bob",
        display_name="Bob",
        avatar_url="",
        default_role="viewer",
    )
    bob_sess = auth_store.create_session(user_id=bob.user_id)
    bob_client = TestClient(alice_client.app)
    bob_client.cookies.set(SESSION_COOKIE_NAME, bob_sess.raw_token)
    bob_headers = {CSRF_HEADER_NAME: bob_sess.csrf_token}

    bob_view = bob_client.get("/api/v1/personal/settings").json()
    assert bob_view["preferences"]["login"] == "bob"
    assert bob_view["preferences"]["overrides"]["review_draft_prs"] == "repo_default"
    assert bob_view["mcp_servers"] == []
    assert bob_view["connected_apps"]["slack"] is None

    # Viewer Bob can save his own personal preferences interactively
    bob_save = bob_client.patch(
        "/api/v1/personal/settings",
        json={"correctness": "manual"},
        headers=bob_headers,
    )
    assert bob_save.status_code == 200

    # Bob CANNOT toggle or delete Alice's Personal MCP server (returns 404 due to user_id scoping!)
    assert (
        bob_client.patch(
            f"/api/v1/personal/mcp-servers/{alice_srv_id}",
            json={"enabled": False},
            headers=bob_headers,
        ).status_code
        == 404
    )
    assert (
        bob_client.delete(
            f"/api/v1/personal/mcp-servers/{alice_srv_id}",
            headers=bob_headers,
        ).status_code
        == 404
    )

    # Read-only API key (reviews:read only) cannot read or mutate personal settings
    ro_key = auth_store.create_api_key(
        user=bob,
        name="Bob Read Reviews",
        scopes=["reviews:read"],
    )
    api_client = TestClient(alice_client.app)
    assert (
        api_client.get(
            "/api/v1/personal/settings",
            headers={"Authorization": f"Bearer {ro_key.raw_key}"},
        ).status_code
        == 403
    )

    # Alice toggles, unlinks, and deletes her own resources cleanly
    toggled = alice_client.patch(
        f"/api/v1/personal/mcp-servers/{alice_srv_id}",
        json={"enabled": False},
        headers=alice_headers,
    )
    assert toggled.status_code == 200
    assert toggled.json()["mcp_server"]["enabled"] is False

    assert (
        alice_client.delete(
            f"/api/v1/personal/mcp-servers/{alice_srv_id}",
            headers=alice_headers,
        ).status_code
        == 200
    )
    assert (
        alice_client.delete(
            "/api/v1/personal/connected-apps/slack",
            headers=alice_headers,
        ).status_code
        == 200
    )
    assert any(e.event_type == "personal.preferences_updated" for e in bus.recent_events(limit=10))
