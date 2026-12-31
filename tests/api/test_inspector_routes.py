"""Unit, integration, learning, and RBAC tests for `/api/v1/inspector` (OP-213)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    PlatformAuthStore,
    PlatformEventBus,
    PrReviewInspectorStore,
    create_app,
)
from configs import PlatformAuthSettings, Settings
from memory.reaction_learning import AdaptiveFeedbackStore

PR_PATH = "/api/v1/inspector/prs/Sohail-Shaikh-07/openrabbit/401"


def _build_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus, AdaptiveFeedbackStore]:
    boot_tok = "inspector-boot-" + "token-213"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_INSPECTOR_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    feedback = AdaptiveFeedbackStore(tmp_path / "feedback.db")
    inspector = PrReviewInspectorStore(tmp_path / "inspector.db", feedback_store=feedback)
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        inspector_store=inspector,
        event_bus=bus,
        auth_env={"TEST_INSPECTOR_BOOT": boot_tok},
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "inspector-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus, feedback


def _report_payload() -> dict[str, Any]:
    return {
        "title": "feat(auth): add session-bound HMAC CSRF token derivation",
        "head_sha": "a1b2c3d4e5f6",
        "confidence_score": 4,
        "walkthrough": {
            "summary": "Derives CSRF tokens from the session secret.",
            "effort_score": 3,
            "effort_label": "Moderate",
            "estimated_minutes": "15-30",
            "changes": [
                {
                    "path": "src/api/auth.py",
                    "change_type": "modified",
                    "summary": "HMAC derivation",
                    "additions": 80,
                    "deletions": 4,
                }
            ],
        },
        "sequence_diagram": (
            "sequenceDiagram\n    participant API as HTTP API\n"
            "    participant Store as Auth Store\n    API->>Store: derive csrf"
        ),
        "ticket_compliance": {
            "status": "partial",
            "tickets": [
                {
                    "ticket_id": "#120",
                    "title": "CSRF hardening",
                    "url": "https://github.com/Sohail-Shaikh-07/openrabbit/issues/120",
                    "requirements": [
                        {"text": "Bind CSRF to session", "status": "met"},
                        {"text": "Rotate on login", "status": "unverified"},
                    ],
                }
            ],
        },
        "findings": [
            {
                "finding_id": "f-compare",
                "file": "src/api/auth.py",
                "line": 42,
                "severity": "high",
                "category": "security",
                "title": "Use constant-time comparison for CSRF tokens",
                "reason": "String equality leaks timing information.",
                "suggestion": "Use hmac.compare_digest.",
                "fix": "    return hmac.compare_digest(expected, provided)",
                "comment_id": 9001,
            },
            {
                "finding_id": "f-docs",
                "file": "src/api/auth.py",
                "line": 0,
                "severity": "low",
                "category": "style",
                "title": "Module docstring missing CSRF rotation notes",
                "reason": "Operators need rotation guidance.",
                "suggestion": "Document rotation.",
                "fix": "",
            },
        ],
        "check_runs": [
            {
                "name": "OpenRabbit - Correctness",
                "conclusion": "success",
                "title": "1 finding",
                "annotations_count": 1,
            },
            {
                "name": "OpenRabbit - Security & Quality Gate",
                "conclusion": "failure",
                "title": "Gate B",
                "annotations_count": 1,
            },
        ],
    }


def test_inspector_report_roundtrip_feedback_resolution_and_actions(tmp_path: Path) -> None:
    client, csrf, _auth, bus, feedback = _build_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}

    assert client.get(PR_PATH).status_code == 404

    put = client.put(PR_PATH, json=_report_payload(), headers=headers)
    assert put.status_code == 200, put.text
    report = put.json()["report"]
    assert report["repository"] == "Sohail-Shaikh-07/openrabbit"
    assert report["walkthrough"]["effort_score"] == 3
    assert report["open_findings"] == {"critical": 0, "high": 1, "medium": 0, "low": 1}
    first = report["findings"][0]
    assert first["finding_id"] == "f-compare"
    assert first["committable"] is True
    assert first["protected_security"] is False
    assert "In file @src/api/auth.py around line 42:" in first["ai_prompt"]
    second = report["findings"][1]
    assert second["committable"] is False
    assert "In file @src/api/auth.py:" in second["ai_prompt"]

    # +1 feedback mirrors into AdaptiveFeedbackStore reaction learning
    up = client.post(PR_PATH + "/findings/f-compare/feedback", json={"vote": "up"}, headers=headers)
    assert up.status_code == 200
    assert up.json()["learning_recorded"] is True
    assert up.json()["finding"]["feedback"] == {"up": 1, "down": 0, "viewer_vote": "up"}

    # Flip to -1 updates the same author's vote in place
    down = client.post(
        PR_PATH + "/findings/f-compare/feedback", json={"vote": "down"}, headers=headers
    ).json()
    assert down["finding"]["feedback"] == {"up": 0, "down": 1, "viewer_vote": "down"}
    stats = feedback.get_pattern_stats(
        "Sohail-Shaikh-07/openrabbit",
        "title:security:use constant-time comparison for csrf tokens",
    )
    assert stats is not None and stats.downvotes == 1

    cleared = client.post(
        PR_PATH + "/findings/f-compare/feedback", json={"vote": "clear"}, headers=headers
    ).json()
    assert cleared["finding"]["feedback"]["viewer_vote"] is None

    # Resolve a finding moves it to the end and drops it from open counts
    res = client.post(
        PR_PATH + "/findings/f-compare/resolve", json={"resolved": True}, headers=headers
    )
    assert res.status_code == 200
    assert res.json()["finding"]["resolved_by"] == "inspector-owner"
    after = client.get(PR_PATH).json()["report"]
    assert after["open_findings"]["high"] == 0
    assert after["findings"][-1]["finding_id"] == "f-compare"

    # Unknown finding -> 404, invalid PR number -> 400
    assert (
        client.post(
            PR_PATH + "/findings/missing/resolve", json={"resolved": True}, headers=headers
        ).status_code
        == 404
    )
    assert client.get("/api/v1/inspector/prs/Sohail-Shaikh-07/openrabbit/0").status_code == 400

    # Finishing Touches actions with duplicate suppression
    fix_missing_ids = client.post(
        PR_PATH + "/actions", json={"action": "queue_fix_pr"}, headers=headers
    )
    assert fix_missing_ids.status_code == 400
    queued = client.post(
        PR_PATH + "/actions",
        json={"action": "queue_fix_pr", "finding_ids": ["f-compare"]},
        headers=headers,
    )
    assert queued.status_code == 202
    assert queued.json()["deduplicated"] is False
    again = client.post(
        PR_PATH + "/actions",
        json={"action": "queue_fix_pr", "finding_ids": ["f-compare"]},
        headers=headers,
    ).json()
    assert again["deduplicated"] is True
    assert again["action"]["action_id"] == queued.json()["action"]["action_id"]
    tests_action = client.post(
        PR_PATH + "/actions", json={"action": "generate_tests"}, headers=headers
    )
    assert tests_action.json()["action"]["label"] == "/openrabbit test"
    ledger = client.get(PR_PATH).json()["report"]["actions"]
    assert [a["action"] for a in ledger] == ["generate_tests", "queue_fix_pr"]

    # Re-upserting a report without a finding prunes its feedback and resolution rows
    payload = _report_payload()
    payload["findings"] = payload["findings"][1:]
    pruned = client.put(PR_PATH, json=payload, headers=headers).json()["report"]
    assert [f["finding_id"] for f in pruned["findings"]] == ["f-docs"]

    event_types = {e.event_type for e in bus.recent_events(limit=50)}
    assert {
        "inspector.report_updated",
        "inspector.feedback_recorded",
        "inspector.action_queued",
    } <= event_types


def test_inspector_rejects_unsafe_payloads(tmp_path: Path) -> None:
    client, csrf, _auth, _bus, _fb = _build_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}

    bad_mermaid = _report_payload()
    bad_mermaid["sequence_diagram"] = "%%{init: {'securityLevel':'loose'}}%%\nsequenceDiagram"
    assert client.put(PR_PATH, json=bad_mermaid, headers=headers).status_code == 422

    traversal = _report_payload()
    traversal["findings"][0]["file"] = "../etc/passwd"
    assert client.put(PR_PATH, json=traversal, headers=headers).status_code == 422

    dup = _report_payload()
    dup["findings"][1]["finding_id"] = "f-compare"
    assert client.put(PR_PATH, json=dup, headers=headers).status_code == 422

    bad_ticket = _report_payload()
    bad_ticket["ticket_compliance"]["tickets"][0]["url"] = "javascript:alert(1)"
    assert client.put(PR_PATH, json=bad_ticket, headers=headers).status_code == 422


def test_inspector_viewer_can_read_but_not_mutate(tmp_path: Path) -> None:
    client, csrf, auth_store, _bus, _fb = _build_app(tmp_path)
    assert (
        client.put(PR_PATH, json=_report_payload(), headers={CSRF_HEADER_NAME: csrf}).status_code
        == 200
    )
    viewer = auth_store.upsert_oauth_user(
        github_user_id=213,
        login="inspector-viewer",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    session = auth_store.create_session(user_id=viewer.user_id)
    v_client = TestClient(client.app)
    v_client.cookies.set(SESSION_COOKIE_NAME, session.raw_token)
    v_headers = {CSRF_HEADER_NAME: session.csrf_token}

    assert v_client.get(PR_PATH).status_code == 200
    assert (
        v_client.post(
            PR_PATH + "/findings/f-compare/feedback", json={"vote": "up"}, headers=v_headers
        ).status_code
        == 403
    )
    assert (
        v_client.post(
            PR_PATH + "/actions", json={"action": "fix_ci"}, headers=v_headers
        ).status_code
        == 403
    )
