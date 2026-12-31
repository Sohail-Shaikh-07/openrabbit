"""Unit, integration, SBOM, compliance, secret-redaction, and RBAC tests for `/api/v1/security` (OP-215)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from api import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    PlatformAuthStore,
    PlatformEventBus,
    SecurityDashboardStore,
    create_app,
)
from configs import PlatformAuthSettings, Settings


def _build_security_app(
    tmp_path: Path,
) -> tuple[TestClient, str, PlatformAuthStore, PlatformEventBus]:
    boot_tok = "sec-boot-" + "token-215"
    settings = Settings(
        platform_auth=PlatformAuthSettings(
            enabled=True,
            bootstrap_token_env="TEST_SEC_BOOT",
            cookie_secure=False,
            sqlite_path=str(tmp_path / "auth.db"),
        )
    )
    auth_store = PlatformAuthStore(tmp_path / "auth.db")
    sec_store = SecurityDashboardStore(tmp_path / "sec.db")
    bus = PlatformEventBus()
    app = create_app(
        settings,
        auth_store=auth_store,
        security_store=sec_store,
        event_bus=bus,
        auth_env={"TEST_SEC_BOOT": boot_tok},
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/token-login",
        json={"token": boot_tok, "login": "sec-owner"},
    )
    assert resp.status_code == 200
    return client, resp.json()["csrf_token"], auth_store, bus


def test_security_posture_secret_redaction_findings_sbom_and_compliance_export(
    tmp_path: Path,
) -> None:
    client, csrf, _auth, bus = _build_security_app(tmp_path)
    headers = {CSRF_HEADER_NAME: csrf}
    repo_path = "/api/v1/security/posture/Sohail-Shaikh-07/openrabbit"

    # Default posture passes with Grade B (1 low HLTH002 finding)
    default_posture = client.get(repo_path)
    assert default_posture.status_code == 200
    assert default_posture.json()["scorecard"]["overall_grade"] == "B"
    assert default_posture.json()["scorecard"]["passed"] is True

    # Upsert posture containing an accidental synthetic GitHub token -> redacted before storage!
    synthetic_pat = "ghp_" + ("A1b2C3d4E5f6" * 3)
    put_res = client.put(
        repo_path,
        json={
            "policy": {
                "enabled": True,
                "blocking": True,
                "min_overall_grade": "B",
                "min_security_grade": "B",
                "max_critical_findings": 0,
            },
            "duplicated_lines": 0,
            "total_changed_lines": 400,
            "findings": [
                {
                    "finding_id": "sec-pat-leak",
                    "scanner": "secrets",
                    "rule_id": "SEC001",
                    "severity": "critical",
                    "category": "security",
                    "file": "scripts/sync.py",
                    "line": 12,
                    "title": "Hardcoded GitHub PAT detected",
                    "reason": f"Found token {synthetic_pat} in script.",
                    "suggestion": "Move to GITHUB_TOKEN env var.",
                },
                {
                    "finding_id": "iac-actions-inject",
                    "scanner": "iac",
                    "rule_id": "IAC002",
                    "severity": "high",
                    "category": "security",
                    "file": ".github/workflows/pr.yml",
                    "line": 28,
                    "title": "Untrusted expression in workflow run block",
                    "reason": "Shell command injection via PR title.",
                    "suggestion": "Pass via env: variable.",
                },
            ],
            "dependencies": [
                {
                    "name": "fastapi",
                    "version": "0.115.6",
                    "ecosystem": "PyPI",
                    "source_file": "requirements.txt",
                    "manifest_format": "requirements.txt",
                }
            ],
        },
        headers=headers,
    )
    assert put_res.status_code == 200, put_res.text
    assert synthetic_pat not in put_res.text
    updated = put_res.json()
    assert updated["scorecard"]["passed"] is False
    assert updated["scorecard"]["overall_grade"] in {"D", "E", "F"}
    assert updated["scanner_counts"]["secrets"] == 1
    assert updated["scanner_counts"]["iac"] == 1

    # Filter findings by scanner + CWE search
    sec_only = client.get(
        "/api/v1/security/findings",
        params={"repository": "Sohail-Shaikh-07/openrabbit", "scanner": "secrets"},
    ).json()
    assert sec_only["total"] == 1
    assert sec_only["items"][0]["is_cwe_top_25"] is True
    assert "CWE-798" in sec_only["items"][0]["cwe_ids"]

    # Compliance report reflects OWASP 2021, CWE Top 25, and SOC2 violations
    comp_resp = client.get("/api/v1/security/compliance/Sohail-Shaikh-07/openrabbit")
    assert comp_resp.status_code == 200
    comp_body = comp_resp.json()
    assert comp_body["compliance"]["compliant"] is False
    assert comp_body["compliance"]["cwe_top_25_violation_count"] >= 1
    assert "CC6.1" in comp_body["compliance"]["soc2_impacted_controls"]
    assert "OWASP Top 10 2021" in comp_body["markdown"]

    # Generate CycloneDX 1.5 and SPDX 2.3 SBOMs from inline manifest
    cdx = client.post(
        "/api/v1/security/sbom",
        json={
            "format": "cyclonedx",
            "project_name": "openrabbit",
            "project_version": "2.4.0",
            "manifest_filename": "requirements.txt",
            "manifest_content": "fastapi==0.115.6\nhttpx==0.28.1\n",
        },
        headers=headers,
    )
    assert cdx.status_code == 200
    assert cdx.json()["sbom"]["bomFormat"] == "CycloneDX"
    assert cdx.json()["component_count"] == 2

    spdx = client.post(
        "/api/v1/security/sbom",
        json={
            "format": "spdx",
            "project_name": "openrabbit",
            "project_version": "2.4.0",
            "manifest_filename": "requirements.txt",
            "manifest_content": "fastapi==0.115.6\n",
        },
        headers=headers,
    )
    assert spdx.status_code == 200
    assert spdx.json()["sbom"]["spdxVersion"] == "SPDX-2.3"

    # Reject XXE DOCTYPE in Maven pom.xml (400) and path traversal in finding file (422)
    xxe_pom = (
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><project/>'
    )
    assert (
        client.post(
            "/api/v1/security/sbom",
            json={
                "format": "cyclonedx",
                "manifest_filename": "pom.xml",
                "manifest_content": xxe_pom,
            },
            headers=headers,
        ).status_code
        == 400
    )
    assert (
        client.put(
            repo_path,
            json={
                "findings": [
                    {
                        "finding_id": "bad-path",
                        "file": "../../etc/shadow",
                        "title": "traversal",
                    }
                ]
            },
            headers=headers,
        ).status_code
        == 422
    )
    assert any(ev.event_type == "security.posture_updated" for ev in bus.recent_events())


def test_security_viewer_rbac_allows_reads_and_sbom_but_blocks_posture_write(
    tmp_path: Path,
) -> None:
    client, _csrf, auth_store, _bus = _build_security_app(tmp_path)
    viewer = auth_store.upsert_oauth_user(
        github_user_id=215,
        login="sec-viewer",
        display_name="Viewer",
        avatar_url="",
        default_role="viewer",
    )
    sess = auth_store.create_session(user_id=viewer.user_id)
    v_client = TestClient(client.app)
    v_client.cookies.set(SESSION_COOKIE_NAME, sess.raw_token)
    v_headers = {CSRF_HEADER_NAME: sess.csrf_token}

    assert v_client.get("/api/v1/security/posture/Sohail-Shaikh-07/openrabbit").status_code == 200
    assert (
        v_client.post(
            "/api/v1/security/sbom",
            json={"format": "cyclonedx"},
            headers=v_headers,
        ).status_code
        == 200
    )
    assert (
        v_client.put(
            "/api/v1/security/posture/Sohail-Shaikh-07/openrabbit",
            json={"findings": []},
            headers=v_headers,
        ).status_code
        == 403
    )
