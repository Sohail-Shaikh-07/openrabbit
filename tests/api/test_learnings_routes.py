"""Unit, integration, adaptive-feedback, CodeGraph ripple, and RBAC tests for `/api/v1/learnings` (OP-217)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    LearningsGraphStore,
    PlatformAuthStore,
    PlatformEventBus,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _build_learnings_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "learnings-boot-" + "token-217"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_LEARNINGS_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    learnings_store = LearningsGraphStore(tmp_path / "learnings")
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        learnings_store=learnings_store,
        event_bus=bus,
        auth_env={"TEST_LEARNINGS_BOOT": boot_tok},
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "learnings-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus


def test_learnings_crud_feedback_auto_promotion_security_guardrail_and_codegraph_ripple(
    tmp_path: Path,
) -> None:
    client, csrf, _auth, bus = _build_learnings_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}
    repo_base = "/api/v1/learnings/repositories/Sohail-Shaikh-07/openrabbit"
    fb_url = "/api/v1/learnings/feedback/Sohail-Shaikh-07/openrabbit"
    graph_url = "/api/v1/learnings/graph/Sohail-Shaikh-07/openrabbit"

    # 1. Create learning (verify unsupported non-repository scope returns 400 and inline secrets are redacted)
    assert (
        client.post(
            repo_base,
            json={"instruction": "Invalid scope check", "scope": "tests/**"},
            headers=headers,
        ).status_code
        == 400
    )
    synthetic_pat = "ghp_" + ("X9y8Z7w6V5u4" * 3)
    created = client.post(
        repo_base,
        json={
            "instruction": f"Use env var instead of {synthetic_pat} in tests",
            "scope": "repository",
            "source_pr_number": 390,
            "source_url": "https://github.com/Sohail-Shaikh-07/openrabbit/pull/390",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    assert synthetic_pat not in created.text
    lid = created.json()["learning"]["id"]

    # Toggle active=False via PATCH, verify active_only filter, then DELETE
    patched = client.patch(
        f"{repo_base}/items/{lid}",
        json={"active": False},
        headers=headers,
    )
    assert patched.status_code == 200
    assert patched.json()["learning"]["active"] is False
    assert client.get(repo_base, params={"active_only": "true"}).json()["total"] == 0
    assert client.get(repo_base).json()["total"] == 1
    assert client.delete(f"{repo_base}/items/{lid}", headers=headers).status_code == 200
    assert client.delete(f"{repo_base}/items/{lid}", headers=headers).status_code == 404

    # 2. Adaptive Feedback: 3 distinct -1 votes on a non-critical style rule auto-promote a learning
    for idx, voter in enumerate(("dev-one", "dev-two", "dev-three"), start=1):
        res = client.post(
            fb_url,
            json={
                "pr_number": 410,
                "comment_id": 7000 + idx,
                "polarity": "-1",
                "severity": "low",
                "category": "style",
                "file": "src/app.py",
                "title": "Optional blank line before return statement",
                "author_login": voter,
            },
            headers=headers,
        )
        assert res.status_code == 200

    # Verify pattern is auto-suppressed and promoted into repository learnings
    fb_summary = client.get(fb_url).json()
    assert fb_summary["suppressed_count"] == 1
    assert client.get(repo_base).json()["total"] == 1

    # 3 distinct -1 votes on protected [SEC001] NEVER auto-suppress or down-weight below 1.0!
    for idx, voter in enumerate(("dev-one", "dev-two", "dev-three"), start=1):
        sec_res = client.post(
            fb_url,
            json={
                "pr_number": 411,
                "comment_id": 8000 + idx,
                "polarity": "-1",
                "severity": "critical",
                "category": "security",
                "file": "src/auth.py",
                "title": "Hardcoded GitHub PAT detected [SEC001]",
                "author_login": voter,
            },
            headers=headers,
        )
        assert sec_res.status_code == 200
        assert sec_res.json()["promoted_learning"] is None
        assert sec_res.json()["pattern_stats"]["protected_security"] is True
        assert sec_res.json()["pattern_stats"]["auto_suppressed"] is False
        assert sec_res.json()["pattern_stats"]["confidence_multiplier"] >= 1.0

    # 3. CodeGraph overview, custom graph upsert, and 2-hop symbol ripple analysis
    default_graph = client.get(graph_url).json()
    assert default_graph["is_default"] is True
    assert default_graph["total_symbols"] >= 5

    default_ripple = client.get(
        f"{graph_url}/ripple",
        params={"symbol": "verify_csrf_token", "max_hops": 2},
    )
    assert default_ripple.status_code == 200
    rip_body = default_ripple.json()
    caller_names = [c["caller"]["name"] for c in rip_body["upstream_callers"]]
    assert "authenticate_request" in caller_names
    assert "create_app" in caller_names
    assert rip_body["downstream_callees"][0]["name"] == "derive_csrf_token"
    assert rip_body["module_importers"][0]["source_path"] == "src/api/v1/auth_routes.py"

    # Upsert custom CodeGraph and reject path traversal (422)
    assert (
        client.put(
            graph_url,
            json={
                "symbols": [
                    {
                        "symbol_id": "bad",
                        "name": "bad",
                        "qualified_name": "bad",
                        "path": "../outside.py",
                        "signature": "def bad()",
                    }
                ]
            },
            headers=headers,
        ).status_code
        == 422
    )
    custom_graph = client.put(
        graph_url,
        json={
            "symbols": [
                {
                    "symbol_id": "src/core.ts::runPipeline",
                    "name": "runPipeline",
                    "qualified_name": "runPipeline",
                    "kind": "function",
                    "path": "src/core.ts",
                    "language": "typescript",
                    "start_line": 10,
                    "end_line": 30,
                    "signature": "export function runPipeline(): void",
                    "calls": [],
                }
            ],
            "imports": [],
        },
        headers=headers,
    )
    assert custom_graph.status_code == 200
    assert custom_graph.json()["is_default"] is False
    assert custom_graph.json()["languages"] == ["typescript"]

    event_types = {e.event_type for e in bus.recent_events(limit=30)}
    assert {
        "learnings.created",
        "learnings.updated",
        "learnings.deleted",
        "learnings.feedback_recorded",
        "learnings.graph_updated",
    } <= event_types


def test_learnings_viewer_rbac_allows_reads_and_ripple_but_blocks_writes(
    tmp_path: Path,
) -> None:
    client, _csrf, auth_store, _bus = _build_learnings_app(tmp_path)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=217,
        login="learnings-viewer",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    sess = auth_store.create_session(user_id=viewer.user_id)
    v_client = TestClient(client.app)
    v_client.cookies.set(SESSION_COOKIE_NAME, sess.raw_token)
    v_headers = {CSRF_HEADER_NAME: sess.csrf_token}

    assert (
        v_client.get("/api/v1/learnings/repositories/Sohail-Shaikh-07/openrabbit").status_code
        == 200
    )
    assert (
        v_client.get(
            "/api/v1/learnings/graph/Sohail-Shaikh-07/openrabbit/ripple",
            params={"symbol": "verify_csrf_token"},
        ).status_code
        == 200
    )
    assert (
        v_client.post(
            "/api/v1/learnings/repositories/Sohail-Shaikh-07/openrabbit",
            json={"instruction": "Viewer cannot write"},
            headers=v_headers,
        ).status_code
        == 403
    )
