"""Unit, integration, and security tests for Web Platform Auth, OAuth, RBAC, API keys & Sessions (OP-207)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    PlatformAuthStore,
    create_app,
    mask_client_ip,
    sanitize_relative_redirect,
)
from configs import PlatformAuthSettings, Settings, validate_no_inline_secrets


def _build_auth_settings(
    tmp_path: Path,
    *,
    enabled: bool = True,
    client_id: str | None = "gh-client-123",
    bootstrap_admins: list[str] | None = None,
    allowed_orgs: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> Settings:
    return Settings(
        platform_auth=PlatformAuthSettings(
            enabled=enabled,
            github_oauth_client_id=client_id,
            github_oauth_client_secret_env="TEST_GH_OAUTH_SECRET",
            bootstrap_token_env="TEST_BOOTSTRAP_TOKEN",
            bootstrap_admin_logins=bootstrap_admins or ["sohail-shaikh-07"],
            allowed_github_orgs=allowed_orgs or [],
            default_oauth_role="viewer",
            cookie_secure=False,
            allowed_origins=allowed_origins or ["http://localhost:5173"],
            sqlite_path=str(tmp_path / "platform_auth.db"),
        )
    )


def test_inline_secret_rejection_redirect_sanitization_and_ip_masking() -> None:
    with pytest.raises(ValueError, match="not supported"):
        validate_no_inline_secrets(
            {"platform_auth": {"github_oauth_client_secret": "inline-secret"}}
        )
    with pytest.raises(ValueError, match="not supported"):
        validate_no_inline_secrets({"platform_auth": {"bootstrap_token": "inline-tok"}})

    assert sanitize_relative_redirect("/inbox?tab=mine") == "/inbox?tab=mine"
    assert sanitize_relative_redirect("//evil.example.com/phish") == "/"
    assert sanitize_relative_redirect("https://evil.example.com/phish") == "/"
    assert sanitize_relative_redirect("/\\evil.example.com") == "/"
    assert sanitize_relative_redirect("/ok\r\nSet-Cookie: bad=1") == "/"

    assert mask_client_ip("203.0.113.42") == "203.0.113.xxx"
    assert mask_client_ip("2001:db8:abcd:0012:0000:0000:0000:0001") == "2001:0db8:abcd::xxxx"
    assert mask_client_ip("127.0.0.1") == "local"


def test_disabled_platform_auth_fails_closed_without_creating_db(tmp_path: Path) -> None:
    settings = _build_auth_settings(tmp_path, enabled=False)
    client = TestClient(create_app(settings, auth_env={}))

    status_resp = client.get("/api/v1/auth/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["enabled"] is False

    me_resp = client.get("/api/v1/auth/me")
    assert me_resp.status_code == 503
    assert not (tmp_path / "platform_auth.db").exists()


def test_github_oauth_pkce_org_gate_and_single_use_state(tmp_path: Path) -> None:
    env = {
        "TEST_GH_OAUTH_SECRET": "oauth-secret-" + "value-123",
        "TEST_BOOTSTRAP_TOKEN": "boot-secret-" + "value-456",
    }
    captured_verifiers: list[str] = []
    current_user_payload: dict[str, object] = {
        "id": 77,
        "login": "Sohail-Shaikh-07",
        "name": "Sohail Shaikh",
        "avatar_url": "https://avatars.githubusercontent.com/u/77",
        "type": "User",
    }
    current_orgs_payload: list[dict[str, str]] = [{"login": "openrabbit-org"}]

    def _oauth_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://github.com/login/oauth/access_token":
            body = json.loads(request.content.decode("utf-8"))
            captured_verifiers.append(body["code_verifier"])
            return httpx.Response(200, json={"access_token": "gho_short_lived_tok"})
        if request.url.path == "/user":
            return httpx.Response(200, json=current_user_payload)
        if request.url.path == "/user/orgs":
            return httpx.Response(200, json=current_orgs_payload)
        return httpx.Response(404)

    settings = _build_auth_settings(
        tmp_path,
        allowed_orgs=["openrabbit-org"],
    )
    store = PlatformAuthStore(tmp_path / "platform_auth.db")
    app = create_app(
        settings,
        auth_store=store,
        oauth_http_transport=httpx.MockTransport(_oauth_handler),
        auth_env=env,
    )
    client = TestClient(app)

    start_resp = client.get(
        "/api/v1/auth/github/login",
        params={"redirect_to": "//evil.example.com/hijack"},
    )
    assert start_resp.status_code == 200
    start_data = start_resp.json()
    state = start_data["state"]
    parsed_auth = urlsplit(start_data["authorization_url"])
    qs = parse_qs(parsed_auth.query)
    assert qs["code_challenge_method"] == ["S256"]
    assert "read:org" in qs["scope"][0]

    cb_resp = client.get(
        "/api/v1/auth/github/callback",
        params={"code": "gh-code-1", "state": state},
    )
    assert cb_resp.status_code == 200
    cb_body = cb_resp.json()
    # Open redirect sanitized to "/"
    assert cb_body["redirect_to"] == "/"
    assert cb_body["user"]["role"] == "owner"
    assert SESSION_COOKIE_NAME in cb_resp.cookies

    # Verify PKCE S256 challenge matched verifier sent to GitHub
    verifier = captured_verifiers[-1]
    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert qs["code_challenge"] == [expected_challenge]

    # Replaying the consumed state fails closed with 400
    replay_resp = client.get(
        "/api/v1/auth/github/callback",
        params={"code": "gh-code-1", "state": state},
    )
    assert replay_resp.status_code == 400

    # User outside allowed_github_orgs is rejected with 403
    current_user_payload = {
        "id": 88,
        "login": "outsider",
        "name": "Outsider",
        "type": "User",
    }
    current_orgs_payload = [{"login": "other-org"}]
    start2 = client.get("/api/v1/auth/github/login").json()
    denied = client.get(
        "/api/v1/auth/github/callback",
        params={"code": "gh-code-2", "state": start2["state"]},
    )
    assert denied.status_code == 403


def test_bootstrap_login_csrf_origin_sessions_apikeys_and_rbac(tmp_path: Path) -> None:
    boot_secret = "bootstrap-" + "operator-secret-999"
    env = {"TEST_BOOTSTRAP_TOKEN": boot_secret}
    settings = _build_auth_settings(tmp_path, client_id=None)
    db_path = tmp_path / "platform_auth.db"
    store = PlatformAuthStore(db_path)
    app = create_app(settings, auth_store=store, auth_env=env)

    owner_client = TestClient(app)

    # Wrong bootstrap token -> 401
    bad_login = owner_client.post(
        "/api/v1/auth/token-login",
        json={"token": "wrong-token", "login": "owner1"},
    )
    assert bad_login.status_code == 401

    # Valid bootstrap login -> issues HttpOnly session cookie + csrf_token
    login1 = owner_client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_secret, "login": "owner1"},
        headers={"User-Agent": "Mozilla/5.0 Desktop-1"},
    )
    assert login1.status_code == 200
    csrf1 = login1.json()["csrf_token"]
    raw_cookie_val = login1.cookies[SESSION_COOKIE_NAME]

    # Second device login for same user
    second_device = TestClient(app)
    login2 = second_device.post(
        "/api/v1/auth/token-login",
        json={"token": boot_secret, "login": "owner1"},
        headers={"User-Agent": "Mozilla/5.0 Laptop-2"},
    )
    assert login2.status_code == 200

    # Verify /me works and lists 2 active sessions
    me_resp = owner_client.get("/api/v1/auth/me")
    assert me_resp.status_code == 200
    assert me_resp.json()["user"]["role"] == "owner"
    sessions_list = owner_client.get("/api/v1/auth/sessions").json()["sessions"]
    assert len(sessions_list) == 2
    assert sum(1 for s in sessions_list if s["is_current"]) == 1

    # Mutating cookie-authed request WITHOUT X-OpenRabbit-CSRF fails with 403
    no_csrf = owner_client.post(
        "/api/v1/auth/api-keys",
        json={"name": "CI Key", "scopes": ["reviews:read"]},
    )
    assert no_csrf.status_code == 403

    # Mutating cookie-authed request from untrusted Origin fails with 403
    bad_origin = owner_client.post(
        "/api/v1/auth/api-keys",
        json={"name": "CI Key", "scopes": ["reviews:read"]},
        headers={
            CSRF_HEADER_NAME: csrf1,
            "Origin": "https://evil.attacker.example",
        },
    )
    assert bad_origin.status_code == 403

    # Invalid Authorization header must NOT fall back to attached valid session cookie
    no_fallback = owner_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": "Bearer or_live_invalid_secret"},
    )
    assert no_fallback.status_code == 401

    # Revoke other sessions -> second_device immediately loses access!
    rev_others = owner_client.post(
        "/api/v1/auth/sessions/revoke-others",
        headers={CSRF_HEADER_NAME: csrf1, "Origin": "http://localhost:5173"},
    )
    assert rev_others.status_code == 200
    assert rev_others.json()["revoked_count"] == 1
    assert second_device.get("/api/v1/auth/me").status_code == 401

    # Create a second user ("bob", initially admin) and mint an admin:manage API key for bob
    bob_user = store.upsert_oauth_user(
        github_user_id=202,
        login="bob",
        display_name="Bob",
        avatar_url="",
        default_role="admin",
    )
    bob_session = store.create_session(user_id=bob_user.user_id)
    bob_client = TestClient(app)
    bob_client.cookies.set(SESSION_COOKIE_NAME, bob_session.raw_token)

    minted = bob_client.post(
        "/api/v1/auth/api-keys",
        json={
            "name": "Bob Admin CLI",
            "scopes": ["reviews:read", "admin:manage"],
            "expires_in_days": 30,
        },
        headers={CSRF_HEADER_NAME: bob_session.csrf_token},
    )
    assert minted.status_code == 201
    bob_raw_api_key = minted.json()["raw_key"]
    bob_key_id = minted.json()["api_key"]["key_id"]

    # Ensure raw session token and raw API key are NEVER stored in SQLite!
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        dump_text = "\n".join(conn.iterdump())
    assert raw_cookie_val not in dump_text
    assert bob_raw_api_key not in dump_text

    # API key works for GET /users while bob is admin, and cannot mint new API keys
    api_caller = TestClient(app)
    users_ok = api_caller.get(
        "/api/v1/auth/users",
        headers={"Authorization": f"Bearer {bob_raw_api_key}"},
    )
    assert users_ok.status_code == 200
    nested_mint = api_caller.post(
        "/api/v1/auth/api-keys",
        json={"name": "Nested", "scopes": ["reviews:read"]},
        headers={"Authorization": f"Bearer {bob_raw_api_key}"},
    )
    assert nested_mint.status_code == 403

    # Admin bob CANNOT demote owner1 (403)
    owner_user_id = login1.json()["user"]["user_id"]
    illegal_demote = bob_client.patch(
        f"/api/v1/auth/users/{owner_user_id}/role",
        json={"role": "viewer"},
        headers={CSRF_HEADER_NAME: bob_session.csrf_token},
    )
    assert illegal_demote.status_code == 403

    # Sole owner1 CANNOT demote themselves (409 anti-lockout)
    self_lockout = owner_client.patch(
        f"/api/v1/auth/users/{owner_user_id}/role",
        json={"role": "admin"},
        headers={CSRF_HEADER_NAME: csrf1},
    )
    assert self_lockout.status_code == 409

    # Owner demotes bob from admin -> viewer: bob's existing API key immediately loses admin:manage!
    demote_bob = owner_client.patch(
        f"/api/v1/auth/users/{bob_user.user_id}/role",
        json={"role": "viewer"},
        headers={CSRF_HEADER_NAME: csrf1},
    )
    assert demote_bob.status_code == 200
    users_denied = api_caller.get(
        "/api/v1/auth/users",
        headers={"Authorization": f"Bearer {bob_raw_api_key}"},
    )
    assert users_denied.status_code == 403

    # Viewer bob cannot mint settings:write API key
    escalate_attempt = bob_client.post(
        "/api/v1/auth/api-keys",
        json={"name": "Escalate", "scopes": ["settings:write"]},
        headers={CSRF_HEADER_NAME: bob_session.csrf_token},
    )
    assert escalate_attempt.status_code == 403

    # Owner disables bob -> bob's interactive session AND API key immediately stop working!
    disable_bob = owner_client.patch(
        f"/api/v1/auth/users/{bob_user.user_id}/role",
        json={"disabled": True},
        headers={CSRF_HEADER_NAME: csrf1},
    )
    assert disable_bob.status_code == 200
    assert bob_client.get("/api/v1/auth/me").status_code == 401
    assert (
        api_caller.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {bob_raw_api_key}"},
        ).status_code
        == 401
    )

    # Revoke key lookup test & logout test for owner
    owner_key = owner_client.post(
        "/api/v1/auth/api-keys",
        json={"name": "Temp Key", "scopes": ["reviews:read"]},
        headers={CSRF_HEADER_NAME: csrf1},
    ).json()
    del_key = owner_client.delete(
        f"/api/v1/auth/api-keys/{owner_key['api_key']['key_id']}",
        headers={CSRF_HEADER_NAME: csrf1},
    )
    assert del_key.status_code == 200
    assert bob_key_id != owner_key["api_key"]["key_id"]

    logout_resp = owner_client.post(
        "/api/v1/auth/logout",
        headers={CSRF_HEADER_NAME: csrf1},
    )
    assert logout_resp.status_code == 200
    assert owner_client.get("/api/v1/auth/me").status_code == 401
