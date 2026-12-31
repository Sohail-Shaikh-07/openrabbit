"""Unit, integration, policy-simulation, and RBAC tests for `/api/v1/approvability` (OP-214)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    ApprovabilityCenterStore,
    PlatformAuthStore,
    PlatformEventBus,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _build_approvability_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "approv-boot-" + "token-214"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_APPROV_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    approv_store = ApprovabilityCenterStore(tmp_path / "approv.db")
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        approvability_store=approv_store,
        event_bus=bus,
        auth_env={"TEST_APPROV_BOOT": boot_tok},
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "approv-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus


def test_policy_crud_validation_fail_closed_simulator_and_verdict_ledger(
    tmp_path: Path,
) -> None:
    client, csrf, _auth, bus = _build_approvability_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}
    repo_url = "/api/v1/approvability/policies/Sohail-Shaikh-07/openrabbit"

    # Default policy loads cleanly in Preview Mode
    default_doc = client.get(repo_url)
    assert default_doc.status_code == 200
    assert default_doc.json()["is_default"] is True
    assert default_doc.json()["policy"]["preview"] is True

    # Dry-validate catches malformed YAML without throwing 500
    bad_val = client.post(
        "/api/v1/approvability/validate",
        json={"markdown": "---\nmode: invalid_mode\n---\n"},
        headers=headers,
    )
    assert bad_val.status_code == 200
    assert bad_val.json()["valid"] is False
    assert "permissive" in bad_val.json()["error"]

    # Saving malformed policy is rejected (422) so broken policy cannot be persisted
    assert (
        client.put(
            repo_url,
            json={"markdown": "---\nmode: invalid_mode\n---\n"},
            headers=headers,
        ).status_code
        == 422
    )

    # Save valid active strict policy
    strict_md = (
        "---\n"
        "mode: strict\n"
        "preview: false\n"
        "conclusion: failure\n"
        "min_blocking_severity: medium\n"
        "never_approve:\n"
        '  - "src/api/auth.py"\n'
        "---\n"
        "Require strict verification.\n"
    )
    saved = client.put(repo_url, json={"markdown": strict_md}, headers=headers)
    assert saved.status_code == 200
    assert saved.json()["is_default"] is False
    assert saved.json()["policy"]["mode"] == "strict"

    # Simulate 1: Clean feature + tests passes strict mode -> verdict 'approve' & recorded to ledger
    sim_ok = client.post(
        "/api/v1/approvability/simulate",
        json={
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 510,
            "title": "feat(rag): add batch query helper",
            "files": [
                {"filename": "src/rag/query.py", "additions": 25, "deletions": 3},
                {"filename": "tests/rag/test_query.py", "additions": 30, "deletions": 0},
            ],
            "confidence_score": 5,
            "ci_checks_passed": True,
            "record_in_ledger": True,
        },
        headers=headers,
    )
    assert sim_ok.status_code == 200, sim_ok.text
    assert sim_ok.json()["decision"]["verdict"] == "approve"
    assert sim_ok.json()["ledger_entry"]["submission_status"] == "simulated"

    # Simulate 2: Touching restricted never_approve path blocks auto-approval
    sim_blocked = client.post(
        "/api/v1/approvability/simulate",
        json={
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 511,
            "title": "refactor(auth): touch restricted auth file",
            "files": [
                {"filename": "src/api/auth.py", "additions": 10, "deletions": 2},
                {"filename": "tests/api/test_platform_auth.py", "additions": 10, "deletions": 0},
            ],
            "confidence_score": 5,
            "record_in_ledger": True,
        },
        headers=headers,
    )
    assert sim_blocked.status_code == 200
    assert sim_blocked.json()["decision"]["verdict"] == "needs_human_approval"
    assert sim_blocked.json()["decision"]["check_run"]["conclusion"] == "failure"

    # Simulate 3: Malformed inline markdown fails closed (`needs_human_approval`)
    sim_malformed = client.post(
        "/api/v1/approvability/simulate",
        json={
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 512,
            "files": [{"filename": "docs/guide.md", "additions": 5, "deletions": 0}],
            "markdown": "---\nunclosed_yaml: [1, 2\n",
        },
        headers=headers,
    )
    assert sim_malformed.status_code == 200
    assert sim_malformed.json()["parse_error"] is not None
    assert sim_malformed.json()["decision"]["verdict"] == "needs_human_approval"

    # Reject path traversal in simulated file paths (422)
    assert (
        client.post(
            "/api/v1/approvability/simulate",
            json={
                "repository": "Sohail-Shaikh-07/openrabbit",
                "files": [{"filename": "../../etc/passwd"}],
            },
            headers=headers,
        ).status_code
        == 422
    )

    # Query ledger summary & verdict filter
    ledger = client.get("/api/v1/approvability/ledger").json()
    assert ledger["summary"]["total"] == 2
    assert ledger["summary"]["approve"] == 1
    assert ledger["summary"]["needs_human_approval"] == 1

    only_approved = client.get("/api/v1/approvability/ledger", params={"verdict": "approve"}).json()
    assert only_approved["total"] == 1
    assert only_approved["entries"][0]["pr_number"] == 510

    event_types = {e.event_type for e in bus.recent_events(limit=25)}
    assert {"approvability.policy_updated", "approvability.verdict_recorded"} <= event_types


def test_approvability_viewer_rbac_allows_dry_run_but_blocks_writes(
    tmp_path: Path,
) -> None:
    client, _csrf, auth_store, _bus = _build_approvability_app(tmp_path)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=214,
        login="approv-viewer",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    sess = auth_store.create_session(user_id=viewer.user_id)
    v_client = TestClient(client.app)
    v_client.cookies.set(SESSION_COOKIE_NAME, sess.raw_token)
    v_headers = {CSRF_HEADER_NAME: sess.csrf_token}

    # Viewer can read policy, dry-run simulate (record_in_ledger=False), and read ledger
    assert (
        v_client.get("/api/v1/approvability/policies/Sohail-Shaikh-07/openrabbit").status_code
        == 200
    )
    assert (
        v_client.post(
            "/api/v1/approvability/simulate",
            json={
                "repository": "Sohail-Shaikh-07/openrabbit",
                "files": [{"filename": "docs/readme.md"}],
                "record_in_ledger": False,
            },
            headers=v_headers,
        ).status_code
        == 200
    )
    # Viewer cannot persist policy or record into the audit ledger (403)
    assert (
        v_client.put(
            "/api/v1/approvability/policies/Sohail-Shaikh-07/openrabbit",
            json={"markdown": "---\nmode: strict\n---\n"},
            headers=v_headers,
        ).status_code
        == 403
    )
    assert (
        v_client.post(
            "/api/v1/approvability/simulate",
            json={
                "repository": "Sohail-Shaikh-07/openrabbit",
                "files": [{"filename": "docs/readme.md"}],
                "record_in_ledger": True,
            },
            headers=v_headers,
        ).status_code
        == 403
    )
