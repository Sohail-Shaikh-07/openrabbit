"""Unit, integration, and RBAC tests for `/api/v1/repos` Multi-Repo Bulk Governance API (OP-209)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    MultiRepoGovernanceStore,
    PlatformAuthStore,
    PlatformEventBus,
    create_app,
)
from configs import PlatformAuthSettings, Settings, WorkspaceDefaultsSettings


def _setup_client(tmp_path: Path) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "gov-boot-" + "secret-321"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_GOV_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        ),
        workspace=WorkspaceDefaultsSettings(
            policy_repo="org/default-policies",
        ),
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    gov_store = MultiRepoGovernanceStore(
        tmp_path / "gov.db",
        initial_workspace=settings.workspace,
    )
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        governance_store=gov_store,
        event_bus=bus,
        auth_env={"TEST_GOV_BOOT": boot_tok},
    )
    client = TestClient(app)
    login_resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "gov-owner"},
    )
    assert login_resp.status_code == 200
    csrf = login_resp.json()["csrf_token"]
    return client, csrf, auth_store, bus


def test_multi_repo_mixed_summary_targeted_bulk_patch_and_clear_policy_inheritance(
    tmp_path: Path,
) -> None:
    client, csrf, auth_store, bus = _setup_client(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}

    # Register two repositories
    r1 = client.post(
        "/api/v1/repos",
        json={"full_name": "Sohail-Shaikh-07/openrabbit"},
        headers=headers,
    )
    r2 = client.post(
        "/api/v1/repos",
        json={"full_name": "Sohail-Shaikh-07/testing-openrabbit"},
        headers=headers,
    )
    assert r1.status_code == 201
    assert r2.status_code == 201
    # Both inherit workspace policy_repo initially
    assert r1.json()["repository"]["effective"]["policy_repo"] == "org/default-policies"

    # Give repo 1 and repo 2 different correctness_invocation & detection_mode
    patch1 = client.patch(
        "/api/v1/repos/bulk-settings",
        json={
            "repositories": ["Sohail-Shaikh-07/openrabbit"],
            "correctness_invocation": "automatic",
            "detection_mode": "precise",
        },
        headers=headers,
    )
    assert patch1.status_code == 200

    patch2 = client.patch(
        "/api/v1/repos/bulk-settings",
        json={
            "repositories": ["Sohail-Shaikh-07/testing-openrabbit"],
            "correctness_invocation": "manual",
            "detection_mode": "budget",
        },
        headers=headers,
    )
    assert patch2.status_code == 200

    # Summarizing both repos marks correctness_invocation & detection_mode as Mixed
    summary = client.post(
        "/api/v1/repos/summarize",
        json={"repositories": []},
        headers=headers,
    ).json()
    assert summary["fields"]["correctness_invocation"]["is_mixed"] is True
    assert summary["fields"]["detection_mode"]["is_mixed"] is True
    assert summary["fields"]["status_summaries_enabled"]["is_mixed"] is False

    # Bulk-patch ONLY status_summaries_enabled + skip_labels across both repos:
    # untouched Mixed fields (correctness_invocation & detection_mode) MUST remain preserved!
    bulk = client.patch(
        "/api/v1/repos/bulk-settings",
        json={
            "repositories": [
                "Sohail-Shaikh-07/openrabbit",
                "Sohail-Shaikh-07/testing-openrabbit",
            ],
            "status_summaries_enabled": False,
            "skip_labels": ["skip-ci", "wip"],
        },
        headers=headers,
    )
    assert bulk.status_code == 200
    bulk_data = bulk.json()
    assert bulk_data["summary"]["fields"]["status_summaries_enabled"]["is_mixed"] is False
    assert bulk_data["summary"]["fields"]["status_summaries_enabled"]["uniform_value"] is False
    assert bulk_data["summary"]["fields"]["correctness_invocation"]["is_mixed"] is True
    assert bulk_data["summary"]["fields"]["detection_mode"]["is_mixed"] is True

    # Explicitly clear Policy Inheritance on testing-openrabbit: must NOT fall back to workspace default!
    clear_pol = client.patch(
        "/api/v1/repos/bulk-settings",
        json={
            "repositories": ["Sohail-Shaikh-07/testing-openrabbit"],
            "clear_policy_inheritance": True,
        },
        headers=headers,
    )
    assert clear_pol.status_code == 200
    cleared_repo = clear_pol.json()["updated_repositories"][0]
    assert cleared_repo["policy_inheritance_cleared"] is True
    assert cleared_repo["effective"]["policy_repo"] is None

    # Update workspace defaults -> openrabbit inherits new policy_repo, testing-openrabbit stays None!
    upd_ws = client.put(
        "/api/v1/repos/defaults",
        json={"policy_repo": "org/v2-policies", "detection_mode": "ultra"},
        headers=headers,
    )
    assert upd_ws.status_code == 200
    listed = {r["full_name"]: r for r in client.get("/api/v1/repos").json()["repositories"]}
    assert listed["Sohail-Shaikh-07/openrabbit"]["effective"]["policy_repo"] == "org/v2-policies"
    assert listed["Sohail-Shaikh-07/testing-openrabbit"]["effective"]["policy_repo"] is None

    # Verify viewer role can read GET /api/v1/repos but is denied PATCH /bulk-settings (403)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=901,
        login="viewer1",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    viewer_sess = auth_store.create_session(user_id=viewer.user_id)
    viewer_client = TestClient(client.app)
    viewer_client.cookies.set("openrabbit_session", viewer_sess.raw_token)
    assert viewer_client.get("/api/v1/repos").status_code == 200
    denied = viewer_client.patch(
        "/api/v1/repos/bulk-settings",
        json={
            "repositories": ["Sohail-Shaikh-07/openrabbit"],
            "review_draft_prs": True,
        },
        headers={CSRF_HEADER_NAME: viewer_sess.csrf_token},
    )
    assert denied.status_code == 403

    # Verify SSE bus received governance events
    event_types = [e.event_type for e in bus.recent_events(limit=20)]
    assert "governance.repo_added" in event_types
    assert "governance.bulk_updated" in event_types
    assert "governance.defaults_updated" in event_types
