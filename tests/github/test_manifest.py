"""Tests for OP-176 1-click GitHub App Manifest registration."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from api.server import create_app
from configs.settings import Settings
from github_.manifest import (
    GITHUB_APP_MANIFEST_EVENTS,
    GITHUB_APP_MANIFEST_PERMISSIONS,
    GitHubAppCredentials,
    GitHubAppCredentialsStore,
    GitHubAppManifestConfig,
    ManifestExchangeError,
    ManifestStateStore,
    build_github_app_manifest,
    exchange_manifest_code,
    github_manifest_target_url,
    render_manifest_registration_page,
)


def test_build_github_app_manifest_and_target_urls() -> None:
    cfg = GitHubAppManifestConfig(
        base_url="https://reviews.example.com/",
        app_name="OpenRabbit Bot",
    )
    manifest = build_github_app_manifest(cfg)

    assert manifest["name"] == "OpenRabbit Bot"
    assert manifest["url"] == "https://reviews.example.com"
    assert manifest["hook_attributes"] == {
        "url": "https://reviews.example.com/webhooks/github",
        "active": True,
    }
    assert manifest["redirect_url"] == "https://reviews.example.com/github-app/callback"
    assert manifest["default_permissions"] == GITHUB_APP_MANIFEST_PERMISSIONS
    assert manifest["default_events"] == list(GITHUB_APP_MANIFEST_EVENTS)

    assert (
        github_manifest_target_url(cfg, state="abc")
        == "https://github.com/settings/apps/new?state=abc"
    )
    org_cfg = GitHubAppManifestConfig(
        base_url="https://reviews.example.com",
        organization="acme-corp",
    )
    assert (
        github_manifest_target_url(org_cfg, state="xyz")
        == "https://github.com/organizations/acme-corp/settings/apps/new?state=xyz"
    )


def test_render_manifest_page_and_secret_safe_credentials_store(tmp_path: Path) -> None:
    cfg = GitHubAppManifestConfig(base_url="http://127.0.0.1:8787")
    page = render_manifest_registration_page(cfg, state="csrf-123")
    assert "https://github.com/settings/apps/new?state=csrf-123" in page
    assert "name='manifest'" in page

    creds = GitHubAppCredentials(
        app_id=9001,
        slug="openrabbit-local",
        name="OpenRabbit Local",
        html_url="https://github.com/apps/openrabbit-local",
        owner_login="Sohail-Shaikh-07",
        client_id="Iv1.123",
        client_secret="super-secret-client",
        webhook_secret="super-secret-hook",
        pem="-----BEGIN RSA PRIVATE KEY-----\nSECRET\n-----END RSA PRIVATE KEY-----",
        created_at="2026-12-06T00:00:00Z",
    )
    assert "super-secret" not in repr(creds)
    assert "BEGIN RSA PRIVATE KEY" not in repr(creds)

    summary = creds.public_summary()
    assert summary["registered"] is True
    assert summary["has_private_key"] is True
    assert "pem" not in summary
    assert "webhook_secret" not in summary

    store = GitHubAppCredentialsStore(tmp_path / ".openrabbit" / "github_app.json")
    assert store.load_summary() == {"registered": False}
    store.save(creds)
    loaded = store.load()
    assert loaded == creds


@pytest.mark.asyncio
async def test_exchange_manifest_code_and_error_handling() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/app-manifests/temp-code/conversions"
        return httpx.Response(
            201,
            json={
                "id": 4242,
                "slug": "openrabbit-selfhosted",
                "name": "OpenRabbit Selfhosted",
                "html_url": "https://github.com/apps/openrabbit-selfhosted",
                "owner": {"login": "Sohail-Shaikh-07"},
                "client_id": "Iv2.abc",
                "client_secret": "client-sec",
                "webhook_secret": "hook-sec",
                "pem": "PRIVATE-PEM",
            },
        )

    creds = await exchange_manifest_code(
        "temp-code",
        transport=httpx.MockTransport(ok_handler),
    )
    assert creds.app_id == 4242
    assert creds.slug == "openrabbit-selfhosted"
    assert creds.owner_login == "Sohail-Shaikh-07"

    def fail_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(422, json={"message": "expired"})

    with pytest.raises(ManifestExchangeError, match="422"):
        await exchange_manifest_code(
            "bad-code",
            transport=httpx.MockTransport(fail_handler),
        )


def test_fastapi_github_app_setup_callback_and_status_routes(tmp_path: Path) -> None:
    creds_store = GitHubAppCredentialsStore(tmp_path / ".openrabbit" / "github_app.json")
    state_store = ManifestStateStore()

    def exchange_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app-manifests/gh-code-1/conversions"
        return httpx.Response(
            201,
            json={
                "id": 777,
                "slug": "openrabbit-ci",
                "name": "OpenRabbit CI",
                "html_url": "https://github.com/apps/openrabbit-ci",
                "owner": {"login": "Sohail-Shaikh-07"},
                "client_id": "Iv2.xyz",
                "client_secret": "sec-1",
                "webhook_secret": "sec-2",
                "pem": "PEM-DATA",
            },
        )

    app = create_app(
        Settings(),
        app_credentials_store=creds_store,
        manifest_state_store=state_store,
        manifest_base_url="https://openrabbit.local",
        manifest_http_transport=httpx.MockTransport(exchange_handler),
    )
    client = TestClient(app)

    assert client.get("/github-app/status").json() == {"registered": False}

    manifest_resp = client.get("/github-app/manifest")
    assert manifest_resp.status_code == 200
    assert manifest_resp.json()["redirect_url"] == "https://openrabbit.local/github-app/callback"

    setup_resp = client.get("/github-app/setup")
    assert setup_resp.status_code == 200
    match = re.search(r"state=([^'\"&]+)", setup_resp.text)
    assert match is not None
    state = match.group(1)

    # Reject bad CSRF state.
    bad_cb = client.get("/github-app/callback", params={"code": "gh-code-1", "state": "wrong"})
    assert bad_cb.status_code == 400

    # Valid callback exchanges code, persists credentials, and consumes state.
    good_cb = client.get("/github-app/callback", params={"code": "gh-code-1", "state": state})
    assert good_cb.status_code == 200
    assert "openrabbit-ci" in good_cb.text
    assert "PEM-DATA" not in good_cb.text
    assert "sec-1" not in good_cb.text

    # Replaying the same state must fail.
    replay_cb = client.get("/github-app/callback", params={"code": "gh-code-1", "state": state})
    assert replay_cb.status_code == 400

    status_json = client.get("/github-app/status").json()
    assert status_json["registered"] is True
    assert status_json["app_id"] == 777
    assert status_json["has_private_key"] is True
    assert "pem" not in json.dumps(status_json)

    # Once registered without an operator setup token, setup and replacement are blocked.
    pre_issued = state_store.issue()
    assert client.get("/github-app/setup").status_code == 409
    assert (
        client.get(
            "/github-app/callback",
            params={"code": "gh-code-2", "state": pre_issued},
        ).status_code
        == 409
    )


def test_github_app_setup_requires_operator_token_when_configured(tmp_path: Path) -> None:
    def exchange_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "id": 888,
                "slug": "openrabbit-rotated",
                "name": "OpenRabbit Rotated",
                "client_id": "Iv1.888",
                "client_secret": "sec-2",
                "webhook_secret": "whsec-2",
                "pem": "PEM-DATA-2",
                "html_url": "https://github.com/apps/openrabbit-rotated",
            },
        )

    creds_store = GitHubAppCredentialsStore(tmp_path / ".openrabbit" / "github_app.json")
    creds_store.save(
        GitHubAppCredentials(
            app_id=777,
            slug="openrabbit-ci",
            name="OpenRabbit CI",
            client_id="Iv1.777",
            client_secret="sec-1",
            webhook_secret="whsec-1",
            pem="PEM-DATA",
            html_url="https://github.com/apps/openrabbit-ci",
            owner_login="Sohail-Shaikh-07",
        )
    )
    app = create_app(
        Settings(),
        app_credentials_store=creds_store,
        manifest_base_url="https://openrabbit.local",
        manifest_http_transport=httpx.MockTransport(exchange_handler),
        manifest_setup_token="operator-secret",
    )
    client = TestClient(app)

    assert client.get("/github-app/setup").status_code == 403
    assert client.get("/github-app/setup", params={"token": "wrong"}).status_code == 403

    setup_resp = client.get(
        "/github-app/setup",
        headers={"X-OpenRabbit-Setup-Token": "operator-secret"},
    )
    assert setup_resp.status_code == 200
    match = re.search(r"state=([^'\"&]+)", setup_resp.text)
    assert match is not None

    cb_resp = client.get(
        "/github-app/callback",
        params={"code": "gh-code-rotate", "state": match.group(1)},
    )
    assert cb_resp.status_code == 200
    assert "openrabbit-rotated" in cb_resp.text
    loaded = creds_store.load()
    assert loaded is not None
    assert loaded.app_id == 888


def test_github_webhook_uses_persisted_manifest_secret(tmp_path: Path) -> None:
    import hashlib
    import hmac

    from configs import WebhookSettings

    creds_store = GitHubAppCredentialsStore(tmp_path / ".openrabbit" / "github_app.json")
    creds_store.save(
        GitHubAppCredentials(
            app_id=999,
            slug="openrabbit-wh",
            name="OpenRabbit WH",
            client_id="Iv1.999",
            client_secret="sec-wh",
            webhook_secret="persisted-wh-secret",
            pem="PEM-WH",
            html_url="https://github.com/apps/openrabbit-wh",
            owner_login="Sohail-Shaikh-07",
        )
    )
    app = create_app(
        Settings(webhook=WebhookSettings(enabled=True)),
        app_credentials_store=creds_store,
    )
    client = TestClient(app)

    body = json.dumps({"action": "opened"}).encode("utf-8")
    sig = "sha256=" + hmac.new(b"persisted-wh-secret", body, hashlib.sha256).hexdigest()
    resp = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "x-hub-signature-256": sig,
            "x-github-event": "pull_request",
            "x-github-delivery": "deliv-1",
            "content-type": "application/json",
        },
    )
    assert resp.status_code == 202
