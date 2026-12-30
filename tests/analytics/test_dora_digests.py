"""Unit, integration, and security tests for analytics.dora_digests & DigestSettings (OP-205)."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from analytics import (
    ActivityCommitInput,
    DeploymentEventInput,
    DigestDeliveryService,
    DigestDeliveryStore,
    DigestReport,
    IncidentRecoveryInput,
    PullRequestLifecycleInput,
    ReleaseRefRecord,
    build_discord_digest_payload,
    build_executive_status_report,
    build_slack_digest_payload,
    compute_digest_schedule_window,
    compute_dora_metrics,
    compute_pr_velocity_metrics,
    validate_digest_webhook_url,
)
from configs import DigestSettings, Settings, validate_no_inline_secrets


def test_fresh_process_dora_digests_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import agents, analytics, configs, github_; "
            "assert callable(analytics.compute_dora_metrics); "
            "assert callable(analytics.compute_pr_velocity_metrics)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_digest_settings_rejects_inline_secrets_and_resolves_from_env() -> None:
    with pytest.raises(ValueError, match="not supported"):
        validate_no_inline_secrets(
            {"digests": {"slack_webhook_url": "https://hooks.slack.com/services/T1/B1/sec"}}
        )
    with pytest.raises(ValueError, match="not a literal URL"):
        DigestSettings(slack_webhook_url_env="https://hooks.slack.com/services/T1/B1/sec")

    settings = Settings(
        digests=DigestSettings(
            enabled=True,
            cadence="weekly",
            day_of_week=0,
            hour_utc=9,
            slack_webhook_url_env="CUSTOM_SLACK_HOOK",
            discord_webhook_url_env="CUSTOM_DISCORD_HOOK",
        )
    )
    fake_slack = "https://hooks.slack.com/services/" + "T000" + "/" + "B000" + "/" + "tok123"
    fake_discord = "https://discord.com/api/webhooks/" + "123456" + "/" + "discTok456"
    env = {"CUSTOM_SLACK_HOOK": fake_slack, "CUSTOM_DISCORD_HOOK": fake_discord}
    assert settings.resolved_slack_webhook_url(env) == fake_slack
    assert settings.resolved_discord_webhook_url(env) == fake_discord
    assert settings.resolved_slack_webhook_url({}) is None
    assert settings.resolved_digest_ledger_path().name == "digest_deliveries.db"


def test_compute_dora_metrics_elite_zero_incidents_and_high_tier_with_recovery() -> None:
    start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)  # 7 days

    # Elite team: 8 production deployments in 7 days (>1/day), 3h lead time, 0% failure rate.
    deployments = [
        DeploymentEventInput(
            deployment_id=f"dep-{idx}",
            deployed_at=start + timedelta(hours=18 * idx + 6),
            environment="production",
            succeeded=True,
        )
        for idx in range(8)
    ]
    prs = [
        PullRequestLifecycleInput(
            number=100 + idx,
            title=f"feat: slice {idx}",
            author_login="alice",
            created_at=start + timedelta(hours=18 * idx + 3),
            first_commit_at=start + timedelta(hours=18 * idx + 2),
            merged_at=start + timedelta(hours=18 * idx + 5),
            merged=True,
        )
        for idx in range(6)
    ]
    elite = compute_dora_metrics(
        repository="Sohail-Shaikh-07/openrabbit",
        period_start=start,
        period_end=end,
        deployments=deployments,
        pull_requests=prs,
    )
    assert elite.deployment_source == "events"
    assert elite.total_deployments == 8
    assert elite.deployment_frequency_tier == "elite"
    assert elite.lead_time_tier == "elite"
    assert elite.change_failure_rate_pct == 0.0
    assert elite.change_failure_rate_tier == "elite"
    assert elite.mttr_tier == "insufficient_data"
    # Zero incidents must NOT penalize an Elite 0%-CFR team!
    assert elite.overall_tier == "elite"


def test_compute_dora_metrics_incidents_staging_isolation_and_revert_fallback() -> None:
    start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)

    # Explicit staging-only deployments must NOT hallucinate production trunk deployments.
    staging_only = compute_dora_metrics(
        repository="org/repo",
        period_start=start,
        period_end=end,
        deployments=[
            DeploymentEventInput(
                deployment_id="stg-1",
                deployed_at=start + timedelta(days=1),
                environment="staging",
                succeeded=True,
            )
        ],
        pull_requests=[
            PullRequestLifecycleInput(
                number=1,
                title="feat: wip",
                author_login="alice",
                created_at=start + timedelta(hours=1),
                merged_at=start + timedelta(hours=4),
                merged=True,
            )
        ],
    )
    assert staging_only.deployment_source == "events"
    assert staging_only.total_deployments == 0
    assert staging_only.deployment_frequency_tier == "low"

    # Release-derived deployments with 1 linked incident + 1 open incident
    releases = [
        ReleaseRefRecord(ref_name="refs/tags/v2.2.0", released_at=start + timedelta(days=3)),
        ReleaseRefRecord(ref_name="refs/tags/v2.2.1", released_at=start + timedelta(days=4)),
    ]
    incidents = [
        IncidentRecoveryInput(
            incident_id="inc-1",
            started_at=start + timedelta(days=3, hours=1),
            resolved_at=start + timedelta(days=3, hours=3),  # 2.0h recovery -> high tier
            failed_deployment_id="v2.2.0",
        ),
        IncidentRecoveryInput(
            incident_id="inc-open",
            started_at=start + timedelta(days=5),
            resolved_at=None,
        ),
    ]
    rel_dora = compute_dora_metrics(
        repository="org/repo",
        period_start=start,
        period_end=end,
        release_refs=releases,
        incidents=incidents,
    )
    assert rel_dora.deployment_source == "releases"
    assert rel_dora.total_deployments == 2
    assert rel_dora.failed_deployments == 2
    assert rel_dora.change_failure_rate_pct == 100.0
    assert rel_dora.resolved_incidents_count == 1
    assert rel_dora.open_incidents_count == 1
    assert rel_dora.mttr_hours_median == 2.0
    assert rel_dora.mttr_tier == "high"

    # Trunk-merge fallback with revert PR pair (PR #51 reverts PR #50 45 minutes later)
    trunk_prs = [
        PullRequestLifecycleInput(
            number=50,
            title="feat: risky query",
            author_login="bob",
            created_at=start + timedelta(days=1),
            merged_at=start + timedelta(days=1, hours=2),
            merged=True,
        ),
        PullRequestLifecycleInput(
            number=51,
            title="revert: risky query",
            author_login="bob",
            created_at=start + timedelta(days=1, hours=2, minutes=15),
            merged_at=start + timedelta(days=1, hours=2, minutes=45),
            merged=True,
            is_hotfix_or_revert=True,
            reverts_pr_number=50,
        ),
    ]
    trunk_dora = compute_dora_metrics(
        repository="org/repo",
        period_start=start,
        period_end=end,
        pull_requests=trunk_prs,
    )
    assert trunk_dora.deployment_source == "trunk_merges"
    assert trunk_dora.total_deployments == 2
    assert trunk_dora.failed_deployments == 1
    assert trunk_dora.change_failure_rate_pct == 50.0
    assert trunk_dora.mttr_hours_median == 0.75
    assert trunk_dora.mttr_tier == "elite"


def test_compute_pr_velocity_metrics_turnaround_sizes_and_ai_resolution() -> None:
    start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)

    prs = [
        PullRequestLifecycleInput(
            number=1,
            title="feat: small fast PR",
            author_login="alice",
            created_at=start + timedelta(hours=1),
            first_ai_review_at=start + timedelta(hours=1, minutes=2),
            first_review_at=start + timedelta(hours=2),
            merged_at=start + timedelta(hours=5),
            merged=True,
            review_cycles=1,
            additions=30,
            deletions=10,
            ai_findings_total=2,
            ai_findings_fixed=2,
            auto_approved=True,
        ),
        PullRequestLifecycleInput(
            number=2,
            title="feat: large architecture PR",
            author_login="bob",
            created_at=start + timedelta(days=1),
            first_ai_review_at=start + timedelta(days=1, minutes=4),
            first_review_at=start + timedelta(days=1, hours=3),
            merged_at=start + timedelta(days=2),
            merged=True,
            review_cycles=3,
            additions=900,
            deletions=250,
            ai_findings_total=4,
            ai_findings_fixed=3,
            auto_approved=False,
        ),
        # Unmerged draft and dependabot PR should be excluded by default
        PullRequestLifecycleInput(
            number=3,
            title="wip: draft",
            author_login="alice",
            created_at=start + timedelta(days=2),
            is_draft=True,
            merged=False,
        ),
        PullRequestLifecycleInput(
            number=4,
            title="chore(deps): bump ruff",
            author_login="dependabot[bot]",
            created_at=start + timedelta(days=2),
            merged_at=start + timedelta(days=2, hours=1),
            merged=True,
        ),
    ]
    vel = compute_pr_velocity_metrics(
        repository="Sohail-Shaikh-07/openrabbit",
        period_start=start,
        period_end=end,
        pull_requests=prs,
    )
    assert vel.opened_prs == 2
    assert vel.merged_prs == 2
    assert vel.pr_size_distribution["xs"] == 1
    assert vel.pr_size_distribution["xl"] == 1
    assert vel.time_to_first_ai_review_minutes_median == 3.0
    assert vel.average_review_cycles == 2.0
    assert vel.ai_findings_detected == 6
    assert vel.ai_findings_fixed == 5
    assert vel.ai_fix_resolution_rate_pct == 83.3
    assert vel.auto_approved_prs == 1
    assert vel.auto_approval_rate_pct == 50.0


def test_compute_digest_schedule_window_all_cadences() -> None:
    # 2026-12-07 is a Monday (weekday=0), ISO week 50 (even) -> weekly & monthly due at 09:30 UTC
    mon_dec7 = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)
    due_d, key_d, s_d, e_d = compute_digest_schedule_window(mon_dec7, cadence="daily", hour_utc=9)
    assert due_d is True
    assert key_d == "daily-2026-12-07"
    assert (e_d - s_d) == timedelta(days=1)

    due_w, key_w, _, _ = compute_digest_schedule_window(
        mon_dec7, cadence="weekly", day_of_week=0, hour_utc=9
    )
    assert due_w is True
    assert key_w.startswith("weekly-2026-W")

    # Before hour_utc -> not due yet
    early = datetime(2026, 12, 7, 8, 59, tzinfo=UTC)
    due_early, _, _, _ = compute_digest_schedule_window(
        early, cadence="weekly", day_of_week=0, hour_utc=9
    )
    assert due_early is False

    # Monthly on first Monday of December (Dec 7) covers exact November calendar month
    due_m, key_m, s_m, e_m = compute_digest_schedule_window(
        mon_dec7, cadence="monthly", day_of_week=0, hour_utc=9
    )
    assert due_m is True
    assert key_m == "monthly-2026-12"
    assert s_m == datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    assert e_m == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

    # Biweekly fires on odd ISO weeks
    mon_dec14 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)  # ISO week 51 (odd)
    due_bw, key_bw, s_bw, e_bw = compute_digest_schedule_window(
        mon_dec14, cadence="biweekly", day_of_week=0, hour_utc=9
    )
    assert due_bw is True
    assert key_bw.startswith("biweekly-2026-B")
    assert (e_bw - s_bw) == timedelta(days=14)


def test_ssrf_webhook_url_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Scheme, credentials, localhost, private literals, IPv4-mapped IPv6, numeric encodings, zone IDs
    for bad_url in (
        "http://hooks.slack.com/services/T/B/X",
        "file:///etc/passwd",
        "https://user:pass@hooks.slack.com/services/T/B/X",
        "https://localhost/hook",
        "https://metadata.internal/hook",
        "https://127.0.0.1/hook",
        "https://10.0.0.5/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/hook",
        "https://[::ffff:169.254.169.254]/hook",
        "https://[fe80::1%25eth0]/hook",
        "https://2130706433/hook",
        "https://127.1/hook",
        "https://0x7f.0.0.1/hook",
    ):
        with pytest.raises(ValueError):
            validate_digest_webhook_url(bad_url, allow_private_hosts=False, resolve_dns=False)

    # Simulated DNS rebinding / private A-record resolution
    def _fake_private_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_private_dns)
    with pytest.raises(ValueError, match="private or loopback"):
        validate_digest_webhook_url(
            "https://evil-rebind.example.com/hook",
            allow_private_hosts=False,
            resolve_dns=True,
        )

    def _fake_public_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("34.226.14.55", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_public_dns)
    valid = validate_digest_webhook_url(
        "https://hooks.slack.com/services/T0/B0/secret",
        allow_private_hosts=False,
        resolve_dns=True,
    )
    assert valid.startswith("https://hooks.slack.com/")


@pytest.mark.asyncio
async def test_slack_discord_payloads_idempotent_delivery_and_token_redaction(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)

    dora = compute_dora_metrics(
        repository="org/repo<!channel>@everyone",
        period_start=start,
        period_end=end,
        deployments=[
            DeploymentEventInput(
                deployment_id="d1",
                deployed_at=start + timedelta(days=1),
                succeeded=True,
            )
        ],
    )
    vel = compute_pr_velocity_metrics(
        repository="org/repo<!channel>@everyone",
        period_start=start,
        period_end=end,
        pull_requests=[
            PullRequestLifecycleInput(
                number=1,
                title="feat: ship",
                author_login="alice",
                created_at=start + timedelta(hours=2),
                merged_at=start + timedelta(hours=8),
                merged=True,
                additions=40,
                deletions=10,
            )
        ],
    )
    exec_report = build_executive_status_report(
        repository="org/repo<!channel>@everyone",
        commits=[
            ActivityCommitInput(
                sha="abc1234",
                message="feat: ship <!here> @everyone",
                authored_at=start + timedelta(hours=5),
                author_login="alice",
                is_landed=True,
            )
        ],
        period_start=start,
        period_end=end,
    )
    digest = DigestReport(
        repository="org/repo<!channel>@everyone",
        cadence="weekly",
        period_key="weekly-2026-W51",
        period_start=start,
        period_end=end,
        dora=dora,
        velocity=vel,
        executive_status=exec_report,
    )

    slack_payload = build_slack_digest_payload(digest)
    slack_raw = json.dumps(slack_payload)
    assert "<!channel>" not in slack_raw
    assert "<!here>" not in slack_raw

    discord_payload = build_discord_digest_payload(digest)
    assert discord_payload["allowed_mentions"] == {"parse": []}
    assert len(discord_payload["embeds"][0]["fields"]) == 8

    # Test delivery service with SQLite idempotency ledger, redirect refusal, and token redaction
    calls: list[str] = []
    secret_token = "SUPER_SECRET_" + "WEBHOOK_TOKEN_999"

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if "redirect.example.com" in request.url.host:
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        if "fail.example.com" in request.url.host:
            raise httpx.ConnectError(f"Failed connecting to {request.url}")
        return httpx.Response(200, text="ok")

    store = DigestDeliveryStore(tmp_path / "digests.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as mock_client:
        service = DigestDeliveryService(
            store=store,
            http_client=mock_client,
            resolve_dns=False,
        )
        slack_url = f"https://hooks.slack.com/services/T1/B1/{secret_token}"
        discord_url = f"https://discord.com/api/webhooks/999/{secret_token}"

        first_outcomes = await service.publish_digest(
            digest,
            slack_webhook_url=slack_url,
            discord_webhook_url=discord_url,
        )
        assert len(first_outcomes) == 2
        assert all(o.delivered is True for o in first_outcomes)
        assert len(calls) == 2

        # Second call for same period_key is idempotently skipped without network I/O!
        second_outcomes = await service.publish_digest(
            digest,
            slack_webhook_url=slack_url,
            discord_webhook_url=discord_url,
        )
        assert all(o.skipped_duplicate is True and o.delivered is False for o in second_outcomes)
        assert len(calls) == 2

        # Redirect response (302) is refused
        redirect_digest = DigestReport(
            repository="org/repo",
            cadence="weekly",
            period_key="weekly-2026-W52",
            period_start=start,
            period_end=end,
            dora=dora,
        )
        redir_out = await service.publish_digest(
            redirect_digest,
            slack_webhook_url=f"https://redirect.example.com/hook/{secret_token}",
        )
        assert redir_out[0].delivered is False
        assert redir_out[0].status_code == 302

        # Network error redacts full webhook URL so bearer token never leaks
        err_digest = DigestReport(
            repository="org/repo",
            cadence="daily",
            period_key="daily-2026-12-22",
            period_start=start,
            period_end=end,
            dora=dora,
        )
        err_out = await service.publish_digest(
            err_digest,
            slack_webhook_url=f"https://fail.example.com/hook/{secret_token}",
        )
        assert err_out[0].delivered is False
        assert err_out[0].error is not None
        assert secret_token not in err_out[0].error
        assert "[REDACTED_WEBHOOK_URL]" in err_out[0].error
