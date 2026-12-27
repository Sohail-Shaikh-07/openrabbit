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


def test_security_engine_imports_cleanly_in_fresh_process() -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import security_engine; assert callable(security_engine.scan_pr_secrets)",
        ],
        env={**os.environ, "PYTHONPATH": src_dir},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_detects_exact_secret_names_and_shared_secret_prefix() -> None:
    sec_a = "v9$Kx7!mQ2pR8zL4w6N1j5H3b0F2d8G4"
    sec_b = "m4$Rz9!pK2wQ7xL5n8J1h6B3f0D4g7C2"
    sec_c = "t8$Wp3!kM6zR1vQ9j4N7b2H5d0G8f3L1"
    sec_d = "q2$Ln7!rV5xK9mP4w1Z8j3H6b0F5d2G9"
    sec_e = "z6$Hp1!wN8mR3kV7q4X9j2B5f0L3d7G4"
    content = "\n".join(
        [
            f'password = "{sec_a}"',
            f'secret = "{sec_b}"',
            f"API_KEY={sec_c}",
            f"ACCESS_TOKEN={sec_d}",
            f'SHARED_SECRET = "{sec_e}"',
            f'SHARED_API_KEY = "{sec_a}"',
        ]
    )

    detections = scan_text_secrets("src/auth/config.py", content)

    assert [d.variable_name for d in detections] == [
        "password",
        "secret",
        "API_KEY",
        "ACCESS_TOKEN",
        "SHARED_SECRET",
        "SHARED_API_KEY",
    ]


def test_redact_secrets_in_text_scrubs_pem_blocks_jwt_aws_generic_and_bearer() -> None:
    aws_secret = _synthetic_aws_secret_key()
    jwt_tok = _synthetic_jwt(alg="HS256")
    generic_val = "v9$Kx7!mQ2pR8zL4w6N1j5H3b0F2d8G4"
    bearer_val = "m4$Rz9!pK2wQ7xL5n8J1h6B3f0D4g7C2"
    pem_body_chunk = "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC9m4T7v2X8k3P6"

    full_pem_msg = "\n".join(
        [
            "LLM saw full key:",
            _synthetic_pem_header("RSA "),
            pem_body_chunk,
            _synthetic_pem_footer("RSA "),
            "after key.",
        ]
    )
    scrubbed_full_pem = redact_secrets_in_text(full_pem_msg)
    assert pem_body_chunk not in scrubbed_full_pem
    assert "END RSA PRIVATE KEY" not in scrubbed_full_pem
    assert "-----BEGIN [REDACTED PRIVATE KEY]-----" in scrubbed_full_pem
    assert "after key." in scrubbed_full_pem

    truncated_pem_msg = "\n".join(
        [
            "Truncated snippet:",
            _synthetic_pem_header("OPENSSH "),
            pem_body_chunk,
            "r5W1z0N7j2H8b5L3...",
            "Next prose paragraph.",
        ]
    )
    scrubbed_trunc_pem = redact_secrets_in_text(truncated_pem_msg)
    assert pem_body_chunk not in scrubbed_trunc_pem
    assert "r5W1z0N7j2H8b5L3" not in scrubbed_trunc_pem
    assert "Next prose paragraph." in scrubbed_trunc_pem

    mixed_msg = "\n".join(
        [
            f'aws_secret_access_key = "{aws_secret}"',
            f"Token: {jwt_tok}",
            f'SHARED_SECRET = "{generic_val}"',
            f"Authorization: Bearer {bearer_val}",
        ]
    )
    scrubbed_mixed = redact_secrets_in_text(mixed_msg)
    assert aws_secret not in scrubbed_mixed
    assert jwt_tok not in scrubbed_mixed
    assert generic_val not in scrubbed_mixed
    assert bearer_val not in scrubbed_mixed
    assert "SHARED_SECRET =" in scrubbed_mixed
    assert "Authorization: Bearer " in scrubbed_mixed


def test_dotfile_paths_and_dot_globs_preserved() -> None:
    pat = _synthetic_github_pat()
    detections = scan_text_secrets("./.env.production", f"GH_TOKEN={pat}\n")
    assert len(detections) == 1
    assert detections[0].file == ".env.production"

    workflow_detections = scan_text_secrets(
        ".github/workflows/deploy.yml",
        f"GH_TOKEN: {pat}\n",
    )
    assert len(workflow_detections) == 1
    assert workflow_detections[0].file == ".github/workflows/deploy.yml"

    excluded_cfg = SecretScanConfig(excluded_globs=(".env.*",))
    assert scan_text_secrets(".env.production", f"GH_TOKEN={pat}\n", config=excluded_cfg) == []


def test_long_128_char_hex_api_key_detected_and_redacted() -> None:
    hex_128 = (
        "9f86d081884c7d659a2feaa0c55ad015"
        "a3bf4f1b2b0b822cd15d6c15b0f00a08"
        "4b227777d4dd1fc61c6f884f48641d02"
        "b4d121d3fd328cb08b5531fcacdabf8a"
    )
    assert len(hex_128) == 128

    detections = scan_text_secrets("src/client.py", f'API_KEY = "{hex_128}"\n')
    assert len(detections) == 1
    assert detections[0].rule.rule_id == "SEC013"

    scrubbed = redact_secrets_in_text(f'Leaked assignment API_KEY = "{hex_128}" in log')
    assert hex_128 not in scrubbed


def test_credential_after_pem_end_marker_on_same_line_is_detected() -> None:
    pat = _synthetic_github_pat()
    content = "\n".join(
        [
            _synthetic_pem_header("EC "),
            "MHcCAQEEIK9m4T7v2X8k3P6r5W1z0N7j2H8b5L3d6F9g1Y4c2M8poAoGCCqGSM49",
            f'{_synthetic_pem_footer("EC ")}; FALLBACK_TOKEN = "{pat}"',
        ]
    )

    detections = scan_text_secrets("src/crypto.py", content)
    assert [(d.rule.rule_id, d.line) for d in detections] == [
        ("SEC004", 1),
        ("SEC001", 3),
    ]


def test_production_db_hosts_starting_with_db_or_postgres_in_markdown_are_detected() -> None:
    prod_pass = "P9x!mK4vR8zQ2wL7"
    md_content = "\n".join(
        [
            f"Prod DSN: postgresql://app:{prod_pass}@postgres-prod.rds.amazonaws.com:5432/main",
            f"Replica: postgresql://app:{prod_pass}@db.prod.internal:5432/main",
            f"Compose local: postgresql://app:{prod_pass}@postgres:5432/dev",
        ]
    )

    detections = scan_text_secrets("docs/runbook.md", md_content)
    assert [(d.rule.rule_id, d.line) for d in detections] == [
        ("SEC011", 1),
        ("SEC011", 2),
    ]
