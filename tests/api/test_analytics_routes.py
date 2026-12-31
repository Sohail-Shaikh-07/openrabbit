"""Unit, integration, effort-mode, DORA, digest-injection, and RBAC tests for `/api/v1/analytics` (OP-216)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    AnalyticsDashboardStore,
    PlatformAuthStore,
    PlatformEventBus,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _build_analytics_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "analytics-boot-" + "token-216"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_ANALYTICS_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    analytics_store = AnalyticsDashboardStore(tmp_path / "analytics.db")
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        analytics_store=analytics_store,
        event_bus=bus,
        auth_env={"TEST_ANALYTICS_BOOT": boot_tok},
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "analytics-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus


def test_analytics_status_effort_modes_release_windows_dora_and_digest_preview(
    tmp_path: Path,
) -> None:
    client, csrf, _auth, bus = _build_analytics_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}
    repo_url = "/api/v1/analytics/repositories/Sohail-Shaikh-07/openrabbit"

    # Compare 'all' tracked effort vs 'shipped' squash-deduplicated effort
    all_mode = client.get(repo_url, params={"effort_mode": "all"})
    assert all_mode.status_code == 200
    shipped_mode = client.get(repo_url, params={"effort_mode": "shipped"})
    assert shipped_mode.status_code == 200

    all_exec = all_mode.json()["executive_status"]
    ship_exec = shipped_mode.json()["executive_status"]
    assert all_exec["total_commits"] == 4
    assert ship_exec["shipped_units"] == 3
    assert all_exec["estimated_person_minutes"] > ship_exec["estimated_person_minutes"]
    assert "v2.3.0" in ship_exec["matched_release_refs"]

    # Dedicated DORA endpoint returns 4-key DORA and PR velocity
    dora_res = client.get("/api/v1/analytics/dora/Sohail-Shaikh-07/openrabbit")
    assert dora_res.status_code == 200
    assert dora_res.json()["dora"]["total_deployments"] == 3
    assert dora_res.json()["velocity"]["merged_prs"] == 3
    assert dora_res.json()["velocity"]["ai_fix_resolution_rate_pct"] == 100.0

    # Upsert custom repository activity with attempted Slack mention injection in commit message
    upd = client.put(
        repo_url,
        json={
            "period_start": "2026-12-20T00:00:00Z",
            "period_end": "2026-12-31T00:00:00Z",
            "release_ref_patterns": ["v[0-9]*"],
            "commits": [
                {
                    "sha": "abcdef1234567",
                    "message": "feat(api): add <!channel> @everyone endpoint (#420)",
                    "authored_at": "2026-12-25T12:00:00Z",
                    "author_login": "sohail-shaikh-07",
                    "pull_request_number": 420,
                    "changed_files": ["src/api/server.py"],
                    "additions": 120,
                    "deletions": 10,
                }
            ],
            "pull_requests": [
                {
                    "number": 420,
                    "title": "feat(api): add <!channel> endpoint",
                    "author_login": "sohail-shaikh-07",
                    "created_at": "2026-12-25T10:00:00Z",
                    "first_ai_review_at": "2026-12-25T10:01:30Z",
                    "merged_at": "2026-12-25T12:00:00Z",
                    "merged": True,
                    "additions": 120,
                    "deletions": 10,
                    "changed_files": ["src/api/server.py"],
                    "commit_shas": ["abcdef1234567"],
                    "ai_findings_total": 1,
                    "ai_findings_fixed": 1,
                }
            ],
            "deployments": [
                {
                    "deployment_id": "dep-1",
                    "deployed_at": "2026-12-25T13:00:00Z",
                    "succeeded": True,
                }
            ],
        },
        headers=headers,
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["is_default"] is False

    # Digest preview neutralizes Slack <!channel> and disables Discord allowed_mentions
    preview = client.post(
        "/api/v1/analytics/digest-preview",
        json={
            "repository": "Sohail-Shaikh-07/openrabbit",
            "cadence": "weekly",
            "effort_mode": "shipped",
        },
        headers=headers,
    )
    assert preview.status_code == 200
    prev_body = preview.json()
    assert "<!channel>" not in str(prev_body["slack_payload"])
    assert prev_body["discord_payload"]["allowed_mentions"] == {"parse": []}

    # Reject inverted period range (400) and path traversal in changed_files (422)
    assert (
        client.put(
            repo_url,
            json={
                "period_start": "2026-12-31T00:00:00Z",
                "period_end": "2026-12-20T00:00:00Z",
            },
            headers=headers,
        ).status_code
        == 400
    )
    assert (
        client.put(
            repo_url,
            json={
                "commits": [
                    {
                        "sha": "1234567890",
                        "message": "bad path",
                        "authored_at": "2026-12-25T12:00:00Z",
                        "changed_files": ["../etc/passwd"],
                    }
                ]
            },
            headers=headers,
        ).status_code
        == 422
    )
    assert any(ev.event_type == "analytics.activity_updated" for ev in bus.recent_events())


def test_analytics_viewer_rbac_allows_reads_and_digest_preview_but_blocks_writes(
    tmp_path: Path,
) -> None:
    client, _csrf, auth_store, _bus = _build_analytics_app(tmp_path)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=216,
        login="analytics-viewer",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    sess = auth_store.create_session(user_id=viewer.user_id)
    v_client = TestClient(client.app)
    v_client.cookies.set(SESSION_COOKIE_NAME, sess.raw_token)
    v_headers = {CSRF_HEADER_NAME: sess.csrf_token}

    assert (
        v_client.get("/api/v1/analytics/repositories/Sohail-Shaikh-07/openrabbit").status_code
        == 200
    )
    assert (
        v_client.post(
            "/api/v1/analytics/digest-preview",
            json={"repository": "Sohail-Shaikh-07/openrabbit", "cadence": "weekly"},
            headers=v_headers,
        ).status_code
        == 200
    )
    assert (
        v_client.put(
            "/api/v1/analytics/repositories/Sohail-Shaikh-07/openrabbit",
            json={},
            headers=v_headers,
        ).status_code
        == 403
    )
