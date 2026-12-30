"""Unit, integration, stack-topology, and RBAC tests for `/api/v1/inbox` (OP-212)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    PlatformAuthStore,
    PlatformEventBus,
    PullRequestInboxStore,
    classify_triage_bucket,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _build_inbox_test_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "inbox-boot-" + "token-212"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_INBOX_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    inbox_store = PullRequestInboxStore(tmp_path / "pr_inbox.db")
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        inbox_store=inbox_store,
        event_bus=bus,
        auth_env={"TEST_INBOX_BOOT": boot_tok},
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "inbox-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus


def test_classify_triage_bucket_covers_all_five_buckets() -> None:
    assert (
        classify_triage_bucket(
            state="draft",
            quality_gate_passed=True,
            ci_state="passing",
            findings_critical=0,
            findings_high=0,
            approvability_verdict="pending",
            unresolved_threads=0,
            stack_readiness="standalone",
        )
        == "drafts_and_merged"
    )
    assert (
        classify_triage_bucket(
            state="open",
            quality_gate_passed=False,
            ci_state="passing",
            findings_critical=0,
            findings_high=0,
            approvability_verdict="pending",
            unresolved_threads=0,
            stack_readiness="standalone",
        )
        == "blocked_or_failing"
    )
    assert (
        classify_triage_bucket(
            state="open",
            quality_gate_passed=True,
            ci_state="passing",
            findings_critical=0,
            findings_high=0,
            approvability_verdict="would_approve",
            unresolved_threads=0,
            stack_readiness="blocked_by_parent",
        )
        == "waiting_on_author_or_stack"
    )
    assert (
        classify_triage_bucket(
            state="open",
            quality_gate_passed=True,
            ci_state="passing",
            findings_critical=0,
            findings_high=0,
            approvability_verdict="approved",
            unresolved_threads=0,
            stack_readiness="ready_in_stack",
        )
        == "ready_to_merge"
    )
    assert (
        classify_triage_bucket(
            state="open",
            quality_gate_passed=True,
            ci_state="passing",
            findings_critical=0,
            findings_high=0,
            approvability_verdict="needs_human",
            unresolved_threads=0,
            stack_readiness="standalone",
        )
        == "needs_review"
    )


def test_inbox_3_pr_stack_topology_cross_repo_isolation_filters_and_trigger(
    tmp_path: Path,
) -> None:
    client, csrf, _auth_store, bus = _build_inbox_test_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}

    prs_to_seed: list[dict[str, Any]] = [
        {
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 501,
            "title": "feat(auth): root stack slice",
            "author_login": "sohail",
            "state": "open",
            "head_ref": "stack/slice-1",
            "head_sha": "111111111111",
            "base_ref": "main",
            "quality_gate_grade": "A",
            "quality_gate_passed": True,
            "approvability_verdict": "approved",
            "ci_state": "passing",
            "detail": {"walkthrough": "Root auth slice"},
        },
        {
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 502,
            "title": "feat(api): middle stack slice",
            "author_login": "sohail",
            "state": "open",
            "head_ref": "stack/slice-2",
            "head_sha": "222222222222",
            "base_ref": "stack/slice-1",
            "quality_gate_grade": "A",
            "quality_gate_passed": True,
            "approvability_verdict": "would_approve",
            "ci_state": "passing",
        },
        {
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 503,
            "title": "feat(web): leaf UI stack slice",
            "author_login": "sohail",
            "state": "open",
            "head_ref": "stack/slice-3",
            "head_sha": "333333333333",
            "base_ref": "stack/slice-2",
            "quality_gate_grade": "B",
            "quality_gate_passed": True,
            "approvability_verdict": "needs_human",
            "ci_state": "passing",
        },
        # Cross-repo PR reusing "stack/slice-1" must NOT attach to openrabbit#501
        {
            "repository": "Sohail-Shaikh-07/ml-copilot",
            "pr_number": 77,
            "title": "fix(docker): pin container base digest",
            "author_login": "alex-sec",
            "state": "open",
            "head_ref": "fix/docker-pin",
            "head_sha": "444444444444",
            "base_ref": "main",
            "quality_gate_grade": "D",
            "quality_gate_passed": False,
            "findings_high": 2,
            "approvability_verdict": "blocked",
            "ci_state": "failing",
        },
        {
            "repository": "Sohail-Shaikh-07/ml-copilot",
            "pr_number": 78,
            "title": "wip(bench): draft latency harness",
            "author_login": "alex-sec",
            "state": "draft",
            "head_ref": "stack/slice-1",
            "head_sha": "555555555555",
            "base_ref": "main",
            "quality_gate_grade": "A",
            "quality_gate_passed": True,
            "approvability_verdict": "pending",
            "ci_state": "pending",
        },
    ]

    for payload in prs_to_seed:
        res = client.post("/api/v1/inbox/prs", json=payload, headers=headers)
        assert res.status_code == 201, res.text

    # Query full inbox
    listing = client.get("/api/v1/inbox/prs")
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 5
    assert body["repositories"] == [
        "Sohail-Shaikh-07/ml-copilot",
        "Sohail-Shaikh-07/openrabbit",
    ]
    counts = body["bucket_counts"]
    assert counts["all"] == 5
    assert counts["ready_to_merge"] == 1
    assert counts["waiting_on_author_or_stack"] == 2
    assert counts["blocked_or_failing"] == 1
    assert counts["drafts_and_merged"] == 1

    # Verify topological stack group ordering (501 -> 502 -> 503) & cross-repo isolation
    or_group = next(
        g for g in body["stack_groups"] if g["group_id"] == "Sohail-Shaikh-07/openrabbit#501"
    )
    assert or_group["is_stacked"] is True
    assert or_group["chain_depth"] == 3
    assert [p["pr_number"] for p in or_group["prs"]] == [501, 502, 503]
    assert or_group["prs"][0]["stack"]["readiness"] == "ready_in_stack"
    assert or_group["prs"][1]["stack"]["readiness"] == "blocked_by_parent"
    assert or_group["prs"][2]["stack"]["blocking_ancestors"] == [501, 502]

    ml_draft = next(
        p
        for p in body["items"]
        if p["repository"] == "Sohail-Shaikh-07/ml-copilot" and p["pr_number"] == 78
    )
    assert ml_draft["stack"]["is_stacked"] is False

    # Filter by stacked_only + bucket
    waiting_stacked = client.get(
        "/api/v1/inbox/prs",
        params={"stacked_only": "true", "bucket": "waiting_on_author_or_stack"},
    ).json()
    assert [p["pr_number"] for p in waiting_stacked["stack_groups"][0]["prs"]] == [
        502,
        503,
    ]
    assert waiting_stacked["stack_groups"][0]["trunk_branch"] == "main"
    # Bucket counts stay scoped to stacked_only filter (3 stacked PRs total)
    assert waiting_stacked["bucket_counts"]["all"] == 3

    # Single PR endpoint includes Mermaid diagram and detail payload
    detail_resp = client.get("/api/v1/inbox/prs/Sohail-Shaikh-07/openrabbit/502")
    assert detail_resp.status_code == 200
    pr_502 = detail_resp.json()["pull_request"]
    assert pr_502["stack"]["position_in_chain"] == 2
    assert "flowchart TD" in pr_502["stack"]["mermaid"]

    # Invalid URL inputs and missing PRs return clean 400 / 404
    assert client.get("/api/v1/inbox/prs/Sohail-Shaikh-07/openrabbit/0").status_code == 400
    assert client.get("/api/v1/inbox/prs/Sohail-Shaikh-07/openrabbit/999").status_code == 404
    assert (
        client.post(
            "/api/v1/inbox/prs",
            json={
                "repository": "Sohail-Shaikh-07/openrabbit",
                "pr_number": 600,
                "title": "bad url",
                "author_login": "sohail",
                "head_ref": "feat/bad-url",
                "html_url": "javascript:alert(1)",
            },
            headers=headers,
        ).status_code
        == 422
    )

    # Trigger re-review updates status to queued and emits SSE event
    trig = client.post(
        "/api/v1/inbox/prs/Sohail-Shaikh-07/openrabbit/503/trigger-review",
        json={"detection_mode": "ultra"},
        headers=headers,
    )
    assert trig.status_code == 200
    trig_pr = trig.json()["pull_request"]
    assert trig_pr["review_status"] == "queued"
    assert trig_pr["detection_mode"] == "ultra"
    assert any(ev.event_type == "review.queued" for ev in bus.recent_events())


def test_inbox_viewer_rbac_allows_reads_and_blocks_mutations(
    tmp_path: Path,
) -> None:
    client, _owner_csrf, auth_store, _bus = _build_inbox_test_app(tmp_path)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=212,
        login="inbox-viewer",
        display_name="Inbox Viewer",
        avatar_url="",
        default_role="viewer",
    )
    viewer_session = auth_store.create_session(user_id=viewer.user_id)

    client.cookies.set(SESSION_COOKIE_NAME, viewer_session.raw_token)
    assert client.get("/api/v1/inbox/prs").status_code == 200

    denied_upsert = client.post(
        "/api/v1/inbox/prs",
        json={
            "repository": "Sohail-Shaikh-07/openrabbit",
            "pr_number": 10,
            "title": "viewer cannot write",
            "author_login": "inbox-viewer",
            "head_ref": "feat/viewer",
        },
        headers={CSRF_HEADER_NAME: viewer_session.csrf_token},
    )
    assert denied_upsert.status_code == 403

    denied_trigger = client.post(
        "/api/v1/inbox/prs/Sohail-Shaikh-07/openrabbit/10/trigger-review",
        json={},
        headers={CSRF_HEADER_NAME: viewer_session.csrf_token},
    )
    assert denied_trigger.status_code == 403
