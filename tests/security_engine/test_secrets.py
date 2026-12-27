"""Unit and integration tests for the deterministic PR Secret and Credential Scanner (OP-197)."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

from agents.critic import SelfReflectionCritic
from agents.models import AgentResult, ReviewState
from github_.check_runs import build_security_quality_check_spec
from github_.diff import DiffLine, Hunk
from quality.models import ToolStatus
from security_engine import (
    ALL_SECRET_RULES,
    SecretScanConfig,
    SecretScanner,
    calculate_shannon_entropy,
    redact_secrets_in_text,
    run_secret_scan_gate,
    scan_pr_secrets,
    scan_text_secrets,
)


def _synthetic_github_pat() -> str:
    return "".join(["gh", "p_", "K9m2P7v4R8t1W6y3Z0x5C8n2J5q1L4h7B3d9"])


def _synthetic_fine_grained_pat() -> str:
    part_a = "A9b8C7d6E5f4G3h2J1k0Lm"
    part_b = "N9p8Q7r6S5t4U3v2W1x0Y9z8A7b6C5d4E3f2G1h0J9k8L7m6N5p4Q3r2S1t"
    return "_".join(["github", "pat", part_a, part_b])


def _synthetic_aws_access_key() -> str:
    return "".join(["AK", "IA", "Q9M4T7V2X8K3P6R5"])


def _synthetic_aws_secret_key() -> str:
    return "".join(["k9M4t7V2x8", "K3p6R5w1Z0", "q4N7j2H8b5", "L3d6F9g1Y+"])


def _synthetic_openai_key() -> str:
    return "".join(["sk", "-proj-", "Q9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F9g1Y4c2"])


def _synthetic_anthropic_key() -> str:
    return "".join(["sk", "-ant-api03-", "R8m3T6v9X2k5P7r1W4z8N3j6H9b2L5d8F1g4Y7c0"])


def _synthetic_google_key() -> str:
    return "".join(["AI", "za", "SyD9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F"])


def _synthetic_stripe_live_key() -> str:
    return "".join(["sk", "_live_", "51N9m4T7v2X8k3P6r5W1z0N7j2H8b5L3"])


def _synthetic_slack_token() -> str:
    return "".join(["xo", "xb-", "948271635492-738291645382-K9m4T7v2X8k3P6r5W1z0N7j2"])


def _synthetic_slack_webhook() -> str:
    return "/".join(
        [
            "https://hooks.slack.com/services",
            "T9K4M7V2X",
            "B8P3R6W1Z",
            "q4N7j2H8b5L3d6F9g1Y4c2M8",
        ]
    )


def _synthetic_hf_token() -> str:
    return "".join(["hf", "_", "K9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F9g1"])


def _synthetic_pem_header(kind: str = "RSA ") -> str:
    return "".join(["-----BEGIN ", kind, "PRIVATE KEY-----"])


def _synthetic_pem_footer(kind: str = "RSA ") -> str:
    return "".join(["-----END ", kind, "PRIVATE KEY-----"])


def _b64url_json(payload: dict[str, object]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def _synthetic_jwt(*, alg: str = "HS256", payload: dict[str, object] | None = None) -> str:
    header_b64 = _b64url_json({"alg": alg, "typ": "JWT"})
    body_b64 = _b64url_json(
        payload
        or {
            "sub": "svc-prod-billing-worker",
            "iss": "https://auth.internal.corp",
            "exp": 1999999999,
        }
    )
    sig = "K9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F9g1Y4c2M8p"
    return f"{header_b64}.{body_b64}.{sig}"


def _make_pr_file(
    path: str,
    added_lines: list[tuple[int, str]],
    *,
    is_binary: bool = False,
    status: str = "modified",
) -> SimpleNamespace:
    diff_lines = [DiffLine(kind="addition", text=text) for _, text in added_lines]
    start_line = added_lines[0][0] if added_lines else 1
    hunks = [
        Hunk(
            old_start=start_line,
            old_lines=0,
            new_start=start_line,
            new_lines=len(diff_lines),
            lines=diff_lines,
        )
    ]
    return SimpleNamespace(path=path, status=status, is_binary=is_binary, hunks=hunks)


def test_shannon_entropy_properties() -> None:
    assert calculate_shannon_entropy("") == 0.0
    assert calculate_shannon_entropy("a") == 0.0
    assert calculate_shannon_entropy("aaaaaaaaaaaa") == 0.0
    assert abs(calculate_shannon_entropy("01") - 1.0) < 1e-9
    assert calculate_shannon_entropy(_synthetic_github_pat()) > 4.2


def test_all_secret_rules_include_compliance_metadata() -> None:
    rule_ids = [rule.rule_id for rule in ALL_SECRET_RULES]
    assert len(rule_ids) == 13
    assert len(set(rule_ids)) == 13
    for rule in ALL_SECRET_RULES:
        assert "CWE-798" in rule.cwe_ids
        assert rule.owasp_categories
        assert "CC6.1" in rule.soc2_controls
        assert rule.remediation


def test_detects_structured_provider_tokens_and_never_stores_raw_secrets() -> None:
    gh_pat = _synthetic_github_pat()
    fg_pat = _synthetic_fine_grained_pat()
    aws_id = _synthetic_aws_access_key()
    aws_secret = _synthetic_aws_secret_key()
    openai_key = _synthetic_openai_key()
    anthropic_key = _synthetic_anthropic_key()
    google_key = _synthetic_google_key()
    stripe_key = _synthetic_stripe_live_key()
    slack_tok = _synthetic_slack_token()
    slack_hook = _synthetic_slack_webhook()
    hf_tok = _synthetic_hf_token()

    content = "\n".join(
        [
            f'GITHUB_TOKEN = "{gh_pat}"',
            f'GH_FINE_PAT = "{fg_pat}"',
            f'AWS_ACCESS_KEY_ID = "{aws_id}"',
            f'aws_secret_access_key = "{aws_secret}"',
            f'OPENAI_API_KEY = "{openai_key}"',
            f'ANTHROPIC_API_KEY = "{anthropic_key}"',
            f'GEMINI_API_KEY = "{google_key}"',
            f'STRIPE_SECRET = "{stripe_key}"',
            f'SLACK_BOT_TOKEN = "{slack_tok}"',
            f'SLACK_WEBHOOK = "{slack_hook}"',
            f'HF_TOKEN = "{hf_tok}"',
        ]
    )

    detections = scan_text_secrets("src/config/prod_secrets.py", content)
    detected_rules = [item.rule.rule_id for item in detections]

    assert detected_rules == [
        "SEC001",
        "SEC001",
        "SEC002",
        "SEC003",
        "SEC005",
        "SEC006",
        "SEC007",
        "SEC008",
        "SEC009",
        "SEC009",
        "SEC010",
    ]

    raw_secrets = (
        gh_pat,
        fg_pat,
        aws_id,
        aws_secret,
        openai_key,
        anthropic_key,
        google_key,
        stripe_key,
        slack_tok,
        slack_hook,
        hf_tok,
    )
    for detection in detections:
        finding = detection.to_finding()
        diagnostic = detection.to_tool_diagnostic()
        serialized = json.dumps(detection.as_dict())
        for secret in raw_secrets:
            assert secret not in detection.redacted_value
            assert secret not in serialized
            assert secret not in finding.title
            assert secret not in finding.reason
            assert secret not in finding.suggestion
            assert secret not in diagnostic.message


def test_multiline_pem_private_key_emits_single_finding_and_resets_after_end() -> None:
    generic_secret = "v9$Kx7!mQ2pR8zL4w6N1j5H3b0F2d8G4"
    content = "\n".join(
        [
            _synthetic_pem_header("RSA "),
            "Proc-Type: 4,ENCRYPTED",
            "DEK-Info: AES-256-CBC,0123456789ABCDEF0123456789ABCDEF",
            "",
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC9m4T7v2X8k3P6",
            "r5W1z0N7j2H8b5L3d6F9g1Y4c2M8pQ9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F9g",
            _synthetic_pem_footer("RSA "),
            f'WEBHOOK_SIGNING_SECRET = "{generic_secret}"',
        ]
    )

    detections = scan_text_secrets("src/auth/keys.py", content)

    assert [(d.rule.rule_id, d.line) for d in detections] == [
        ("SEC004", 1),
        ("SEC013", 8),
    ]
    assert detections[0].redacted_value == "-----BEGIN [REDACTED PRIVATE KEY]-----"
    assert generic_secret not in detections[1].redacted_value


def test_truncated_pem_hunk_resets_across_non_contiguous_diff_hunks() -> None:
    generic_secret = "v9$Kx7!mQ2pR8zL4w6N1j5H3b0F2d8G4"
    scanner = SecretScanner()
    lines = [
        (10, _synthetic_pem_header("OPENSSH ")),
        (11, "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"),
        # Second hunk starts at line 45 without an END PRIVATE KEY line in the diff
        (45, f'APP_SIGNING_SECRET = "{generic_secret}"'),
    ]

    detections = scanner.scan_lines("src/ssh_loader.py", lines)

    assert [(d.rule.rule_id, d.line) for d in detections] == [
        ("SEC004", 10),
        ("SEC013", 45),
    ]


def test_detects_connection_uri_passwords_and_redacts_only_password() -> None:
    prod_pass = "P9x!mK4vR8zQ2wL7"
    dsn = f"postgresql://billing_svc:{prod_pass}@prod-db.internal.corp:5432/ledger"
    detections = scan_text_secrets("src/db/settings.py", f'DATABASE_URL = "{dsn}"\n')

    assert len(detections) == 1
    assert detections[0].rule.rule_id == "SEC011"
    assert (
        detections[0].redacted_value
        == "postgresql://billing_svc:****@prod-db.internal.corp:5432/ledger"
    )
    assert prod_pass not in detections[0].to_finding().reason


def test_detects_signed_jwt_and_ignores_unsigned_or_jwt_io_example() -> None:
    real_jwt = _synthetic_jwt(alg="RS256")
    none_jwt = _synthetic_jwt(alg="none")
    jwt_io_sample = _synthetic_jwt(
        alg="HS256",
        payload={"sub": "1234567890", "name": "John Doe", "iat": 1516239022},
    )

    content = "\n".join(
        [
            f'PROD_BEARER = "{real_jwt}"',
            f'UNSIGNED_TOKEN = "{none_jwt}"',
            f'DOC_EXAMPLE = "{jwt_io_sample}"',
        ]
    )

    detections = scan_text_secrets("src/client/auth.py", content)

    assert len(detections) == 1
    assert detections[0].rule.rule_id == "SEC012"
    assert detections[0].line == 1


def test_rejects_common_false_positives_and_placeholders() -> None:
    aws_example_id = "".join(["AK", "IA", "IOSFODNN7EXAMPLE"])
    aws_example_secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    stripe_test_key = "".join(["sk", "_test_", "51N9m4T7v2X8k3P6r5W1z0N7j2H8b5L3"])
    stripe_pub_key = "".join(["pk", "_live_", "51N9m4T7v2X8k3P6r5W1z0N7j2H8b5L3"])
    allowed_pat = _synthetic_github_pat()

    content = "\n".join(
        [
            f'AWS_KEY = "{aws_example_id}"',
            f'aws_secret_access_key = "{aws_example_secret}"',
            f'STRIPE_TEST = "{stripe_test_key}"',
            f'STRIPE_PUB = "{stripe_pub_key}"',
            'API_KEY = "${PROD_API_KEY_SECRET}"',
            'WEBHOOK_SECRET = "{{ secrets.WEBHOOK_SECRET }}"',
            'CLIENT_SECRET = "<your-client-secret-here>"',
            'AUTH_TOKEN_UUID = "550e8400-e29b-41d4-a716-446655440000"',
            'secret_name = "prod/openrabbit/githubAppPrivateKey"',
            'secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:app-AbCdEf"',
            'password_hash_sha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"',
            'LOCAL_DB = "postgresql://postgres:postgres@localhost:5432/openrabbit"',
            'TEMPLATE_DB = "postgresql://app:${DB_PASSWORD}@db.prod.internal:5432/openrabbit"',
            f'FIXTURE_TOKEN = "{allowed_pat}"  # openrabbit: allowlist secret',
        ]
    )

    assert scan_text_secrets("src/settings.py", content) == []


def test_lockfiles_skip_generic_integrity_hashes_but_catch_structured_tokens() -> None:
    lock_content = "\n".join(
        [
            '"integrity": "sha512-K9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F9g1Y4c2M8pQ9m4T7v2X8k3P6r5=="',
            '"secret_token_pkg": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"',
        ]
    )
    assert scan_text_secrets("package-lock.json", lock_content) == []

    leaked_pat = _synthetic_github_pat()
    leaked_lock = f'"resolved": "https://{leaked_pat}@github.com/org/private-repo.git"\n'
    detections = scan_text_secrets("package-lock.json", leaked_lock)
    assert len(detections) == 1
    assert detections[0].rule.rule_id == "SEC001"


def test_multiple_secrets_on_same_and_adjacent_lines_survive_critic() -> None:
    pat = _synthetic_github_pat()
    aws_id = _synthetic_aws_access_key()
    stripe_key = _synthetic_stripe_live_key()
    pr = SimpleNamespace(
        files=[
            _make_pr_file(
                ".env.production",
                [
                    (1, f"GH_TOKEN={pat} AWS_ID={aws_id}"),
                    (2, f"STRIPE_SECRET_KEY={stripe_key}"),
                ],
            ),
            _make_pr_file(
                "assets/logo.png",
                [(1, f"GH_TOKEN={pat}")],
                is_binary=True,
            ),
            _make_pr_file(
                "old_secrets.env",
                [(1, f"GH_TOKEN={pat}")],
                status="removed",
            ),
        ]
    )

    detections = scan_pr_secrets(pr)
    assert [(d.rule.rule_id, d.line) for d in detections] == [
        ("SEC001", 1),
        ("SEC002", 1),
        ("SEC008", 2),
    ]

    findings = [d.to_finding() for d in detections]
    state: ReviewState = {
        "pr_payload": pr,
        "agent_results": [
            AgentResult(
                agent="security",
                findings=findings,
                confidence=0.98,
                execution_time=0.01,
            )
        ],
    }
    import asyncio

    report = asyncio.run(SelfReflectionCritic().verify(state))
    assert len(report.verified_findings) == 3


def test_run_secret_scan_gate_integrates_with_security_quality_check_run() -> None:
    pat = _synthetic_github_pat()
    pr = SimpleNamespace(files=[_make_pr_file("src/deploy.py", [(14, f'TOKEN = "{pat}"')])])

    gate_result = run_secret_scan_gate(pr)
    assert gate_result.tool == "secret_scanner"
    assert gate_result.status == ToolStatus.failed
    assert gate_result.exit_code == 1
    assert len(gate_result.diagnostics) == 1
    assert pat not in gate_result.diagnostics[0].message

    spec = build_security_quality_check_spec(
        findings=[],
        quality_results=[gate_result],
    )
    assert spec.conclusion == "failure"
    assert len(spec.annotations) == 1
    assert spec.annotations[0].path == "src/deploy.py"
    assert spec.annotations[0].start_line == 14
    assert pat not in spec.annotations[0].message

    clean_gate = run_secret_scan_gate(SimpleNamespace(files=[]))
    assert clean_gate.status == ToolStatus.passed
    assert clean_gate.exit_code == 0


def test_redact_secrets_in_text_scrubs_echoed_tokens() -> None:
    pat = _synthetic_github_pat()
    openai_key = _synthetic_openai_key()
    raw_msg = f"Found exposed token {pat} and key {openai_key} in config.py"
    scrubbed = redact_secrets_in_text(raw_msg)

    assert pat not in scrubbed
    assert openai_key not in scrubbed
    assert "ghp_********" in scrubbed
    assert "sk-proj-********" in scrubbed


def test_test_paths_can_opt_in_to_generic_entropy_scanning() -> None:
    generic_val = "v9$Kx7!mQ2pR8zL4w6N1j5H3b0F2d8G4"
    line = f'WEBHOOK_SECRET = "{generic_val}"\n'

    assert scan_text_secrets("tests/test_webhooks.py", line) == []

    strict_cfg = SecretScanConfig(scan_tests_generic_entropy=True)
    detections = scan_text_secrets("tests/test_webhooks.py", line, config=strict_cfg)
    assert len(detections) == 1
    assert detections[0].rule.rule_id == "SEC013"
