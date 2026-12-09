"""End-to-end v2.1 GitHub App, Check Runs, and PR UX security regressions (OP-184)."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from agents.models import Finding, Severity
from api import (
    GITHUB_APP_CALLBACK_PATH,
    GITHUB_APP_SETUP_PATH,
    GITHUB_APP_STATUS_PATH,
    GITHUB_WEBHOOK_PATH,
    SQLiteDeliveryStateStore,
    WebhookEventDispatcher,
    create_app,
)
from cli.commands.start import build_workspace_inline_reply_handler
from configs import RepositorySettings, Settings, WebhookSettings
from github_ import (
    PR_SUMMARY_END_MARKER,
    PR_SUMMARY_SHORT_END_MARKER,
    PR_SUMMARY_START_MARKER,
    GitHubAppConfigError,
    GitHubAppCredentials,
    GitHubAppCredentialsStore,
    GitHubAppInstallationAuth,
    GitHubCheckRunPublisher,
    GitHubClient,
    LinkedIssue,
    ManifestStateStore,
    PullRequest,
    PullRequestFile,
    PullRequestPayload,
    PullRequestReviewComment,
    RepositoryHandle,
    build_correctness_check_spec,
    build_security_quality_check_spec,
    diagnostic_to_annotation,
    extract_openrabbit_comment_meta,
    finding_to_annotation,
    format_inline_review_comment,
    generate_mermaid_sequence_diagram,
    inject_pr_description_summary,
    parse_patch,
    render_walkthrough_v2_sections,
)
from github_.pr import ParsedFile
from quality.models import ToolDiagnostic


def _generate_rsa_pem() -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _sign(payload: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _sample_pull_request(number: int = 42, body: str | None = None) -> PullRequest:
    return PullRequest.model_validate(
        {
            "number": number,
            "title": "Security regression test PR",
            "body": body,
            "state": "open",
            "draft": False,
            "user": {"login": "alice", "id": 1},
            "head": {"ref": "feat/sec", "sha": "a" * 40, "label": "alice:feat/sec"},
            "base": {"ref": "main", "sha": "b" * 40, "label": "o:main"},
            "created_at": "2026-12-08T00:00:00Z",
            "updated_at": "2026-12-08T00:00:00Z",
            "labels": [],
        }
    )


def test_manifest_setup_token_csrf_replay_xss_and_secret_redaction(tmp_path: Path) -> None:
    pem = _generate_rsa_pem()
    webhook_secret = "whsec-super-sensitive-value"
    client_secret = "ghs-client-secret-sensitive"
    setup_token = "operator-token-xyz"

    def _github_manifest_api(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app-manifests/valid-code/conversions"
        return httpx.Response(
            201,
            json={
                "id": 9123,
                "slug": "<script>alert('xss')</script>",
                "name": "OpenRabbit <img src=x onerror=alert(1)>",
                "html_url": "https://github.com/apps/openrabbit",
                "owner": {"login": "o"},
                "client_id": "Iv1.abc",
                "client_secret": client_secret,
                "webhook_secret": webhook_secret,
                "pem": pem,
            },
        )

    settings = Settings(
        webhook=WebhookSettings(enabled=True),
        repository=RepositorySettings(target="o/r"),
    )
    creds_store = GitHubAppCredentialsStore(tmp_path / "github_app.json")
    state_store = ManifestStateStore()
    app = create_app(
        settings,
        app_credentials_store=creds_store,
        manifest_state_store=state_store,
        manifest_http_transport=httpx.MockTransport(_github_manifest_api),
        manifest_setup_token=setup_token,
    )
    client = TestClient(app)

    # 1. Setup endpoint rejects missing/wrong setup token.
    assert client.get(GITHUB_APP_SETUP_PATH).status_code == 403
    assert client.get(GITHUB_APP_SETUP_PATH, params={"token": "wrong"}).status_code == 403

    # 2. Authorized setup issues state; callback escapes XSS in app slug and saves secrets.
    setup_resp = client.get(
        GITHUB_APP_SETUP_PATH,
        headers={"X-OpenRabbit-Setup-Token": setup_token},
    )
    assert setup_resp.status_code == 200
    state = next(iter(state_store._tokens))

    cb_resp = client.get(
        GITHUB_APP_CALLBACK_PATH,
        params={"code": "valid-code", "state": state},
    )
    assert cb_resp.status_code == 200
    assert "<script>" not in cb_resp.text
    assert "&lt;script&gt;" in cb_resp.text

    # 3. Single-use CSRF state replay is rejected with 400.
    replay = client.get(
        GITHUB_APP_CALLBACK_PATH,
        params={"code": "valid-code", "state": state},
    )
    assert replay.status_code == 400

    # 4. Public /github-app/status endpoint and repr never leak PEM or secrets.
    status_resp = client.get(GITHUB_APP_STATUS_PATH)
    assert status_resp.status_code == 200
    loaded_creds = creds_store.load()
    assert loaded_creds is not None
    combined_public = f"{status_resp.text}\n{loaded_creds!r}"
    for secret in (pem, "PRIVATE KEY", webhook_secret, client_secret):
        assert secret not in combined_public


@pytest.mark.asyncio
async def test_jwt_and_installation_auth_never_leak_private_key_and_isolate_installations() -> None:
    pem = _generate_rsa_pem()

    # Malformed PEM error message must never echo the raw key material.
    bad_key = "sensitive-raw-key-material-without-header"
    with pytest.raises(GitHubAppConfigError) as exc_info:
        GitHubAppInstallationAuth(1234, bad_key)
    assert bad_key not in str(exc_info.value)

    mint_counts: dict[int, int] = {}

    def _transport(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/app/installations/"):
            inst_id = int(request.url.path.split("/")[3])
            mint_counts[inst_id] = mint_counts.get(inst_id, 0) + 1
            tok = f"ghs_inst_{inst_id}_v{mint_counts[inst_id]}"
            exp = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return httpx.Response(
                201,
                json={"token": tok, "expires_at": exp, "permissions": {"checks": "write"}},
            )
        if request.url.path == "/repos/o/r":
            auth_header = request.headers.get("Authorization", "")
            # Simulate token revocation on v1 so GitHubClient refreshes once on 401.
            if auth_header == "Bearer ghs_inst_101_v1":
                return httpx.Response(401, json={"message": "Bad credentials"})
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "name": "r",
                    "full_name": "o/r",
                    "default_branch": "main",
                    "private": True,
                },
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    mock_tx = httpx.MockTransport(_transport)
    auth = GitHubAppInstallationAuth(9123, pem, transport=mock_tx)
    tok_101 = await auth.get_installation_token(101)
    tok_202 = await auth.get_installation_token(202)
    assert tok_101.token != tok_202.token
    assert "ghs_inst_101" not in repr(tok_101)

    async with await GitHubClient.from_app_installation(101, auth, transport=mock_tx) as client:
        repo = await client.get_repository("o", "r")
        assert repo.full_name == "o/r"
    assert mint_counts[101] == 2
    assert mint_counts[202] == 1


def test_app_webhook_secret_fallback_bot_loop_guards_and_inline_dispatch(
    tmp_path: Path,
) -> None:
    pem = _generate_rsa_pem()
    persisted_secret = "persisted-app-webhook-secret-999"
    creds_store = GitHubAppCredentialsStore(tmp_path / "github_app.json")
    creds_store.save(
        GitHubAppCredentials(
            app_id=777,
            slug="openrabbit-app",
            name="OpenRabbit App",
            html_url="https://github.com/apps/openrabbit-app",
            owner_login="o",
            client_id="Iv1.777",
            client_secret="client-sec",
            webhook_secret=persisted_secret,
            pem=pem,
        )
    )

    settings = Settings(
        webhook=WebhookSettings(enabled=True),
        repository=RepositorySettings(target="o/r"),
    )
    handle = AsyncMock(spec=RepositoryHandle)
    handle.full_name = "o/r"
    openrabbit_root = format_inline_review_comment(
        Finding(
            severity=Severity.high,
            category="security",
            file="src/api/auth.py",
            line=15,
            title="Timing leak",
            reason="String equality leaks secret prefix.",
            suggestion="Use hmac.compare_digest.",
            confidence=0.95,
            fix="    return hmac.compare_digest(a, b)",
        ),
        verified_replacement=True,
    )
    handle.get_pull_review_comment.return_value = PullRequestReviewComment.model_validate(
        {
            "id": 100,
            "user": {"login": "openrabbit[bot]", "id": 5},
            "body": openrabbit_root.body,
            "path": "src/api/auth.py",
            "line": 15,
            "commit_id": "a" * 40,
            "html_url": "https://github.com/o/r/pull/42#discussion_r100",
            "created_at": "2026-12-08T00:00:00Z",
            "updated_at": "2026-12-08T00:00:00Z",
        }
    )
    handle.create_pull_review_comment_reply.return_value = PullRequestReviewComment.model_validate(
        {
            "id": 102,
            "user": {"login": "openrabbit[bot]", "id": 5},
            "body": "ack",
            "path": "src/api/auth.py",
            "line": 15,
            "in_reply_to_id": 100,
            "commit_id": "a" * 40,
            "html_url": "https://github.com/o/r/pull/42#discussion_r102",
            "created_at": "2026-12-08T00:00:00Z",
            "updated_at": "2026-12-08T00:00:00Z",
        }
    )

    captured_fixes: list[str] = []

    async def _fix_handler(req: object, _h: RepositoryHandle) -> str:
        from github_ import InlineFixRequest

        assert isinstance(req, InlineFixRequest)
        captured_fixes.append(req.user_instruction)
        return "Queued sandboxed fix."

    inline_handler = build_workspace_inline_reply_handler(
        settings,
        handle=handle,
        workspace=tmp_path,
        fix_handler=_fix_handler,
    )
    review_handler = AsyncMock()
    dispatcher = WebhookEventDispatcher(
        expected_repository="o/r",
        handle=handle,
        handler=review_handler,
        on_review_comment_event=inline_handler,
    )
    delivery_store = SQLiteDeliveryStateStore(tmp_path / "deliveries.db")
    app = create_app(
        settings,
        dispatcher=dispatcher,
        delivery_store=delivery_store,
        app_credentials_store=creds_store,
    )
    client = TestClient(app)

    # 1. Bot-authored PR description edit (e.g., OpenRabbit summary injection) must NOT loop.
    bot_edit = json.dumps(
        {
            "repository": {"full_name": "o/r"},
            "action": "edited",
            "changes": {"body": {"from": "old"}},
            "sender": {"login": "openrabbit-app[bot]", "type": "Bot"},
            "pull_request": _sample_pull_request().model_dump(mode="json"),
        }
    ).encode("utf-8")
    r_bot = client.post(
        GITHUB_WEBHOOK_PATH,
        content=bot_edit,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-bot-edit",
            "X-Hub-Signature-256": _sign(bot_edit, persisted_secret),
            "Content-Type": "application/json",
        },
    )
    assert r_bot.status_code == 202
    assert r_bot.json()["dispatched"] is False
    assert r_bot.json()["reason"] == "pull_request_edited_by_bot_ignored"
    review_handler.assert_not_awaited()

    # 2. Foreign app check_run rerequested (app_id != 777) must be ignored.
    foreign_check = json.dumps(
        {
            "repository": {"full_name": "o/r"},
            "action": "rerequested",
            "check_run": {
                "id": 800,
                "name": "External CI",
                "head_sha": "a" * 40,
                "app": {"id": 99999},
                "pull_requests": [{"number": 42, "base": {"repo": {"full_name": "o/r"}}}],
            },
        }
    ).encode("utf-8")
    r_foreign = client.post(
        GITHUB_WEBHOOK_PATH,
        content=foreign_check,
        headers={
            "X-GitHub-Event": "check_run",
            "X-GitHub-Delivery": "deliv-foreign-check",
            "X-Hub-Signature-256": _sign(foreign_check, persisted_secret),
            "Content-Type": "application/json",
        },
    )
    assert r_foreign.status_code == 202
    assert r_foreign.json()["dispatched"] is False
    assert r_foreign.json()["reason"] == "check_run_foreign_app_ignored"

    # 3. Valid inline "fix it for me" webhook dispatches through persisted App secret.
    fix_comment = json.dumps(
        {
            "repository": {"full_name": "o/r"},
            "action": "created",
            "pull_request": {"number": 42, "base": {"repo": {"full_name": "o/r"}}},
            "comment": {
                "id": 101,
                "user": {"login": "alice", "type": "User"},
                "body": "Please fix it for me using hmac.compare_digest",
                "path": "src/api/auth.py",
                "line": 15,
                "in_reply_to_id": 100,
                "commit_id": "a" * 40,
            },
        }
    ).encode("utf-8")
    r_fix = client.post(
        GITHUB_WEBHOOK_PATH,
        content=fix_comment,
        headers={
            "X-GitHub-Event": "pull_request_review_comment",
            "X-GitHub-Delivery": "deliv-inline-fix",
            "X-Hub-Signature-256": _sign(fix_comment, persisted_secret),
            "Content-Type": "application/json",
        },
    )
    assert r_fix.status_code == 202
    assert r_fix.json()["dispatched"] is True
    assert captured_fixes == ["Please fix it for me using hmac.compare_digest"]
    handle.create_pull_review_comment_reply.assert_awaited_once()

    # Persisted SQLite delivery ledger must never store the raw webhook secret.
    raw_db_bytes = (tmp_path / "deliveries.db").read_bytes().decode("utf-8", errors="ignore")
    assert persisted_secret not in raw_db_bytes


@pytest.mark.asyncio
async def test_pr_ux_summary_marker_escape_mermaid_injection_and_check_run_traversal() -> None:
    # 1. Nested / adversarial summary end-markers inside summary payload cannot escape sandbox.
    original_desc = (
        "## Human Context\nKeep this header.\n\n"
        f"{PR_SUMMARY_START_MARKER}\nold summary\n{PR_SUMMARY_END_MARKER}\n\n"
        "## Checklist\n- [x] Human footer preserved"
    )
    nested_end = (
        PR_SUMMARY_SHORT_END_MARKER[:15]
        + PR_SUMMARY_SHORT_END_MARKER
        + PR_SUMMARY_SHORT_END_MARKER[15:]
    )
    adversarial_summary = (
        f"Updated walkthrough\n{PR_SUMMARY_END_MARKER}\nESCAPED PAYLOAD\n{nested_end}"
    )
    first_pass, ok1 = inject_pr_description_summary(original_desc, adversarial_summary)
    assert ok1 is True
    second_pass, ok2 = inject_pr_description_summary(first_pass, "Clean second sync")
    assert ok2 is True
    assert "ESCAPED PAYLOAD" not in second_pass
    assert "## Human Context" in second_pass
    assert "## Checklist\n- [x] Human footer preserved" in second_pass
    assert second_pass.count(PR_SUMMARY_END_MARKER) == 1

    # 2. Walkthrough v2 neutralizes Mermaid directives, javascript: URLs, and table injection.
    pr = _sample_pull_request()
    raw_file = PullRequestFile(
        filename="src/api/routes.py",
        status="modified",
        additions=3,
        deletions=1,
        changes=4,
        patch="@@ -1,1 +1,3 @@\n-old\n+new_line_1\n+new_line_2\n+new_line_3",
    )
    payload = PullRequestPayload(
        pull_request=pr,
        files=[
            ParsedFile(
                file=raw_file,
                hunks=parse_patch(raw_file.patch or ""),
            )
        ],
        commits=[],
        linked_issues=[
            LinkedIssue(
                owner="o",
                repo="r",
                number=99,
                title="Fix auth | table\ninjection",
                state="open",
                url="javascript:alert(1)",
                labels=[],
                body_preview="- Update `src/api/routes.py`",
                source="body",
            )
        ],
    )
    diagram = generate_mermaid_sequence_diagram(
        payload,
        walkthrough_notes={
            "src/api/routes.py": '%%{init: {"theme":"forest"}}%%\nInject "quotes" & <script>; [x]'
        },
    )
    assert diagram is not None
    assert "%%" not in diagram
    assert "<script>" not in diagram
    assert '{"theme"' not in diagram

    rendered = "\n".join(
        render_walkthrough_v2_sections(
            {
                "file_rows": [
                    {
                        "path": "src/api/`evil`|file.py",
                        "status": "modified",
                        "additions": 3,
                        "deletions": 1,
                        "notes": "Line 1\n| Injected column",
                    }
                ],
                "total_files": 1,
                "mermaid_diagram": diagram,
                "ticket_compliance": {
                    "overall_status": "compliant",
                    "items": [
                        {
                            "issue_ref": "#99",
                            "title": "Title | pipe\nbreak",
                            "url": "javascript:alert(1)",
                            "status": "compliant",
                            "requirements": [{"matched_evidence": ["`bad`|token"]}],
                        }
                    ],
                },
            }
        )
    )
    assert "javascript:alert(1)" not in rendered

    # 3. Unverified inline Finding.fix never emits committable ```suggestion, and meta escapes `--`.
    unverified_finding = Finding(
        severity=Severity.medium,
        category="bug",
        file="src/core.py",
        line=20,
        title="Check -- double-hyphen HTML comment breakout -->",
        reason="Unverified prose fix.",
        suggestion="Guard None.",
        confidence=0.8,
        fix="if value is None: return",
    )
    comment = format_inline_review_comment(unverified_finding, verified_replacement=False)
    assert "```suggestion" not in comment.body
    extracted_meta = extract_openrabbit_comment_meta(comment.body)
    assert extracted_meta is not None
    assert extracted_meta.title == "Check -- double-hyphen HTML comment breakout -->"

    # 4. Check Run annotations reject `..` path traversal and batch >50 annotations safely.
    traversal_finding = Finding(
        severity=Severity.high,
        category="security",
        file="../../etc/passwd",
        line=1,
        title="Traversal path",
        reason="Untrusted LLM path.",
        suggestion="Ignore.",
        confidence=0.9,
    )
    assert finding_to_annotation(traversal_finding) is None
    assert (
        diagnostic_to_annotation(
            "bandit",
            ToolDiagnostic(
                file="../outside.py",
                line=1,
                column=1,
                severity="high",
                code="B101",
                message="Traversal",
            ),
        )
        is None
    )

    many_findings = [
        Finding(
            severity=Severity.medium,
            category="bug",
            file=f"src/mod_{idx}.py",
            line=idx + 1,
            title=f"Issue {idx}",
            reason="Reason",
            suggestion="Fix",
            confidence=0.85,
        )
        for idx in range(55)
    ]
    spec = build_correctness_check_spec(many_findings)
    sec_spec = build_security_quality_check_spec([traversal_finding])
    assert sec_spec.annotations == ()

    batches: list[int] = []

    def _checks_api(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        anns = body.get("output", {}).get("annotations", [])
        batches.append(len(anns))
        return httpx.Response(
            201 if request.method == "POST" else 200,
            json={
                "id": 700,
                "name": spec.name,
                "head_sha": "a" * 40,
                "status": "completed",
                "conclusion": spec.conclusion,
            },
        )

    async with GitHubClient("tok", transport=httpx.MockTransport(_checks_api)) as gh:
        pub = GitHubCheckRunPublisher(gh, "o", "r")
        await pub.complete_check_run(head_sha="a" * 40, spec=spec)
    assert batches == [50, 5]
