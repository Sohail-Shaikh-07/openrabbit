"""Deterministic PR Secret and Credential Scanner (OP-197).

Combines high-precision provider/protocol credential patterns with base-2
Shannon entropy scoring, PEM armor block tracking, JWT header verification,
and context-aware false-positive filters (inline allowlists, template
interpolations, UUIDs, lockfile integrity digests, documentation example keys,
and non-secret config pointer names).

Security invariants:
* Raw secret values are NEVER stored in :class:`SecretDetection`,
  :class:`~agents.models.Finding`, :class:`~quality.models.ToolDiagnostic`,
  or log messages.
* Bounded per-line evaluation prevents catastrophic regex backtracking on
  minified single-line bundles.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from agents.models import Severity
from quality.models import ToolRunResult, ToolStatus
from security_engine.diff_utils import iter_pr_added_files
from security_engine.models import SecretDetection, SecurityRuleMetadata

_MAX_STRUCTURED_LINE_CHARS = 16_384
_MAX_GENERIC_LINE_CHARS = 4_096

LOCKFILE_NAMES: frozenset[str] = frozenset(
    {
        "poetry.lock",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "cargo.lock",
        "go.sum",
        "composer.lock",
        "pipfile.lock",
        "gemfile.lock",
        "bun.lock",
        "bun.lockb",
    }
)

_INLINE_ALLOWLIST_MARKERS: tuple[str, ...] = (
    "openrabbit: allowlist secret",
    "openrabbit: ignore-secret",
    "pragma: allowlist secret",
    "gitleaks:allow",
    "noqa: secret",
    "nosecret",
)

_TEST_OR_EXAMPLE_SEGMENTS: frozenset[str] = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "__mocks__",
        "fixture",
        "fixtures",
        "mock",
        "mocks",
        "testdata",
        "examples",
    }
)

_EXAMPLE_FILE_SUFFIXES: tuple[str, ...] = (
    ".example",
    ".sample",
    ".template",
    ".dist",
    ".md",
    ".rst",
    ".txt",
)

# Standard compliance mappings aligned with SonarQube SecurityStandards
_CWE_HARDCODED_CREDENTIALS: tuple[str, ...] = ("CWE-798",)
_CWE_CLEARTEXT_CREDENTIALS: tuple[str, ...] = ("CWE-798", "CWE-522")
_CWE_CRYPTO_KEY: tuple[str, ...] = ("CWE-798", "CWE-321")
_OWASP_AUTH_FAILURES: tuple[str, ...] = ("A07:2021-Identification and Authentication Failures",)
_OWASP_CRYPTO_FAILURES: tuple[str, ...] = ("A02:2021-Cryptographic Failures",)
_SOC2_ACCESS_CONTROLS: tuple[str, ...] = ("CC6.1", "CC6.7")

RULE_GITHUB_TOKEN = SecurityRuleMetadata(
    rule_id="SEC001",
    slug="github-token",
    title="Hardcoded GitHub Access Token",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Revoke the leaked GitHub token immediately in GitHub Settings and load "
        "credentials from environment variables or short-lived GitHub App installation tokens."
    ),
)

RULE_AWS_ACCESS_KEY = SecurityRuleMetadata(
    rule_id="SEC002",
    slug="aws-access-key-id",
    title="Hardcoded AWS Access Key ID",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Deactivate and rotate the AWS IAM access key immediately, and migrate to "
        "IAM roles, OIDC workload federation, or AWS Secrets Manager."
    ),
)

RULE_AWS_SECRET_KEY = SecurityRuleMetadata(
    rule_id="SEC003",
    slug="aws-secret-access-key",
    title="Hardcoded AWS Secret Access Key",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Rotate the exposed AWS secret access key immediately and inject credentials "
        "via IAM roles, OIDC federation, or a secret store."
    ),
)

RULE_PRIVATE_KEY = SecurityRuleMetadata(
    rule_id="SEC004",
    slug="private-key-block",
    title="Committed Private Cryptographic Key",
    severity=Severity.critical,
    cwe_ids=_CWE_CRYPTO_KEY,
    owasp_categories=_OWASP_CRYPTO_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Revoke and regenerate the compromised key pair immediately, purge it from git "
        "history if pushed, and load private keys from an encrypted KMS or secret volume."
    ),
)

RULE_OPENAI_KEY = SecurityRuleMetadata(
    rule_id="SEC005",
    slug="openai-api-key",
    title="Hardcoded OpenAI API Key",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Revoke the OpenAI API key in the OpenAI dashboard and read `OPENAI_API_KEY` "
        "from runtime environment variables or a secret manager."
    ),
)

RULE_ANTHROPIC_KEY = SecurityRuleMetadata(
    rule_id="SEC006",
    slug="anthropic-api-key",
    title="Hardcoded Anthropic API Key",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Revoke the Anthropic API key in the Anthropic Console and read `ANTHROPIC_API_KEY` "
        "from environment configuration."
    ),
)

RULE_GOOGLE_API_KEY = SecurityRuleMetadata(
    rule_id="SEC007",
    slug="google-api-key",
    title="Hardcoded Google Cloud / Gemini API Key",
    severity=Severity.high,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Rotate or restrict the Google API key in Google Cloud Console and inject it "
        "through environment variables or Secret Manager."
    ),
)

RULE_STRIPE_SECRET_KEY = SecurityRuleMetadata(
    rule_id="SEC008",
    slug="stripe-live-secret-key",
    title="Hardcoded Stripe Live Secret Key",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Roll the live Stripe secret or restricted key immediately in the Stripe Dashboard "
        "and load `STRIPE_SECRET_KEY` from secure runtime secrets."
    ),
)

RULE_SLACK_CREDENTIAL = SecurityRuleMetadata(
    rule_id="SEC009",
    slug="slack-credential",
    title="Hardcoded Slack Token or Incoming Webhook",
    severity=Severity.high,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Revoke or regenerate the Slack token or Incoming Webhook URL in Slack App "
        "settings and supply it via environment secrets."
    ),
)

RULE_PLATFORM_TOKEN = SecurityRuleMetadata(
    rule_id="SEC010",
    slug="platform-api-token",
    title="Hardcoded Package Registry or Platform API Token",
    severity=Severity.critical,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Revoke the exposed platform/registry API token immediately and switch to "
        "trusted OIDC publishing or secret-backed CI environment variables."
    ),
)

RULE_CONNECTION_URI = SecurityRuleMetadata(
    rule_id="SEC011",
    slug="connection-string-password",
    title="Hardcoded Credential in Connection URI",
    severity=Severity.high,
    cwe_ids=_CWE_CLEARTEXT_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Remove the embedded password from the connection URI, rotate the database or "
        "broker credential, and assemble the DSN from runtime secret variables."
    ),
)

RULE_HARDCODED_JWT = SecurityRuleMetadata(
    rule_id="SEC012",
    slug="hardcoded-jwt",
    title="Hardcoded Signed JWT Bearer Token",
    severity=Severity.high,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Invalidate or rotate the signing key / session if this JWT is active, and mint "
        "ephemeral tokens dynamically at runtime rather than committing static tokens."
    ),
)

RULE_GENERIC_HIGH_ENTROPY = SecurityRuleMetadata(
    rule_id="SEC013",
    slug="high-entropy-secret",
    title="Hardcoded High-Entropy Secret Assignment",
    severity=Severity.high,
    cwe_ids=_CWE_HARDCODED_CREDENTIALS,
    owasp_categories=_OWASP_AUTH_FAILURES,
    soc2_controls=_SOC2_ACCESS_CONTROLS,
    remediation=(
        "Move this secret out of source control into environment variables or a secret "
        "manager, and rotate the credential if it was exposed."
    ),
)

ALL_SECRET_RULES: tuple[SecurityRuleMetadata, ...] = (
    RULE_GITHUB_TOKEN,
    RULE_AWS_ACCESS_KEY,
    RULE_AWS_SECRET_KEY,
    RULE_PRIVATE_KEY,
    RULE_OPENAI_KEY,
    RULE_ANTHROPIC_KEY,
    RULE_GOOGLE_API_KEY,
    RULE_STRIPE_SECRET_KEY,
    RULE_SLACK_CREDENTIAL,
    RULE_PLATFORM_TOKEN,
    RULE_CONNECTION_URI,
    RULE_HARDCODED_JWT,
    RULE_GENERIC_HIGH_ENTROPY,
)

# ---------------------------------------------------------------------------
# Compiled structured credential patterns
# ---------------------------------------------------------------------------

_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{50,255})\b"
)
_AWS_ACCESS_KEY_RE = re.compile(
    r"\b(?:A3T[A-Z0-9]|AKIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ASIA)[A-Z0-9]{16}\b"
)
_AWS_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\b(?P<key>aws[_-]?secret[_-]?(?:access[_-]?)?key)\b\s*["']?\s*(?::=|[:=])\s*["']?(?P<val>[A-Za-z0-9/+=]{40})(?:["'\s,;]|$)"""
)
_PEM_BEGIN_RE = re.compile(
    r"-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
)
_PEM_END_RE = re.compile(r"-----END (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----")
_PEM_FULL_BLOCK_RE = re.compile(
    r"-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
    r"[\s\S]*?"
    r"-----END (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
)
_PEM_ESCAPED_BLOCK_RE = re.compile(
    r"-----BEGIN (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
    r"(?:\\[rn]\s*(?:Proc-Type:[^\\\"'`\r\n]*|DEK-Info:[^\\\"'`\r\n]*|Version:[^\\\"'`\r\n]*"
    r"|Comment:[^\\\"'`\r\n]*|[A-Za-z0-9+/=]{1,128}(?:\.{3})?)?)+"
    r"(?:\\[rn]\s*-----END (?:RSA |DSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----)?"
)
_PEM_TRUNCATED_ARMOR_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]{4,128}(?:\.{3})?$")
_PEM_BODY_LINE_RE = re.compile(
    r"^(?:[A-Za-z0-9+/=]{16,128}|Proc-Type:\s*\S.*|DEK-Info:\s*\S.*|Version:\s*\S.*|Comment:\s*\S.*)$"
)
_ANTHROPIC_KEY_RE = re.compile(r"\bsk-ant-(?:api\d{2}-)?[A-Za-z0-9_-]{32,255}\b")
_OPENAI_KEY_RE = re.compile(
    r"\bsk-(?!ant-)(?:(?:proj|svcacct)-[A-Za-z0-9_-]{32,255}|[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20})\b"
)
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")
_STRIPE_LIVE_KEY_RE = re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{24,255}\b")
_SLACK_TOKEN_RE = re.compile(
    r"(?:\bxox(?:b|p|a|r|s|e\.xox[bp])-[0-9A-Za-z-]{24,255}\b"
    r"|https://hooks\.slack\.com/services/T[A-Z0-9]{8,16}/B[A-Z0-9]{8,16}/[A-Za-z0-9]{20,64})"
)
_PLATFORM_TOKEN_RE = re.compile(
    r"(?:\bhf_[A-Za-z0-9]{34,128}\b"
    r"|\bglpat-[A-Za-z0-9_-]{20,128}\b"
    r"|\bnpm_[A-Za-z0-9]{36}\b"
    r"|\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,255}\b"
    r"|\bSG\.[A-Za-z0-9_-]{20,64}\.[A-Za-z0-9_-]{30,128}\b)"
)
_CONNECTION_URI_RE = re.compile(
    r"""\b(?P<scheme>postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps)://(?P<user>[^:\s/'"`@]+):(?P<password>[^@\s/'"`]{6,256})@(?P<host>[^/\s'"`@?]+)(?P<path>/[^\s'"`?#]*)?"""
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{10,512}\.eyJ[A-Za-z0-9_-]{10,2048}\.[A-Za-z0-9_-]{16,1024}\b"
)

# Quoted and unquoted (.env / YAML) secret variable assignments
_QUOTED_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)(?:^|[\s,{(\["'`])(?P<key>(?:[A-Za-z_][A-Za-z0-9_.-]{0,63}?)?(?:secret|password|passwd|pwd|api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|client[_-]?secret|webhook[_-]?secret|signing[_-]?key|encryption[_-]?key|private[_-]?key|bearer[_-]?token)[A-Za-z0-9_.-]{0,32})["'`]?\s*(?::=|[:=])\s*(?P<quote>["'`])(?P<val>[^"'`\r\n]{16,256})(?P=quote)"""
)
_UNQUOTED_ENV_SECRET_PATTERN = r"""(?i)^\s*(?:export\s+)?(?P<key>(?:[A-Za-z_][A-Za-z0-9_]{0,63}?)?(?:SECRET|PASSWORD|PASSWD|PWD|API_KEY|APIKEY|ACCESS_TOKEN|AUTH_TOKEN|REFRESH_TOKEN|CLIENT_SECRET|WEBHOOK_SECRET|SIGNING_KEY|ENCRYPTION_KEY|PRIVATE_KEY|BEARER_TOKEN)[A-Za-z0-9_]{0,32})\s*[:=]\s*(?P<val>[^\s#"';`]{16,256})(?:\s*(?:#.*))?$"""
_UNQUOTED_ENV_SECRET_RE = re.compile(_UNQUOTED_ENV_SECRET_PATTERN)
_UNQUOTED_ENV_SECRET_MULTILINE_RE = re.compile(_UNQUOTED_ENV_SECRET_PATTERN, re.MULTILINE)
_BEARER_HEADER_RE = re.compile(
    r"""(?i)\bAuthorization["']?\s*[:=]\s*["']?Bearer\s+(?P<val>[^\s"'`,;)}\]]{16,512})"""
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]+$")

_AWS_DOC_EXAMPLE_KEYS: frozenset[str] = frozenset(
    {
        "AKIAIOSFODNN7EXAMPLE",
        "AKIAI44QH8DHBEXAMPLE",
        "AKIA1111111111111111",
        "ASIAIOSFODNN7EXAMPLE",
    }
)
_AWS_DOC_EXAMPLE_SECRETS: frozenset[str] = frozenset(
    {
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    }
)

_NON_SECRET_KEY_SUFFIXES: tuple[str, ...] = (
    "_path",
    "-path",
    ".path",
    "_file",
    "-file",
    ".file",
    "_dir",
    "-dir",
    "_url",
    "-url",
    ".url",
    "_uri",
    "-uri",
    "_endpoint",
    "-endpoint",
    "_host",
    "_name",
    "-name",
    ".name",
    "_arn",
    "-arn",
    "_env",
    "-env",
    "_var",
    "-var",
    "_header",
    "-header",
    "_field",
    "_column",
    "_table",
    "_label",
    "_title",
    "_message",
    "_error",
    "_regex",
    "_pattern",
    "_prompt",
    "_template",
    "_type",
    "_mode",
    "_algorithm",
    "_alg",
    "_Ref",
    "_ref",
    "_key_id",
    "_id",
)

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_HASH_OR_DIGEST_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:sha(?:1|224|256|384|512)?|md5|hash|digest|checksum|commit|etag|integrity|fingerprint|signature_alg)(?![a-z0-9])"
)

_PLACEHOLDER_SUBSTRINGS: tuple[str, ...] = (
    "example",
    "placeholder",
    "changeme",
    "replace_me",
    "replaceme",
    "your_",
    "your-",
    "<your",
    "insert_",
    "insert-",
    "dummy",
    "sample",
    "fake_",
    "fake-",
    "mock_",
    "mock-",
    "test_secret",
    "test-secret",
    "test_token",
    "test-token",
    "test_api_key",
    "test-api-key",
    "test_password",
    "test-password",
    "redact",
    "00000000",
    "11111111",
    "12345678",
    "abcdefgh",
    "xxxxxxxx",
    "********",
)

_COMMON_DEV_URI_PASSWORDS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "mongo",
        "mongodb",
        "redis",
        "rabbit",
        "rabbitmq",
        "guest",
        "admin",
        "root",
        "secret",
        "changeme",
        "example",
        "test",
        "testing",
        "local",
        "localhost",
        "dev",
        "development",
        "docker",
        "pass",
        "123456",
        "12345678",
    }
)

_KNOWN_TOKEN_PREFIXES: tuple[str, ...] = (
    "github_pat_",
    "sk-svcacct-",
    "sk-proj-",
    "sk-ant-",
    "sk_live_",
    "rk_live_",
    "glpat-",
    "pypi-",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "xoxr-",
    "xoxs-",
    "xoxe.",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "npm_",
    "AIza",
    "AKIA",
    "ASIA",
    "AGPA",
    "AIDA",
    "AROA",
    "AIPA",
    "ANPA",
    "ANVA",
    "hf_",
    "SG.",
    "eyJ",
    "sk-",
)


@dataclass(frozen=True)
class SecretScanConfig:
    """Configuration options for :class:`SecretScanner`."""

    scan_tests_generic_entropy: bool = False
    respect_inline_allowlist: bool = True
    min_generic_length: int = 16
    min_hex_entropy: float = 3.70
    min_mixed_entropy: float = 3.85
    min_general_entropy: float = 4.15
    excluded_globs: tuple[str, ...] = ()


def calculate_shannon_entropy(value: str) -> float:
    """Compute base-2 Shannon entropy (bits per character) for ``value``."""
    length = len(value)
    if length <= 1:
        return 0.0
    counts = Counter(value)
    if len(counts) <= 1:
        return 0.0
    entropy = 0.0
    for count in counts.values():
        probability = count / length
        entropy -= probability * math.log2(probability)
    return entropy


def redact_secret(raw_value: str, *, rule_id: str = "") -> str:
    """Return a deterministic masked representation that never exposes secret material."""
    stripped = raw_value.strip()
    if not stripped:
        return "********"

    if rule_id == RULE_PRIVATE_KEY.rule_id or _PEM_BEGIN_RE.search(stripped):
        return "-----BEGIN [REDACTED PRIVATE KEY]-----"

    uri_match = _CONNECTION_URI_RE.search(stripped)
    if rule_id == RULE_CONNECTION_URI.rule_id or uri_match is not None:
        if uri_match is not None:
            scheme = uri_match.group("scheme")
            user = uri_match.group("user")
            host = uri_match.group("host")
            uri_path = uri_match.group("path") or ""
            return f"{scheme}://{user}:****@{host}{uri_path}"
        return "********"

    if stripped.startswith("https://hooks.slack.com/services/"):
        return "https://hooks.slack.com/services/T****/B****/********"

    for prefix in _KNOWN_TOKEN_PREFIXES:
        if stripped.startswith(prefix):
            if len(stripped) >= max(20, len(prefix) + 12):
                return f"{prefix}********{stripped[-2:]}"
            return f"{prefix}********"

    if len(stripped) < 16:
        return "********"
    return f"{stripped[:3]}********{stripped[-2:]}"


_REDACTED_PEM_PLACEHOLDER = "-----BEGIN [REDACTED PRIVATE KEY]-----"
_DEFAULT_SCAN_CONFIG = SecretScanConfig()


def _replace_match_group(match: re.Match[str], group_name: str, replacement: str) -> str:
    full = match.group(0)
    rel_start = match.start(group_name) - match.start(0)
    rel_end = match.end(group_name) - match.start(0)
    return f"{full[:rel_start]}{replacement}{full[rel_end:]}"


def _is_truncated_pem_armor_line(line: str) -> bool:
    candidate = line.strip().strip("\"'`>")
    if not candidate:
        return True
    if _PEM_END_RE.search(candidate) is not None:
        return True
    if _PEM_BODY_LINE_RE.match(candidate) is not None:
        return True
    return _PEM_TRUNCATED_ARMOR_LINE_RE.match(candidate) is not None


def _redact_pem_blocks_in_text(text: str) -> str:
    if "PRIVATE KEY-----" not in text:
        return text

    scrubbed = _PEM_FULL_BLOCK_RE.sub(_REDACTED_PEM_PLACEHOLDER, text)
    scrubbed = _PEM_ESCAPED_BLOCK_RE.sub(_REDACTED_PEM_PLACEHOLDER, scrubbed)

    if _PEM_BEGIN_RE.search(scrubbed) is None:
        return scrubbed

    output_lines: list[str] = []
    skipping_pem_body = False
    for line in scrubbed.splitlines(keepends=True):
        line_ending = ""
        if line.endswith("\r\n"):
            body, line_ending = line[:-2], "\r\n"
        elif line.endswith(("\n", "\r")):
            body, line_ending = line[:-1], line[-1]
        else:
            body = line

        if skipping_pem_body:
            if _PEM_END_RE.search(body) is not None:
                skipping_pem_body = False
                continue
            if _is_truncated_pem_armor_line(body):
                continue
            skipping_pem_body = False

        pem_match = _PEM_BEGIN_RE.search(body)
        if pem_match is not None:
            prefix = body[: pem_match.start()]
            trailing = body[pem_match.end() :]
            closing_suffix = ""
            for quote_char in ('"', "'", "`"):
                if prefix.count(quote_char) % 2 == 1 and trailing.endswith(quote_char):
                    closing_suffix = quote_char
                    break
            output_lines.append(f"{prefix}{_REDACTED_PEM_PLACEHOLDER}{closing_suffix}{line_ending}")
            skipping_pem_body = True
            continue

        output_lines.append(line)

    return "".join(output_lines)


def _passes_entropy_threshold(
    value: str,
    entropy: float,
    config: SecretScanConfig = _DEFAULT_SCAN_CONFIG,
) -> bool:
    if _HEX_ONLY_RE.match(value):
        return len(value) >= 32 and entropy >= config.min_hex_entropy
    classes = _char_class_count(value)
    if classes >= 3 and len(value) >= 20:
        return entropy >= config.min_mixed_entropy
    if classes >= 2 and len(value) >= config.min_generic_length:
        return entropy >= config.min_general_entropy
    return False


def _make_match_redactor(
    rule_id: str,
    *,
    predicate: Callable[[str], bool] | None = None,
) -> Callable[[re.Match[str]], str]:
    def _redactor(match: re.Match[str]) -> str:
        raw = match.group(0)
        if predicate is not None and not predicate(raw):
            return raw
        return redact_secret(raw, rule_id=rule_id)

    return _redactor


def _redact_aws_secret_match(match: re.Match[str]) -> str:
    secret_val = match.group("val")
    if (
        "****" in secret_val
        or secret_val in _AWS_DOC_EXAMPLE_SECRETS
        or "EXAMPLE" in secret_val.upper()
        or _has_placeholder_marker(secret_val)
        or calculate_shannon_entropy(secret_val) < 3.80
    ):
        return match.group(0)
    masked = redact_secret(secret_val, rule_id=RULE_AWS_SECRET_KEY.rule_id)
    return _replace_match_group(match, "val", masked)


def _redact_bearer_match(match: re.Match[str]) -> str:
    secret_val = match.group("val")
    if (
        "****" in secret_val
        or "[REDACTED" in secret_val
        or len(secret_val) < _DEFAULT_SCAN_CONFIG.min_generic_length
        or _is_likely_generic_false_positive(secret_val, key_name="Authorization")
    ):
        return match.group(0)
    entropy = calculate_shannon_entropy(secret_val)
    if not _passes_entropy_threshold(secret_val, entropy):
        return match.group(0)
    masked = redact_secret(secret_val, rule_id=RULE_GENERIC_HIGH_ENTROPY.rule_id)
    return _replace_match_group(match, "val", masked)


def _redact_generic_assign_match(match: re.Match[str]) -> str:
    key_name = match.group("key")
    secret_val = match.group("val")
    if (
        "****" in secret_val
        or "[REDACTED" in secret_val
        or len(secret_val) < _DEFAULT_SCAN_CONFIG.min_generic_length
        or _is_likely_generic_false_positive(secret_val, key_name=key_name)
    ):
        return match.group(0)
    entropy = calculate_shannon_entropy(secret_val)
    if not _passes_entropy_threshold(secret_val, entropy):
        return match.group(0)
    masked = redact_secret(secret_val, rule_id=RULE_GENERIC_HIGH_ENTROPY.rule_id)
    return _replace_match_group(match, "val", masked)


def redact_secrets_in_text(text: str) -> str:
    """Scrub structured and high-entropy secrets from free-form text (such as LLM outputs or logs)."""
    if not text:
        return text

    scrubbed = _redact_pem_blocks_in_text(text)
    for rule, pattern, predicate in (
        (RULE_GITHUB_TOKEN, _GITHUB_TOKEN_RE, None),
        (RULE_AWS_ACCESS_KEY, _AWS_ACCESS_KEY_RE, _is_valid_aws_access_key),
        (RULE_ANTHROPIC_KEY, _ANTHROPIC_KEY_RE, None),
        (RULE_OPENAI_KEY, _OPENAI_KEY_RE, None),
        (RULE_GOOGLE_API_KEY, _GOOGLE_API_KEY_RE, None),
        (RULE_STRIPE_SECRET_KEY, _STRIPE_LIVE_KEY_RE, None),
        (RULE_SLACK_CREDENTIAL, _SLACK_TOKEN_RE, None),
        (RULE_PLATFORM_TOKEN, _PLATFORM_TOKEN_RE, None),
        (
            RULE_CONNECTION_URI,
            _CONNECTION_URI_RE,
            lambda raw: (
                (m := _CONNECTION_URI_RE.search(raw)) is not None
                and _is_actionable_uri_password(m.group("password"))
            ),
        ),
        (RULE_HARDCODED_JWT, _JWT_RE, _is_actionable_jwt),
    ):
        scrubbed = pattern.sub(_make_match_redactor(rule.rule_id, predicate=predicate), scrubbed)

    scrubbed = _AWS_SECRET_ASSIGN_RE.sub(_redact_aws_secret_match, scrubbed)
    scrubbed = _BEARER_HEADER_RE.sub(_redact_bearer_match, scrubbed)
    scrubbed = _QUOTED_SECRET_ASSIGN_RE.sub(_redact_generic_assign_match, scrubbed)
    scrubbed = _UNQUOTED_ENV_SECRET_MULTILINE_RE.sub(_redact_generic_assign_match, scrubbed)
    return scrubbed


def _secret_fingerprint(rule_id: str, file_path: str, raw_secret: str) -> str:
    digest = hashlib.sha256(f"{rule_id}:{file_path}:{raw_secret}".encode()).hexdigest()
    return digest[:16]


_LOCAL_CONTAINER_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "postgres",
        "redis",
        "mysql",
        "mariadb",
        "mongodb",
        "mongo",
        "rabbitmq",
        "db",
    }
)


def _extract_uri_hostname(host_port: str) -> str:
    cleaned = host_port.strip().lower()
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket != -1:
            return cleaned[1:end_bracket]
    return cleaned.split(":", 1)[0]


def _normalize_repo_path(file_path: str) -> str:
    normalized = file_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    return "" if normalized == "." else normalized


def _is_lockfile_path(file_path: str) -> bool:
    basename = PurePosixPath(_normalize_repo_path(file_path)).name.lower()
    return basename in LOCKFILE_NAMES


def _is_test_or_example_path(file_path: str) -> bool:
    normalized = _normalize_repo_path(file_path).lower()
    posix = PurePosixPath(normalized)
    if any(part in _TEST_OR_EXAMPLE_SEGMENTS for part in posix.parts):
        return True
    name = posix.name
    if name.startswith("test_") or "_test." in name or ".test." in name or ".spec." in name:
        return True
    if name in {"conftest.py"}:
        return True
    return any(name.endswith(suffix) for suffix in _EXAMPLE_FILE_SUFFIXES)


def _has_inline_allowlist(line_text: str) -> bool:
    lowered = line_text.lower()
    return any(marker in lowered for marker in _INLINE_ALLOWLIST_MARKERS)


def _char_class_count(value: str) -> int:
    has_lower = any("a" <= ch <= "z" for ch in value)
    has_upper = any("A" <= ch <= "Z" for ch in value)
    has_digit = any("0" <= ch <= "9" for ch in value)
    has_symbol = any(not ch.isalnum() for ch in value)
    return int(has_lower) + int(has_upper) + int(has_digit) + int(has_symbol)


def _has_template_interpolation(value: str) -> bool:
    if "${" in value or "{{" in value or "}}" in value or "<%" in value:
        return True
    if value.startswith("$") and len(value) > 1 and (value[1].isalpha() or value[1] in "{("):
        return True
    if value.startswith("<") and value.endswith(">"):
        return True
    if value.startswith("%") and value.endswith("%") and len(value) > 2:
        return True
    return bool("%(" in value and ")s" in value)


def _has_placeholder_marker(value: str) -> bool:
    lowered = value.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_SUBSTRINGS):
        return True
    return len(value) >= 16 and (
        max(Counter(value).values()) / len(value) > 0.5 or len(set(value)) <= 4
    )


def _is_valid_aws_access_key(token: str) -> bool:
    if token in _AWS_DOC_EXAMPLE_KEYS or token.endswith("EXAMPLE"):
        return False
    if "00000000" in token or "XXXXXXXX" in token:
        return False
    return len(set(token[4:])) > 3


def _decode_jwt_part(segment: str) -> dict[str, object] | None:
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode((segment + padding).encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_actionable_jwt(token: str) -> bool:
    parts = token.split(".")
    if len(parts) != 3:
        return False
    header = _decode_jwt_part(parts[0])
    if header is None:
        return False
    alg = header.get("alg")
    if not isinstance(alg, str) or not alg.strip() or alg.strip().lower() == "none":
        return False
    payload = _decode_jwt_part(parts[1])
    if payload is not None:
        # Exclude the canonical RFC / jwt.io "John Doe" documentation sample token
        if (
            payload.get("sub") == "1234567890"
            and str(payload.get("name", "")).lower() == "john doe"
        ):
            return False
        iss = str(payload.get("iss", "")).lower()
        sub = str(payload.get("sub", "")).lower()
        if any(
            marker in iss or marker in sub
            for marker in ("example", "dummy", "mock", "test-fixture")
        ):
            return False
    return calculate_shannon_entropy(parts[2]) >= 3.3


def _is_actionable_uri_password(password: str) -> bool:
    cleaned = password.strip()
    if len(cleaned) < 6:
        return False
    if _has_template_interpolation(cleaned):
        return False
    if cleaned.startswith("{") and cleaned.endswith("}"):
        return False
    lowered = cleaned.lower()
    if lowered in _COMMON_DEV_URI_PASSWORDS:
        return False
    if _has_placeholder_marker(cleaned):
        return False
    return not (set(cleaned) <= {"*"})


def _is_non_secret_variable_name(key_name: str) -> bool:
    normalized = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", key_name.strip()).lower()
    if any(normalized.endswith(suffix.lower()) for suffix in _NON_SECRET_KEY_SUFFIXES):
        return True
    return _HASH_OR_DIGEST_TOKEN_RE.search(normalized) is not None


def _is_likely_generic_false_positive(value: str, *, key_name: str = "") -> bool:
    if _has_template_interpolation(value):
        return True
    if _has_placeholder_marker(value):
        return True
    if _UUID_RE.match(value):
        return True
    lowered = value.lower()
    if lowered.startswith(
        ("sha256-", "sha384-", "sha512-", "sha1-", "md5-", "http://", "https://")
    ):
        return True
    if value.startswith(("/", "./", "../", "~/", "arn:aws:", "projects/", "secrets/")):
        return True
    # File or module path lookalikes (e.g. a/b/c.json or pkg.module.ClassName)
    stripped_path_chars = value.replace("/", "").replace(".", "").replace("_", "").replace("-", "")
    if (
        "/" in value
        and ("." in value.rsplit("/", 1)[-1] or value.count("/") >= 2)
        and _char_class_count(stripped_path_chars) <= 2
    ):
        return True
    if " " in value or "\t" in value:
        return True
    if any(
        token in value
        for token in ("os.environ", "os.getenv", "process.env", "settings.", "config.")
    ):
        return True
    return bool(key_name and _is_non_secret_variable_name(key_name))


def _spans_overlap(span: tuple[int, int], occupied: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(not (end <= occ_start or start >= occ_end) for occ_start, occ_end in occupied)


class SecretScanner:
    """Deterministic scanner for hardcoded secrets and high-entropy credentials."""

    def __init__(self, config: SecretScanConfig | None = None) -> None:
        self._config = config or SecretScanConfig()

    @property
    def config(self) -> SecretScanConfig:
        return self._config

    def _is_excluded_path(self, file_path: str) -> bool:
        if not self._config.excluded_globs:
            return False
        normalized = _normalize_repo_path(file_path)
        return any(fnmatch.fnmatch(normalized, pattern) for pattern in self._config.excluded_globs)

    def scan_pr(self, pr_payload: object) -> list[SecretDetection]:
        """Scan all added diff lines across non-binary files in ``pr_payload``."""
        detections: list[SecretDetection] = []
        for file_path, added_lines in iter_pr_added_files(pr_payload):
            detections.extend(self.scan_lines(file_path, added_lines))
        return detections

    def scan_text(self, file_path: str, content: str) -> list[SecretDetection]:
        """Scan all lines of raw file ``content``."""
        numbered_lines = list(enumerate(content.splitlines(), start=1))
        return self.scan_lines(file_path, numbered_lines)

    def scan_lines(
        self,
        file_path: str,
        lines: Sequence[tuple[int, str]],
    ) -> list[SecretDetection]:
        """Scan ``(1-based line_number, line_text)`` pairs for a single file."""
        normalized_path = _normalize_repo_path(file_path)
        if not normalized_path or self._is_excluded_path(normalized_path):
            return []

        is_lockfile = _is_lockfile_path(normalized_path)
        is_test_or_example = _is_test_or_example_path(normalized_path)
        allow_generic = (not is_lockfile) and (
            self._config.scan_tests_generic_entropy or not is_test_or_example
        )

        detections: list[SecretDetection] = []
        in_pem_block = False
        last_pem_line_number = -10

        for line_number, raw_line in lines:
            if not raw_line:
                if in_pem_block and line_number == last_pem_line_number + 1:
                    last_pem_line_number = line_number
                else:
                    in_pem_block = False
                continue

            if self._config.respect_inline_allowlist and _has_inline_allowlist(raw_line):
                if _PEM_END_RE.search(raw_line):
                    in_pem_block = False
                continue

            bounded_line = (
                raw_line[:_MAX_STRUCTURED_LINE_CHARS]
                if len(raw_line) > _MAX_STRUCTURED_LINE_CHARS
                else raw_line
            )
            stripped_line = bounded_line.strip()

            occupied_spans: list[tuple[int, int]] = []

            # Maintain PEM private-key block state so base64 armor lines inside a
            # multiline key block do not emit duplicate high-entropy alerts, while
            # automatically resetting on END markers or non-contiguous diff hunks.
            if in_pem_block:
                end_match = _PEM_END_RE.search(bounded_line)
                if end_match is not None:
                    in_pem_block = False
                    occupied_spans.append((0, end_match.end()))
                elif line_number == last_pem_line_number + 1 and (
                    not stripped_line or _PEM_BODY_LINE_RE.match(stripped_line) is not None
                ):
                    last_pem_line_number = line_number
                    continue
                else:
                    in_pem_block = False

            # 1. PEM Private Key Header (SEC004)
            pem_match = _PEM_BEGIN_RE.search(bounded_line)
            if pem_match is not None:
                span = pem_match.span()
                occupied_spans.append(span)
                raw_header = pem_match.group(0)
                detections.append(
                    SecretDetection(
                        rule=RULE_PRIVATE_KEY,
                        file=normalized_path,
                        line=line_number,
                        column=span[0] + 1,
                        end_column=span[1],
                        redacted_value=redact_secret(raw_header, rule_id=RULE_PRIVATE_KEY.rule_id),
                        entropy=round(calculate_shannon_entropy(raw_header), 4),
                        confidence=0.99,
                        fingerprint=_secret_fingerprint(
                            RULE_PRIVATE_KEY.rule_id,
                            normalized_path,
                            bounded_line.strip(),
                        ),
                    )
                )
                if _PEM_END_RE.search(bounded_line, pos=span[1]) is None:
                    in_pem_block = True
                    last_pem_line_number = line_number

            # 2. Structured provider tokens (SEC001, SEC002, SEC005..SEC010)
            for rule, pattern, confidence in (
                (RULE_GITHUB_TOKEN, _GITHUB_TOKEN_RE, 0.99),
                (RULE_AWS_ACCESS_KEY, _AWS_ACCESS_KEY_RE, 0.97),
                (RULE_ANTHROPIC_KEY, _ANTHROPIC_KEY_RE, 0.99),
                (RULE_OPENAI_KEY, _OPENAI_KEY_RE, 0.99),
                (RULE_GOOGLE_API_KEY, _GOOGLE_API_KEY_RE, 0.96),
                (RULE_STRIPE_SECRET_KEY, _STRIPE_LIVE_KEY_RE, 0.99),
                (RULE_SLACK_CREDENTIAL, _SLACK_TOKEN_RE, 0.98),
                (RULE_PLATFORM_TOKEN, _PLATFORM_TOKEN_RE, 0.98),
            ):
                for match in pattern.finditer(bounded_line):
                    span = match.span()
                    if _spans_overlap(span, occupied_spans):
                        continue
                    token = match.group(0)
                    if (
                        rule.rule_id == RULE_AWS_ACCESS_KEY.rule_id
                        and not _is_valid_aws_access_key(token)
                    ):
                        continue
                    if _has_placeholder_marker(token):
                        continue
                    occupied_spans.append(span)
                    detections.append(
                        SecretDetection(
                            rule=rule,
                            file=normalized_path,
                            line=line_number,
                            column=span[0] + 1,
                            end_column=span[1],
                            redacted_value=redact_secret(token, rule_id=rule.rule_id),
                            entropy=round(calculate_shannon_entropy(token), 4),
                            confidence=confidence,
                            fingerprint=_secret_fingerprint(rule.rule_id, normalized_path, token),
                        )
                    )

            # 3. AWS Secret Access Key assignment (SEC003)
            for match in _AWS_SECRET_ASSIGN_RE.finditer(bounded_line):
                val_span = match.span("val")
                if _spans_overlap(val_span, occupied_spans):
                    continue
                secret_val = match.group("val")
                if (
                    secret_val in _AWS_DOC_EXAMPLE_SECRETS
                    or "EXAMPLE" in secret_val.upper()
                    or _has_placeholder_marker(secret_val)
                ):
                    continue
                entropy = calculate_shannon_entropy(secret_val)
                if entropy < 3.80:
                    continue
                occupied_spans.append(val_span)
                detections.append(
                    SecretDetection(
                        rule=RULE_AWS_SECRET_KEY,
                        file=normalized_path,
                        line=line_number,
                        column=val_span[0] + 1,
                        end_column=val_span[1],
                        redacted_value=redact_secret(
                            secret_val, rule_id=RULE_AWS_SECRET_KEY.rule_id
                        ),
                        entropy=round(entropy, 4),
                        confidence=0.96,
                        fingerprint=_secret_fingerprint(
                            RULE_AWS_SECRET_KEY.rule_id, normalized_path, secret_val
                        ),
                        variable_name=match.group("key"),
                    )
                )

            # 4. Connection URI embedded password (SEC011)
            for match in _CONNECTION_URI_RE.finditer(bounded_line):
                span = match.span()
                if _spans_overlap(span, occupied_spans):
                    continue
                password = match.group("password")
                if not _is_actionable_uri_password(password):
                    continue
                if is_test_or_example and not self._config.scan_tests_generic_entropy:
                    hostname = _extract_uri_hostname(match.group("host"))
                    if hostname in _LOCAL_CONTAINER_HOSTNAMES:
                        continue
                full_uri = match.group(0)
                occupied_spans.append(span)
                detections.append(
                    SecretDetection(
                        rule=RULE_CONNECTION_URI,
                        file=normalized_path,
                        line=line_number,
                        column=span[0] + 1,
                        end_column=span[1],
                        redacted_value=redact_secret(full_uri, rule_id=RULE_CONNECTION_URI.rule_id),
                        entropy=round(calculate_shannon_entropy(password), 4),
                        confidence=0.94,
                        fingerprint=_secret_fingerprint(
                            RULE_CONNECTION_URI.rule_id, normalized_path, full_uri
                        ),
                    )
                )

            # 5. Hardcoded Signed JWT (SEC012)
            if allow_generic:
                for match in _JWT_RE.finditer(bounded_line):
                    span = match.span()
                    if _spans_overlap(span, occupied_spans):
                        continue
                    jwt_token = match.group(0)
                    if not _is_actionable_jwt(jwt_token):
                        continue
                    occupied_spans.append(span)
                    detections.append(
                        SecretDetection(
                            rule=RULE_HARDCODED_JWT,
                            file=normalized_path,
                            line=line_number,
                            column=span[0] + 1,
                            end_column=span[1],
                            redacted_value=redact_secret(
                                jwt_token, rule_id=RULE_HARDCODED_JWT.rule_id
                            ),
                            entropy=round(calculate_shannon_entropy(jwt_token), 4),
                            confidence=0.92,
                            fingerprint=_secret_fingerprint(
                                RULE_HARDCODED_JWT.rule_id, normalized_path, jwt_token
                            ),
                        )
                    )

            # 6. Generic High-Entropy Secret Assignment & Bearer Header (SEC013)
            if allow_generic and len(raw_line) <= _MAX_GENERIC_LINE_CHARS:
                self._scan_generic_line_assignments(
                    normalized_path=normalized_path,
                    line_number=line_number,
                    line_text=raw_line,
                    occupied_spans=occupied_spans,
                    detections=detections,
                )

        return detections

    def _scan_generic_line_assignments(
        self,
        *,
        normalized_path: str,
        line_number: int,
        line_text: str,
        occupied_spans: list[tuple[int, int]],
        detections: list[SecretDetection],
    ) -> None:
        candidates: list[tuple[str, str, tuple[int, int]]] = []
        for match in _QUOTED_SECRET_ASSIGN_RE.finditer(line_text):
            candidates.append((match.group("key"), match.group("val"), match.span("val")))
        for match in _UNQUOTED_ENV_SECRET_RE.finditer(line_text):
            candidates.append((match.group("key"), match.group("val"), match.span("val")))
        for match in _BEARER_HEADER_RE.finditer(line_text):
            candidates.append(("Authorization", match.group("val"), match.span("val")))

        for key_name, secret_val, val_span in candidates:
            if _spans_overlap(val_span, occupied_spans):
                continue
            if len(secret_val) < self._config.min_generic_length:
                continue
            if _is_likely_generic_false_positive(secret_val, key_name=key_name):
                continue

            entropy = calculate_shannon_entropy(secret_val)
            if not self._passes_entropy_threshold(secret_val, entropy):
                continue

            occupied_spans.append(val_span)
            confidence = min(0.93, round(0.80 + max(0.0, entropy - 3.70) * 0.10, 2))
            detections.append(
                SecretDetection(
                    rule=RULE_GENERIC_HIGH_ENTROPY,
                    file=normalized_path,
                    line=line_number,
                    column=val_span[0] + 1,
                    end_column=val_span[1],
                    redacted_value=redact_secret(
                        secret_val, rule_id=RULE_GENERIC_HIGH_ENTROPY.rule_id
                    ),
                    entropy=round(entropy, 4),
                    confidence=confidence,
                    fingerprint=_secret_fingerprint(
                        RULE_GENERIC_HIGH_ENTROPY.rule_id, normalized_path, secret_val
                    ),
                    variable_name=key_name,
                )
            )

    def _passes_entropy_threshold(self, value: str, entropy: float) -> bool:
        return _passes_entropy_threshold(value, entropy, self._config)


def scan_pr_secrets(
    pr_payload: object,
    *,
    config: SecretScanConfig | None = None,
) -> list[SecretDetection]:
    """Scan added lines in a :class:`~github_.pr.PullRequestPayload` for hardcoded secrets."""
    return SecretScanner(config=config).scan_pr(pr_payload)


def scan_text_secrets(
    file_path: str,
    content: str,
    *,
    config: SecretScanConfig | None = None,
) -> list[SecretDetection]:
    """Scan raw text content for hardcoded secrets."""
    return SecretScanner(config=config).scan_text(file_path, content)


def run_secret_scan_gate(
    pr_payload: object,
    *,
    config: SecretScanConfig | None = None,
) -> ToolRunResult:
    """Execute deterministic PR secret scanning and package results as a :class:`ToolRunResult`."""
    started = time.perf_counter()
    detections = scan_pr_secrets(pr_payload, config=config)
    duration_ms = (time.perf_counter() - started) * 1000.0
    diagnostics = tuple(item.to_tool_diagnostic() for item in detections)
    if detections:
        status = ToolStatus.failed
        summary = f"Detected {len(detections)} hardcoded secret(s) or credential(s) in PR diff."
    else:
        status = ToolStatus.passed
        summary = "No hardcoded secrets or credentials detected in PR diff."
    return ToolRunResult(
        tool="secret_scanner",
        status=status,
        command=("openrabbit-secret-scanner", "--diff"),
        exit_code=1 if detections else 0,
        duration_ms=duration_ms,
        summary=summary,
        diagnostics=diagnostics,
    )


__all__ = [
    "ALL_SECRET_RULES",
    "LOCKFILE_NAMES",
    "RULE_ANTHROPIC_KEY",
    "RULE_AWS_ACCESS_KEY",
    "RULE_AWS_SECRET_KEY",
    "RULE_CONNECTION_URI",
    "RULE_GENERIC_HIGH_ENTROPY",
    "RULE_GITHUB_TOKEN",
    "RULE_GOOGLE_API_KEY",
    "RULE_HARDCODED_JWT",
    "RULE_OPENAI_KEY",
    "RULE_PLATFORM_TOKEN",
    "RULE_PRIVATE_KEY",
    "RULE_SLACK_CREDENTIAL",
    "RULE_STRIPE_SECRET_KEY",
    "SecretScanConfig",
    "SecretScanner",
    "calculate_shannon_entropy",
    "redact_secret",
    "redact_secrets_in_text",
    "run_secret_scan_gate",
    "scan_pr_secrets",
    "scan_text_secrets",
]
