"""Configurable Blocking Quality Gates (A-F) and OWASP/CWE/SOC2 Compliance Mapper (OP-201).

Combines SonarQube's ``Rating`` / ``QualityGate`` / ``SecurityStandards`` model
with CodeAnt AI's ``A``-``F`` PR quality scorecards and compliance reporting:

* **Dimension & Overall Letter Grades (``A`` through ``F``)**:
  - ``security``: secrets (``SEC*``), dependency CVEs (``SCA*``), IaC/workflow
    risks (``IAC*``), and security review findings.
  - ``reliability``: bug and critical/high performance findings plus failing
    local quality-gate tool runs.
  - ``maintainability``: AST complexity / dead-export detections (``HLTH001``-
    ``HLTH003``) and architecture / tests / style findings.
  - ``duplication``: duplicated line density or duplicated line count from
    ``HLTH004`` / :class:`~security_engine.code_health.DuplicateBlock`.
  - ``overall``: worst grade across the four dimensions.
* **Configurable Blocking or Advisory Quality Gate Policy**:
  - Minimum required letter grades per dimension and overall, plus optional
    numeric ceilings on critical/high/medium/security finding counts, maximum
    duplication percentage, and required tool pass status.
* **OWASP Top 10 2021, MITRE CWE (with CWE Top 25), and AICPA SOC2 Mapper**:
  - Maps deterministic rule IDs (``SEC001``-``SEC013``, ``SCA001``-``SCA002``,
    ``IAC001``-``IAC010``, ``HLTH001``-``HLTH004``) and untagged LLM review
    findings to canonical compliance controls without double-counting when both
    raw detections and agent :class:`~agents.models.Finding` objects are passed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Literal

from agents.models import Finding, Severity
from quality.models import ToolRunResult, ToolStatus
from ranking.ranker import RankedFinding
from security_engine.diff_utils import normalize_repo_rel_path
from security_engine.models import SecretDetection, SecurityRuleMetadata

if TYPE_CHECKING:
    from configs.schema import QualityGateSettings
    from security_engine.code_health import CodeHealthDetection, DuplicateBlock
    from security_engine.iac import IaCDetection
    from security_engine.sca_osv import DependencyVulnerability

QualityGateGradeLetter = Literal["A", "B", "C", "D", "E", "F"]
QualityDimension = Literal["security", "reliability", "maintainability", "duplication"]

_FAILED_TOOL_STATUSES: frozenset[ToolStatus] = frozenset(
    {ToolStatus.failed, ToolStatus.timed_out, ToolStatus.error}
)
_RULE_ID_TAG_RE = re.compile(r"\[((?:SEC|SCA|IAC|HLTH)\d{3})\]")
_EXPLICIT_CWE_RE = re.compile(r"\bCWE-(\d+)\b", re.IGNORECASE)
_HLTH004_SPAN_RE = re.compile(r"\blines\s+(\d+)-(\d+)\b")


class GradeRating(IntEnum):
    """Ordered letter rating where ``A (1)`` is best and ``F (6)`` is worst."""

    A = 1
    B = 2
    C = 3
    D = 4
    E = 5
    F = 6

    @property
    def letter(self) -> QualityGateGradeLetter:
        return self.name  # type: ignore[return-value]

    def meets_minimum(self, required: GradeRating) -> bool:
        """Return ``True`` when this grade is at least as good as ``required``."""
        return self.value <= required.value

    def is_worse_than(self, other: GradeRating) -> bool:
        """Return ``True`` when this grade is strictly worse than ``other``."""
        return self.value > other.value

    @classmethod
    def from_letter(cls, raw: str | GradeRating) -> GradeRating:
        if isinstance(raw, GradeRating):
            return raw
        cleaned = str(raw).strip().upper()
        try:
            return cls[cleaned]
        except KeyError as exc:
            raise ValueError(f"Unsupported quality gate grade {raw!r}; expected A-F") from exc


# ---------------------------------------------------------------------------
# Canonical Compliance Standards (OWASP Top 10 2021, CWE Top 25, SOC2)
# ---------------------------------------------------------------------------

OWASP_TOP_10_2021: tuple[str, ...] = (
    "A01:2021-Broken Access Control",
    "A02:2021-Cryptographic Failures",
    "A03:2021-Injection",
    "A04:2021-Insecure Design",
    "A05:2021-Security Misconfiguration",
    "A06:2021-Vulnerable and Outdated Components",
    "A07:2021-Identification and Authentication Failures",
    "A08:2021-Software and Data Integrity Failures",
    "A09:2021-Security Logging and Monitoring Failures",
    "A10:2021-Server-Side Request Forgery",
)

SOC2_CONTROL_TITLES: dict[str, str] = {
    "CC6.1": "Logical Access Security and Credential Protection",
    "CC6.3": "Role-Based Access and Least-Privilege Authorization",
    "CC6.6": "System Boundary and Network Ingress Protection",
    "CC6.7": "Transmission and Storage Encryption Controls",
    "CC7.1": "Vulnerability, Configuration, and Integrity Detection",
    "CC7.2": "Security Event Logging and Anomaly Monitoring",
    "CC8.1": "Change Management, Testing, and Software Quality",
}

# MITRE CWE Top 25 (2024/2025 union, aligned with SonarQube SecurityStandards.java)
CWE_TOP_25_IDS: frozenset[str] = frozenset(
    {
        "CWE-20",
        "CWE-22",
        "CWE-77",
        "CWE-78",
        "CWE-79",
        "CWE-89",
        "CWE-94",
        "CWE-119",
        "CWE-120",
        "CWE-121",
        "CWE-122",
        "CWE-125",
        "CWE-190",
        "CWE-200",
        "CWE-269",
        "CWE-276",
        "CWE-284",
        "CWE-287",
        "CWE-306",
        "CWE-352",
        "CWE-400",
        "CWE-416",
        "CWE-434",
        "CWE-476",
        "CWE-502",
        "CWE-639",
        "CWE-770",
        "CWE-787",
        "CWE-798",
        "CWE-862",
        "CWE-863",
        "CWE-918",
    }
)

CWE_TITLES: dict[str, str] = {
    "CWE-20": "Improper Input Validation",
    "CWE-22": "Path Traversal",
    "CWE-78": "OS Command Injection",
    "CWE-79": "Cross-site Scripting (XSS)",
    "CWE-89": "SQL Injection",
    "CWE-94": "Improper Control of Generation of Code (Code Injection)",
    "CWE-250": "Execution with Unnecessary Privileges",
    "CWE-284": "Improper Access Control",
    "CWE-285": "Improper Authorization",
    "CWE-287": "Improper Authentication",
    "CWE-295": "Improper Certificate Validation",
    "CWE-311": "Missing Encryption of Sensitive Data",
    "CWE-319": "Cleartext Transmission of Sensitive Information",
    "CWE-321": "Use of Hard-coded Cryptographic Key",
    "CWE-327": "Use of a Broken or Risky Cryptographic Algorithm",
    "CWE-330": "Use of Insufficiently Random Values",
    "CWE-347": "Improper Verification of Cryptographic Signature",
    "CWE-352": "Cross-Site Request Forgery (CSRF)",
    "CWE-400": "Uncontrolled Resource Consumption",
    "CWE-494": "Download of Code Without Integrity Check",
    "CWE-502": "Deserialization of Untrusted Data",
    "CWE-522": "Insufficiently Protected Credentials",
    "CWE-532": "Insertion of Sensitive Information into Log File",
    "CWE-561": "Dead Code",
    "CWE-601": "URL Redirection to Untrusted Site (Open Redirect)",
    "CWE-611": "Improper Restriction of XML External Entity Reference (XXE)",
    "CWE-732": "Incorrect Permission Assignment for Critical Resource",
    "CWE-798": "Use of Hard-coded Credentials",
    "CWE-829": "Inclusion of Functionality from Untrusted Control Sphere",
    "CWE-862": "Missing Authorization",
    "CWE-863": "Incorrect Authorization",
    "CWE-918": "Server-Side Request Forgery (SSRF)",
    "CWE-1041": "Use of Redundant Code",
    "CWE-1121": "Excessive McCabe Cyclomatic Complexity",
    "CWE-1395": "Dependency on Vulnerable Third-Party Component",
}

_CWE_TO_STANDARDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "CWE-22": (("A01:2021-Broken Access Control",), ("CC6.1", "CC6.6")),
    "CWE-78": (("A03:2021-Injection",), ("CC6.1", "CC7.1")),
    "CWE-79": (("A03:2021-Injection",), ("CC6.1", "CC7.1")),
    "CWE-89": (("A03:2021-Injection",), ("CC6.1", "CC7.1")),
    "CWE-94": (("A03:2021-Injection", "A08:2021-Software and Data Integrity Failures"), ("CC7.1",)),
    "CWE-250": (("A05:2021-Security Misconfiguration",), ("CC6.1", "CC6.3")),
    "CWE-284": (("A01:2021-Broken Access Control",), ("CC6.1", "CC6.3")),
    "CWE-285": (("A01:2021-Broken Access Control",), ("CC6.3",)),
    "CWE-287": (("A07:2021-Identification and Authentication Failures",), ("CC6.1",)),
    "CWE-295": (
        ("A02:2021-Cryptographic Failures", "A07:2021-Identification and Authentication Failures"),
        ("CC6.7",),
    ),
    "CWE-311": (("A02:2021-Cryptographic Failures",), ("CC6.7",)),
    "CWE-319": (("A02:2021-Cryptographic Failures",), ("CC6.7",)),
    "CWE-321": (("A02:2021-Cryptographic Failures",), ("CC6.1", "CC6.7")),
    "CWE-327": (("A02:2021-Cryptographic Failures",), ("CC6.7",)),
    "CWE-330": (("A02:2021-Cryptographic Failures",), ("CC6.7",)),
    "CWE-352": (("A01:2021-Broken Access Control",), ("CC6.1", "CC6.6")),
    "CWE-494": (("A08:2021-Software and Data Integrity Failures",), ("CC7.1",)),
    "CWE-502": (("A08:2021-Software and Data Integrity Failures",), ("CC7.1",)),
    "CWE-522": (("A07:2021-Identification and Authentication Failures",), ("CC6.1",)),
    "CWE-532": (("A09:2021-Security Logging and Monitoring Failures",), ("CC7.2",)),
    "CWE-561": ((), ("CC8.1",)),
    "CWE-601": (("A01:2021-Broken Access Control",), ("CC6.6",)),
    "CWE-611": (("A05:2021-Security Misconfiguration",), ("CC7.1",)),
    "CWE-732": (("A05:2021-Security Misconfiguration",), ("CC6.1", "CC6.3")),
    "CWE-798": (("A07:2021-Identification and Authentication Failures",), ("CC6.1", "CC6.7")),
    "CWE-829": (("A08:2021-Software and Data Integrity Failures",), ("CC7.1",)),
    "CWE-862": (("A01:2021-Broken Access Control",), ("CC6.3",)),
    "CWE-863": (("A01:2021-Broken Access Control",), ("CC6.3",)),
    "CWE-918": (("A10:2021-Server-Side Request Forgery",), ("CC6.6", "CC7.1")),
    "CWE-1041": ((), ("CC8.1",)),
    "CWE-1121": ((), ("CC8.1",)),
    "CWE-1395": (("A06:2021-Vulnerable and Outdated Components",), ("CC7.1",)),
}

# Word-bounded heuristic patterns for untagged LLM security findings
_HEURISTIC_SECURITY_PATTERNS: tuple[
    tuple[re.Pattern[str], tuple[str, ...], tuple[str, ...], tuple[str, ...]],
    ...,
] = (
    (
        re.compile(r"\b(?:sql\s+injection|sqli|raw\s+sql|interpolated\s+sql)\b", re.IGNORECASE),
        ("CWE-89",),
        ("A03:2021-Injection",),
        ("CC6.1", "CC7.1"),
    ),
    (
        re.compile(r"\b(?:xss|cross[- ]site\s+scripting|dangerouslysetinnerhtml)\b", re.IGNORECASE),
        ("CWE-79",),
        ("A03:2021-Injection",),
        ("CC6.1", "CC7.1"),
    ),
    (
        re.compile(
            r"\b(?:command\s+injection|shell\s+injection|os\s+command|shell\s*=\s*true)\b",
            re.IGNORECASE,
        ),
        ("CWE-78",),
        ("A03:2021-Injection",),
        ("CC6.1", "CC7.1"),
    ),
    (
        re.compile(
            r"\b(?:code\s+injection|eval\s+injection|template\s+injection|ssti)\b", re.IGNORECASE
        ),
        ("CWE-94",),
        ("A03:2021-Injection",),
        ("CC7.1",),
    ),
    (
        re.compile(r"\b(?:path\s+traversal|directory\s+traversal|zip\s*slip)\b", re.IGNORECASE),
        ("CWE-22",),
        ("A01:2021-Broken Access Control",),
        ("CC6.1", "CC6.6"),
    ),
    (
        re.compile(r"\b(?:ssrf|server[- ]side\s+request\s+forgery)\b", re.IGNORECASE),
        ("CWE-918",),
        ("A10:2021-Server-Side Request Forgery",),
        ("CC6.6", "CC7.1"),
    ),
    (
        re.compile(r"\b(?:csrf|cross[- ]site\s+request\s+forgery)\b", re.IGNORECASE),
        ("CWE-352",),
        ("A01:2021-Broken Access Control",),
        ("CC6.1", "CC6.6"),
    ),
    (
        re.compile(r"\b(?:xxe|xml\s+external\s+entity)\b", re.IGNORECASE),
        ("CWE-611",),
        ("A05:2021-Security Misconfiguration",),
        ("CC7.1",),
    ),
    (
        re.compile(
            r"\b(?:unsafe\s+deserialization|untrusted\s+deserialization|pickle\.loads|yaml\.load)\b",
            re.IGNORECASE,
        ),
        ("CWE-502",),
        ("A08:2021-Software and Data Integrity Failures",),
        ("CC7.1",),
    ),
    (
        re.compile(r"\b(?:open\s+redirect|unvalidated\s+redirect)\b", re.IGNORECASE),
        ("CWE-601",),
        ("A01:2021-Broken Access Control",),
        ("CC6.6",),
    ),
    (
        re.compile(
            r"\b(?:missing\s+authorization|lacks\s+an?\s+authorization|idor|insecure\s+direct\s+object|privilege\s+escalation|broken\s+access\s+control)\b",
            re.IGNORECASE,
        ),
        ("CWE-862",),
        ("A01:2021-Broken Access Control",),
        ("CC6.3",),
    ),
    (
        re.compile(
            r"\b(?:authentication\s+bypass|improper\s+authentication|missing\s+authentication|session\s+fixation)\b",
            re.IGNORECASE,
        ),
        ("CWE-287",),
        ("A07:2021-Identification and Authentication Failures",),
        ("CC6.1",),
    ),
    (
        re.compile(
            r"\b(?:hard[- ]?coded\s+(?:secret|password|token|key|credential)|committed\s+(?:secret|credential)|private\s+key)\b",
            re.IGNORECASE,
        ),
        ("CWE-798",),
        ("A07:2021-Identification and Authentication Failures",),
        ("CC6.1", "CC6.7"),
    ),
    (
        re.compile(
            r"\b(?:tls\s+verification\s+disabled|verify\s*=\s*false|insecure_skip_verify|certificate\s+validation)\b",
            re.IGNORECASE,
        ),
        ("CWE-295",),
        ("A02:2021-Cryptographic Failures",),
        ("CC6.7",),
    ),
    (
        re.compile(
            r"\b(?:weak\s+(?:hash|crypto|cipher|encryption)|broken\s+hashing|\bmd5\b|\bsha1\b|ECB\s+mode)\b",
            re.IGNORECASE,
        ),
        ("CWE-327",),
        ("A02:2021-Cryptographic Failures",),
        ("CC6.7",),
    ),
    (
        re.compile(
            r"\b(?:logging\s+of\s+sensitive|secret[s]?\s+in\s+log|sensitive\s+data\s+logged)\b",
            re.IGNORECASE,
        ),
        ("CWE-532",),
        ("A09:2021-Security Logging and Monitoring Failures",),
        ("CC7.2",),
    ),
)

_RULE_CATALOG_CACHE: dict[str, SecurityRuleMetadata] | None = None


def lookup_security_rule(rule_id: str) -> SecurityRuleMetadata | None:
    """Resolve a deterministic rule ID (``SEC*``, ``SCA*``, ``IAC*``, ``HLTH*``) to its metadata."""
    global _RULE_CATALOG_CACHE
    if _RULE_CATALOG_CACHE is None:
        from security_engine.code_health import ALL_CODE_HEALTH_RULES
        from security_engine.iac import ALL_IAC_RULES
        from security_engine.sca_osv import RULE_SCA_HIGH_CRITICAL, RULE_SCA_MEDIUM_LOW
        from security_engine.secrets import ALL_SECRET_RULES

        catalog: dict[str, SecurityRuleMetadata] = {}
        for rule in (
            *ALL_SECRET_RULES,
            RULE_SCA_HIGH_CRITICAL,
            RULE_SCA_MEDIUM_LOW,
            *ALL_IAC_RULES,
            *ALL_CODE_HEALTH_RULES,
        ):
            catalog[rule.rule_id.upper()] = rule
        _RULE_CATALOG_CACHE = catalog
    return _RULE_CATALOG_CACHE.get(rule_id.strip().upper())


# ---------------------------------------------------------------------------
# Compliance Mapping & Report Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComplianceMapping:
    """Mapped compliance metadata for one finding or deterministic detection."""

    file: str
    line: int
    severity: Severity
    category: str
    title: str
    rule_id: str | None
    cwe_ids: tuple[str, ...]
    owasp_categories: tuple[str, ...]
    soc2_controls: tuple[str, ...]
    cwe_top_25_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "severity": self.severity.name,
            "category": self.category,
            "title": self.title,
            "rule_id": self.rule_id,
            "cwe_ids": list(self.cwe_ids),
            "owasp_categories": list(self.owasp_categories),
            "soc2_controls": list(self.soc2_controls),
            "cwe_top_25_ids": list(self.cwe_top_25_ids),
        }


@dataclass(frozen=True)
class StandardControlSummary:
    """Aggregated status for one OWASP category, CWE weakness, or SOC2 control."""

    control_id: str
    title: str
    finding_count: int
    highest_severity: Severity | None
    is_cwe_top_25: bool = False

    @property
    def passed(self) -> bool:
        return self.finding_count == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "control_id": self.control_id,
            "title": self.title,
            "passed": self.passed,
            "finding_count": self.finding_count,
            "highest_severity": (
                self.highest_severity.name if self.highest_severity is not None else None
            ),
            "is_cwe_top_25": self.is_cwe_top_25,
        }


@dataclass(frozen=True)
class ComplianceReport:
    """Aggregated OWASP Top 10 2021, CWE, and SOC2 compliance posture for a PR or repo."""

    mappings: tuple[ComplianceMapping, ...]
    owasp_top_10: tuple[StandardControlSummary, ...]
    cwe_summary: tuple[StandardControlSummary, ...]
    soc2_controls: tuple[StandardControlSummary, ...]

    @property
    def owasp_violation_count(self) -> int:
        return sum(item.finding_count for item in self.owasp_top_10)

    @property
    def cwe_top_25_violation_count(self) -> int:
        return sum(item.finding_count for item in self.cwe_summary if item.is_cwe_top_25)

    @property
    def soc2_impacted_controls(self) -> tuple[str, ...]:
        return tuple(item.control_id for item in self.soc2_controls if not item.passed)

    @property
    def compliant(self) -> bool:
        """Return ``True`` when zero security/compliance violations were mapped."""
        return (
            self.owasp_violation_count == 0
            and not self.cwe_summary
            and not self.soc2_impacted_controls
        )

    def to_markdown(self) -> str:
        """Render a concise GitHub Markdown compliance matrix."""
        lines: list[str] = ["#### Compliance Posture (OWASP Top 10 2021 / CWE / SOC2)"]
        failed_owasp = [c for c in self.owasp_top_10 if not c.passed]
        failed_soc2 = [c for c in self.soc2_controls if not c.passed]
        lines.append(
            f"- **OWASP Top 10 2021**: {10 - len(failed_owasp)}/10 categories clean "
            f"({self.owasp_violation_count} finding(s))"
        )
        lines.append(
            f"- **MITRE CWE**: {len(self.cwe_summary)} distinct CWE(s) triggered "
            f"({self.cwe_top_25_violation_count} in CWE Top 25)"
        )
        lines.append(
            f"- **SOC2 Trust Services Criteria**: "
            f"{len(self.soc2_controls) - len(failed_soc2)}/{len(self.soc2_controls)} controls clean"
        )
        if failed_owasp or self.cwe_summary or failed_soc2:
            lines.append("")
            lines.append("| Framework | Control / Category | Status | Findings | Max Severity |")
            lines.append("|---|---|---|---|---|")
            for item in failed_owasp:
                sev = item.highest_severity.name.upper() if item.highest_severity else "-"
                lines.append(
                    f"| OWASP 2021 | `{item.control_id}` | **FAIL** | {item.finding_count} | {sev} |"
                )
            for item in self.cwe_summary[:15]:
                sev = item.highest_severity.name.upper() if item.highest_severity else "-"
                top25 = " (Top 25)" if item.is_cwe_top_25 else ""
                lines.append(
                    f"| CWE | `{item.control_id}` {item.title}{top25} | **FAIL** | "
                    f"{item.finding_count} | {sev} |"
                )
            for item in failed_soc2:
                sev = item.highest_severity.name.upper() if item.highest_severity else "-"
                lines.append(
                    f"| SOC2 | `{item.control_id}` {item.title} | **IMPACTED** | "
                    f"{item.finding_count} | {sev} |"
                )
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "compliant": self.compliant,
            "owasp_violation_count": self.owasp_violation_count,
            "cwe_top_25_violation_count": self.cwe_top_25_violation_count,
            "soc2_impacted_controls": list(self.soc2_impacted_controls),
            "owasp_top_10": [item.as_dict() for item in self.owasp_top_10],
            "cwe_summary": [item.as_dict() for item in self.cwe_summary],
            "soc2_controls": [item.as_dict() for item in self.soc2_controls],
            "mappings": [item.as_dict() for item in self.mappings],
        }


def map_finding_compliance(
    finding: Finding,
    *,
    rule: SecurityRuleMetadata | None = None,
) -> ComplianceMapping:
    """Map a single :class:`~agents.models.Finding` onto OWASP 2021, CWE, and SOC2 controls."""
    tag_match = _RULE_ID_TAG_RE.search(finding.title)
    rule_id = rule.rule_id if rule is not None else (tag_match.group(1) if tag_match else None)
    resolved_rule = rule or (lookup_security_rule(rule_id) if rule_id else None)

    cwes: list[str] = []
    owasps: list[str] = []
    soc2s: list[str] = []

    if resolved_rule is not None:
        cwes.extend(resolved_rule.cwe_ids)
        owasps.extend(resolved_rule.owasp_categories)
        soc2s.extend(resolved_rule.soc2_controls)

    combined_text = f"{finding.title}\n{finding.reason}"
    for m_cwe in _EXPLICIT_CWE_RE.finditer(combined_text):
        cwe_code = f"CWE-{int(m_cwe.group(1))}"
        if cwe_code not in cwes:
            cwes.append(cwe_code)

    is_security = finding.category.strip().lower() == "security"
    if not cwes and is_security:
        for pattern, p_cwes, p_owasps, p_soc2s in _HEURISTIC_SECURITY_PATTERNS:
            if pattern.search(combined_text) is not None:
                for c in p_cwes:
                    if c not in cwes:
                        cwes.append(c)
                for o in p_owasps:
                    if o not in owasps:
                        owasps.append(o)
                for s in p_soc2s:
                    if s not in soc2s:
                        soc2s.append(s)

    # Enrich OWASP / SOC2 from matched CWEs
    for cwe_code in list(cwes):
        inferred = _CWE_TO_STANDARDS.get(cwe_code)
        if inferred is not None:
            for o in inferred[0]:
                if o not in owasps:
                    owasps.append(o)
            for s in inferred[1]:
                if s not in soc2s:
                    soc2s.append(s)

    # Fallback for unclassified security vs non-security quality findings
    if is_security:
        if not owasps:
            owasps.append("A04:2021-Insecure Design")
        if not soc2s:
            soc2s.append("CC7.1")
    elif not soc2s and finding.severity >= Severity.medium:
        soc2s.append("CC8.1")

    canonical_owasps = tuple(dict.fromkeys(o for o in owasps if o in OWASP_TOP_10_2021))
    canonical_cwes = tuple(dict.fromkeys(cwes))
    canonical_soc2 = tuple(dict.fromkeys(s for s in soc2s if s in SOC2_CONTROL_TITLES))
    top_25 = tuple(c for c in canonical_cwes if c in CWE_TOP_25_IDS)

    return ComplianceMapping(
        file=normalize_repo_rel_path(finding.file) or finding.file,
        line=finding.line,
        severity=finding.severity,
        category=finding.category.strip().lower(),
        title=finding.title,
        rule_id=rule_id,
        cwe_ids=canonical_cwes,
        owasp_categories=canonical_owasps,
        soc2_controls=canonical_soc2,
        cwe_top_25_ids=top_25,
    )


# ---------------------------------------------------------------------------
# Quality Gate Policy, Dimension Scorecards, and Evaluation Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QualityGatePolicy:
    """Configurable blocking or advisory quality gate thresholds (SonarQube / CodeAnt style)."""

    enabled: bool = True
    blocking: bool = True
    min_overall_grade: QualityGateGradeLetter = "C"
    min_security_grade: QualityGateGradeLetter = "B"
    min_reliability_grade: QualityGateGradeLetter = "C"
    min_maintainability_grade: QualityGateGradeLetter = "C"
    min_duplication_grade: QualityGateGradeLetter = "C"
    max_critical_findings: int | None = 0
    max_high_findings: int | None = 0
    max_medium_findings: int | None = None
    max_security_findings: int | None = None
    max_duplication_pct: float | None = 10.0
    require_tools_pass: bool = True

    def __post_init__(self) -> None:
        for attr in (
            "min_overall_grade",
            "min_security_grade",
            "min_reliability_grade",
            "min_maintainability_grade",
            "min_duplication_grade",
        ):
            GradeRating.from_letter(getattr(self, attr))
        for count_attr in (
            "max_critical_findings",
            "max_high_findings",
            "max_medium_findings",
            "max_security_findings",
        ):
            val = getattr(self, count_attr)
            if val is not None and val < 0:
                raise ValueError(f"{count_attr} must be >= 0 or None")
        if self.max_duplication_pct is not None and not (0.0 <= self.max_duplication_pct <= 100.0):
            raise ValueError("max_duplication_pct must be between 0.0 and 100.0")

    @classmethod
    def from_settings(cls, settings: QualityGateSettings) -> QualityGatePolicy:
        return cls(
            enabled=settings.enabled,
            blocking=settings.blocking,
            min_overall_grade=settings.min_overall_grade,
            min_security_grade=settings.min_security_grade,
            min_reliability_grade=settings.min_reliability_grade,
            min_maintainability_grade=settings.min_maintainability_grade,
            min_duplication_grade=settings.min_duplication_grade,
            max_critical_findings=settings.max_critical_findings,
            max_high_findings=settings.max_high_findings,
            max_medium_findings=settings.max_medium_findings,
            max_security_findings=settings.max_security_findings,
            max_duplication_pct=settings.max_duplication_pct,
            require_tools_pass=settings.require_tools_pass,
        )


@dataclass(frozen=True)
class DimensionScore:
    """Computed ``A``-``F`` rating and issue breakdown for one quality dimension."""

    dimension: QualityDimension
    grade: GradeRating
    issue_count: int
    critical_count: int = 0
    high_count: int = 0
    medium_count: int = 0
    low_count: int = 0
    summary: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "grade": self.grade.letter,
            "grade_index": int(self.grade),
            "issue_count": self.issue_count,
            "critical_count": self.critical_count,
            "high_count": self.high_count,
            "medium_count": self.medium_count,
            "low_count": self.low_count,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class QualityGateConditionResult:
    """Evaluation result for one quality gate condition."""

    metric: str
    operator: str
    expected: str
    actual: str
    passed: bool
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "operator": self.operator,
            "expected": self.expected,
            "actual": self.actual,
            "passed": self.passed,
            "message": self.message,
        }


@dataclass(frozen=True)
class QualityGateEvaluation:
    """Complete quality gate verdict, ``A``-``F`` scorecard, and compliance report."""

    passed: bool
    status: Literal["passed", "failed", "advisory_failed", "disabled"]
    overall_grade: GradeRating
    dimensions: Mapping[QualityDimension, DimensionScore]
    conditions: tuple[QualityGateConditionResult, ...]
    findings: tuple[Finding, ...]
    duplicated_lines: int
    duplication_pct: float | None
    failed_tools: tuple[str, ...]
    policy: QualityGatePolicy
    compliance: ComplianceReport

    @property
    def failed_conditions(self) -> tuple[QualityGateConditionResult, ...]:
        return tuple(cond for cond in self.conditions if not cond.passed)

    @property
    def check_conclusion(self) -> Literal["success", "failure", "neutral"]:
        if not self.policy.enabled:
            return "neutral"
        if self.passed:
            return "success"
        return "failure" if self.policy.blocking else "neutral"

    def to_markdown(self) -> str:
        """Render a CodeAnt / SonarQube style Quality Gate & Compliance Markdown report."""
        badge = (
            "PASSED"
            if self.passed
            else ("FAILED (Blocking)" if self.policy.blocking else "FAILED (Advisory)")
        )
        if not self.policy.enabled:
            badge = "DISABLED"

        lines: list[str] = [
            f"### OpenRabbit Quality Gate: **{badge}** - Overall Grade **`{self.overall_grade.letter}`**",
            "",
            "| Dimension | Grade | Issues | Breakdown |",
            "|---|---|---|---|",
        ]
        for dim_key in ("security", "reliability", "maintainability", "duplication"):
            dim = self.dimensions[dim_key]
            lines.append(
                f"| **{dim.dimension.capitalize()}** | **`{dim.grade.letter}`** | "
                f"{dim.issue_count} | {dim.summary} |"
            )

        if self.failed_conditions:
            lines.append("")
            lines.append("#### Failed Quality Gate Conditions")
            for cond in self.failed_conditions:
                lines.append(f"- `{cond.metric}`: actual `{cond.actual}` ({cond.message})")

        lines.append("")
        lines.append(self.compliance.to_markdown())
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "status": self.status,
            "check_conclusion": self.check_conclusion,
            "overall_grade": self.overall_grade.letter,
            "overall_grade_index": int(self.overall_grade),
            "duplicated_lines": self.duplicated_lines,
            "duplication_pct": self.duplication_pct,
            "failed_tools": list(self.failed_tools),
            "dimensions": {k: v.as_dict() for k, v in self.dimensions.items()},
            "conditions": [c.as_dict() for c in self.conditions],
            "compliance": self.compliance.as_dict(),
        }


# ---------------------------------------------------------------------------
# Issue Normalization & Anti-Double-Counting Ingestion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _NormalizedIssue:
    finding: Finding
    rule: SecurityRuleMetadata | None
    is_deterministic: bool


def _collect_normalized_issues(
    *,
    findings: Sequence[Finding | RankedFinding] = (),
    secret_detections: Sequence[SecretDetection] = (),
    sca_vulnerabilities: Sequence[DependencyVulnerability] = (),
    iac_detections: Sequence[IaCDetection] = (),
    code_health_detections: Sequence[CodeHealthDetection] = (),
    duplicate_blocks: Sequence[DuplicateBlock] = (),
) -> tuple[list[_NormalizedIssue], int]:
    """Unify typed detections and review findings without double-counting duplicates."""
    issues: list[_NormalizedIssue] = []
    seen_exact: set[tuple[str, int, str, str]] = set()
    dup_lines_by_file: dict[str, set[int]] = {}

    def _add_issue(
        finding_obj: Finding,
        rule_meta: SecurityRuleMetadata | None,
        deterministic: bool,
    ) -> None:
        norm_path = normalize_repo_rel_path(finding_obj.file) or finding_obj.file
        tag_m = _RULE_ID_TAG_RE.search(finding_obj.title)
        rule_key = (
            rule_meta.rule_id
            if rule_meta is not None
            else (tag_m.group(1) if tag_m is not None else finding_obj.title.strip())
        )
        dedup_key = (norm_path, finding_obj.line, rule_key, finding_obj.reason.strip())
        if dedup_key in seen_exact:
            return
        seen_exact.add(dedup_key)
        resolved = rule_meta or (lookup_security_rule(rule_key) if tag_m is not None else None)
        issues.append(
            _NormalizedIssue(
                finding=finding_obj,
                rule=resolved,
                is_deterministic=deterministic or (resolved is not None),
            )
        )

    for sec in secret_detections:
        _add_issue(sec.to_finding(), sec.rule, True)
    for vuln in sca_vulnerabilities:
        _add_issue(vuln.to_finding(), vuln.rule, True)
    for iac_det in iac_detections:
        _add_issue(iac_det.to_finding(), iac_det.rule, True)
    for hlth in code_health_detections:
        _add_issue(hlth.to_finding(), hlth.rule, True)
        if hlth.rule.rule_id == "HLTH004":
            norm_p = normalize_repo_rel_path(hlth.file) or hlth.file
            line_bucket = dup_lines_by_file.setdefault(norm_p, set())
            if hlth.related_lines:
                line_bucket.update(hlth.related_lines)
            elif hlth.line >= 1:
                line_bucket.add(hlth.line)

    for blk in duplicate_blocks:
        norm_p = normalize_repo_rel_path(blk.file) or blk.file
        dup_lines_by_file.setdefault(norm_p, set()).update(range(blk.start_line, blk.end_line + 1))

    for item in findings:
        raw_f = item.finding if isinstance(item, RankedFinding) else item
        _add_issue(raw_f, None, False)
        if "[HLTH004]" in raw_f.title:
            norm_p = normalize_repo_rel_path(raw_f.file) or raw_f.file
            span_m = _HLTH004_SPAN_RE.search(raw_f.reason)
            if span_m is not None:
                start_l, end_l = int(span_m.group(1)), int(span_m.group(2))
                if 1 <= start_l <= end_l:
                    dup_lines_by_file.setdefault(norm_p, set()).update(range(start_l, end_l + 1))

    # Synthesize HLTH004 issues for any DuplicateBlocks not already represented in code_health_detections/findings
    existing_hlth004_locs = {
        (normalize_repo_rel_path(iss.finding.file) or iss.finding.file, iss.finding.line)
        for iss in issues
        if iss.rule is not None and iss.rule.rule_id == "HLTH004"
    }
    if duplicate_blocks:
        from security_engine.code_health import RULE_DUPLICATED_BLOCK

        for blk in duplicate_blocks:
            norm_blk_file = normalize_repo_rel_path(blk.file) or blk.file
            if (norm_blk_file, blk.start_line) in existing_hlth004_locs:
                continue
            other_loc = (
                f"lines {blk.other_start_line}-{blk.other_end_line}"
                if blk.other_file == blk.file
                else f"`{blk.other_file}` lines {blk.other_start_line}-{blk.other_end_line}"
            )
            synth = Finding(
                severity=RULE_DUPLICATED_BLOCK.severity,
                category="architecture",
                file=blk.file,
                line=blk.start_line,
                confidence=0.93,
                title=f"{RULE_DUPLICATED_BLOCK.title} [HLTH004]",
                reason=(
                    f"In `lines {blk.start_line}-{blk.end_line}`: "
                    f"{blk.end_line - blk.start_line + 1} lines ({blk.token_count} tokens) "
                    f"duplicate {other_loc}."
                ),
                suggestion=RULE_DUPLICATED_BLOCK.remediation,
                fix="",
            )
            _add_issue(synth, RULE_DUPLICATED_BLOCK, True)

    total_dup_lines = sum(len(line_set) for line_set in dup_lines_by_file.values())
    return issues, total_dup_lines


# ---------------------------------------------------------------------------
# Dimension Grading Formulas (A-F)
# ---------------------------------------------------------------------------


def _count_severities(items: Sequence[_NormalizedIssue]) -> tuple[int, int, int, int]:
    crit = sum(1 for i in items if i.finding.severity == Severity.critical)
    high = sum(1 for i in items if i.finding.severity == Severity.high)
    med = sum(1 for i in items if i.finding.severity == Severity.medium)
    low = sum(1 for i in items if i.finding.severity == Severity.low)
    return crit, high, med, low


def _format_breakdown(crit: int, high: int, med: int, low: int, *, clean_text: str) -> str:
    parts: list[str] = []
    if crit:
        parts.append(f"{crit} critical")
    if high:
        parts.append(f"{high} high")
    if med:
        parts.append(f"{med} medium")
    if low:
        parts.append(f"{low} low")
    return ", ".join(parts) if parts else clean_text


def _score_security(issues: Sequence[_NormalizedIssue]) -> DimensionScore:
    crit, high, med, low = _count_severities(issues)
    has_det_critical = any(
        i.is_deterministic and i.finding.severity == Severity.critical for i in issues
    )
    if not issues:
        grade = GradeRating.A
    elif has_det_critical or crit >= 2:
        grade = GradeRating.F
    elif crit == 1 or high >= 2:
        grade = GradeRating.E
    elif high == 1 or med >= 2:
        grade = GradeRating.D
    elif med == 1 or low >= 3:
        grade = GradeRating.C
    else:
        grade = GradeRating.B
    return DimensionScore(
        dimension="security",
        grade=grade,
        issue_count=len(issues),
        critical_count=crit,
        high_count=high,
        medium_count=med,
        low_count=low,
        summary=_format_breakdown(crit, high, med, low, clean_text="0 vulnerabilities or secrets"),
    )


def _score_reliability(
    issues: Sequence[_NormalizedIssue],
    failed_tools: Sequence[str],
) -> DimensionScore:
    crit, high, med, low = _count_severities(issues)
    n_tools = len(failed_tools)
    if not issues and n_tools == 0:
        grade = GradeRating.A
    elif crit >= 2:
        grade = GradeRating.F
    elif crit == 1 or high >= 2 or n_tools >= 2:
        grade = GradeRating.E
    elif high == 1 or med >= 2 or n_tools == 1:
        grade = GradeRating.D
    elif med == 1 or low >= 3:
        grade = GradeRating.C
    else:
        grade = GradeRating.B

    summary = _format_breakdown(crit, high, med, low, clean_text="0 bug/reliability defects")
    if failed_tools:
        tool_note = f"{n_tools} failed tool(s): {', '.join(failed_tools)}"
        summary = tool_note if not issues else f"{summary}; {tool_note}"
    return DimensionScore(
        dimension="reliability",
        grade=grade,
        issue_count=len(issues) + n_tools,
        critical_count=crit,
        high_count=high + n_tools,
        medium_count=med,
        low_count=low,
        summary=summary,
    )


def _score_maintainability(issues: Sequence[_NormalizedIssue]) -> DimensionScore:
    crit, high, med, low = _count_severities(issues)
    total = len(issues)
    if total == 0:
        grade = GradeRating.A
    elif crit >= 2 or total > 20:
        grade = GradeRating.F
    elif crit == 1 or high >= 2 or total > 10:
        grade = GradeRating.E
    elif high == 1 or total >= 6:
        grade = GradeRating.D
    elif total >= 3 or med >= 2:
        grade = GradeRating.C
    else:
        grade = GradeRating.B
    return DimensionScore(
        dimension="maintainability",
        grade=grade,
        issue_count=total,
        critical_count=crit,
        high_count=high,
        medium_count=med,
        low_count=low,
        summary=_format_breakdown(crit, high, med, low, clean_text="Clean complexity & structure"),
    )


def _score_duplication(
    dup_issues: Sequence[_NormalizedIssue],
    duplicated_lines: int,
    duplication_pct: float | None,
) -> DimensionScore:
    if duplicated_lines <= 0 and not dup_issues:
        grade = GradeRating.A
    elif duplication_pct is not None:
        if duplication_pct < 3.0:
            grade = GradeRating.A
        elif duplication_pct < 5.0:
            grade = GradeRating.B
        elif duplication_pct < 10.0:
            grade = GradeRating.C
        elif duplication_pct < 20.0:
            grade = GradeRating.D
        elif duplication_pct < 35.0:
            grade = GradeRating.E
        else:
            grade = GradeRating.F
    else:
        if duplicated_lines <= 15:
            grade = GradeRating.B
        elif duplicated_lines <= 35:
            grade = GradeRating.C
        elif duplicated_lines <= 75:
            grade = GradeRating.D
        elif duplicated_lines <= 150:
            grade = GradeRating.E
        else:
            grade = GradeRating.F

    if duplicated_lines <= 0 and not dup_issues:
        summary = "0 duplicated blocks"
    elif duplication_pct is not None:
        summary = f"{duplicated_lines} duplicated lines ({duplication_pct:.1f}%)"
    else:
        summary = f"{duplicated_lines} duplicated lines ({len(dup_issues)} block(s))"

    crit, high, med, low = _count_severities(dup_issues)
    return DimensionScore(
        dimension="duplication",
        grade=grade,
        issue_count=len(dup_issues),
        critical_count=crit,
        high_count=high,
        medium_count=med,
        low_count=low,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Public Compliance & Quality Gate Builders
# ---------------------------------------------------------------------------


def build_compliance_report(
    findings: Sequence[Finding | RankedFinding] = (),
    *,
    secret_detections: Sequence[SecretDetection] = (),
    sca_vulnerabilities: Sequence[DependencyVulnerability] = (),
    iac_detections: Sequence[IaCDetection] = (),
    code_health_detections: Sequence[CodeHealthDetection] = (),
) -> ComplianceReport:
    """Build an OWASP Top 10 2021, CWE, and SOC2 compliance report across all detections."""
    normalized, _ = _collect_normalized_issues(
        findings=findings,
        secret_detections=secret_detections,
        sca_vulnerabilities=sca_vulnerabilities,
        iac_detections=iac_detections,
        code_health_detections=code_health_detections,
    )
    return _build_compliance_from_normalized(normalized)


def _build_compliance_from_normalized(
    issues: Iterable[_NormalizedIssue],
) -> ComplianceReport:
    mappings = tuple(map_finding_compliance(item.finding, rule=item.rule) for item in issues)

    owasp_counts: dict[str, list[Severity]] = {cat: [] for cat in OWASP_TOP_10_2021}
    cwe_counts: dict[str, list[Severity]] = {}
    soc2_counts: dict[str, list[Severity]] = {ctrl: [] for ctrl in SOC2_CONTROL_TITLES}

    for mapping in mappings:
        for owasp in mapping.owasp_categories:
            owasp_counts.setdefault(owasp, []).append(mapping.severity)
        for cwe in mapping.cwe_ids:
            cwe_counts.setdefault(cwe, []).append(mapping.severity)
        for soc2 in mapping.soc2_controls:
            soc2_counts.setdefault(soc2, []).append(mapping.severity)

    owasp_summary = tuple(
        StandardControlSummary(
            control_id=cat.split("-", 1)[0],
            title=cat,
            finding_count=len(sevs),
            highest_severity=max(sevs) if sevs else None,
        )
        for cat, sevs in owasp_counts.items()
    )

    cwe_summary = tuple(
        sorted(
            (
                StandardControlSummary(
                    control_id=cwe,
                    title=CWE_TITLES.get(cwe, cwe),
                    finding_count=len(sevs),
                    highest_severity=max(sevs),
                    is_cwe_top_25=(cwe in CWE_TOP_25_IDS),
                )
                for cwe, sevs in cwe_counts.items()
                if sevs
            ),
            key=lambda s: (
                0 if s.is_cwe_top_25 else 1,
                -(int(s.highest_severity) if s.highest_severity else 0),
                -s.finding_count,
                s.control_id,
            ),
        )
    )

    soc2_summary = tuple(
        StandardControlSummary(
            control_id=ctrl,
            title=title,
            finding_count=len(soc2_counts[ctrl]),
            highest_severity=max(soc2_counts[ctrl]) if soc2_counts[ctrl] else None,
        )
        for ctrl, title in SOC2_CONTROL_TITLES.items()
    )

    return ComplianceReport(
        mappings=mappings,
        owasp_top_10=owasp_summary,
        cwe_summary=cwe_summary,
        soc2_controls=soc2_summary,
    )


def evaluate_quality_gate(
    findings: Sequence[Finding | RankedFinding] = (),
    *,
    policy: QualityGatePolicy | QualityGateSettings | None = None,
    secret_detections: Sequence[SecretDetection] = (),
    sca_vulnerabilities: Sequence[DependencyVulnerability] = (),
    iac_detections: Sequence[IaCDetection] = (),
    code_health_detections: Sequence[CodeHealthDetection] = (),
    duplicate_blocks: Sequence[DuplicateBlock] = (),
    quality_results: Sequence[ToolRunResult] = (),
    total_changed_lines: int | None = None,
) -> QualityGateEvaluation:
    """Evaluate all ``A``-``F`` dimensions, policy conditions, and compliance posture."""
    if policy is None:
        resolved_policy = QualityGatePolicy()
    elif isinstance(policy, QualityGatePolicy):
        resolved_policy = policy
    else:
        resolved_policy = QualityGatePolicy.from_settings(policy)

    issues, duplicated_lines = _collect_normalized_issues(
        findings=findings,
        secret_detections=secret_detections,
        sca_vulnerabilities=sca_vulnerabilities,
        iac_detections=iac_detections,
        code_health_detections=code_health_detections,
        duplicate_blocks=duplicate_blocks,
    )

    duplication_pct: float | None
    if total_changed_lines is not None and total_changed_lines > 0:
        duplication_pct = round(min(100.0, (duplicated_lines / total_changed_lines) * 100.0), 2)
    elif duplicated_lines == 0:
        duplication_pct = 0.0
    else:
        duplication_pct = None

    sec_issues: list[_NormalizedIssue] = []
    rel_issues: list[_NormalizedIssue] = []
    maint_issues: list[_NormalizedIssue] = []
    dup_issues: list[_NormalizedIssue] = []

    for iss in issues:
        cat = iss.finding.category.strip().lower()
        rule_id = iss.rule.rule_id if iss.rule is not None else ""
        if rule_id == "HLTH004":
            dup_issues.append(iss)
        elif cat == "security" or rule_id.startswith(("SEC", "SCA", "IAC")):
            sec_issues.append(iss)
        elif cat == "bug" or (cat == "performance" and iss.finding.severity >= Severity.high):
            rel_issues.append(iss)
        else:
            maint_issues.append(iss)

    # Exclude deterministic security scanner gates from reliability tool failures so they aren't counted in both dimensions
    _sec_gate_tools = {"secret_scanner", "sca_osv", "iac_scanner", "code_health"}
    failed_tools = tuple(
        r.tool
        for r in quality_results
        if r.status in _FAILED_TOOL_STATUSES and r.tool not in _sec_gate_tools
    )

    sec_score = _score_security(sec_issues)
    rel_score = _score_reliability(rel_issues, failed_tools)
    maint_score = _score_maintainability(maint_issues)
    dup_score = _score_duplication(dup_issues, duplicated_lines, duplication_pct)

    dimensions: dict[QualityDimension, DimensionScore] = {
        "security": sec_score,
        "reliability": rel_score,
        "maintainability": maint_score,
        "duplication": dup_score,
    }
    overall_grade = max(
        (sec_score.grade, rel_score.grade, maint_score.grade, dup_score.grade),
        key=int,
    )

    conditions = _evaluate_conditions(
        policy=resolved_policy,
        overall_grade=overall_grade,
        dimensions=dimensions,
        all_issues=issues,
        sec_issues=sec_issues,
        duplication_pct=duplication_pct,
        failed_tools=failed_tools,
    )

    compliance = _build_compliance_from_normalized(issues)
    all_findings = tuple(iss.finding for iss in issues)

    if not resolved_policy.enabled:
        return QualityGateEvaluation(
            passed=True,
            status="disabled",
            overall_grade=overall_grade,
            dimensions=dimensions,
            conditions=conditions,
            findings=all_findings,
            duplicated_lines=duplicated_lines,
            duplication_pct=duplication_pct,
            failed_tools=failed_tools,
            policy=resolved_policy,
            compliance=compliance,
        )

    gate_passed = all(cond.passed for cond in conditions)
    if gate_passed:
        status: Literal["passed", "failed", "advisory_failed", "disabled"] = "passed"
    elif resolved_policy.blocking:
        status = "failed"
    else:
        status = "advisory_failed"

    return QualityGateEvaluation(
        passed=gate_passed,
        status=status,
        overall_grade=overall_grade,
        dimensions=dimensions,
        conditions=conditions,
        findings=all_findings,
        duplicated_lines=duplicated_lines,
        duplication_pct=duplication_pct,
        failed_tools=failed_tools,
        policy=resolved_policy,
        compliance=compliance,
    )


def _evaluate_conditions(
    *,
    policy: QualityGatePolicy,
    overall_grade: GradeRating,
    dimensions: Mapping[QualityDimension, DimensionScore],
    all_issues: Sequence[_NormalizedIssue],
    sec_issues: Sequence[_NormalizedIssue],
    duplication_pct: float | None,
    failed_tools: Sequence[str],
) -> tuple[QualityGateConditionResult, ...]:
    results: list[QualityGateConditionResult] = []

    grade_checks: tuple[tuple[str, GradeRating, QualityGateGradeLetter], ...] = (
        ("overall_grade", overall_grade, policy.min_overall_grade),
        ("security_grade", dimensions["security"].grade, policy.min_security_grade),
        ("reliability_grade", dimensions["reliability"].grade, policy.min_reliability_grade),
        (
            "maintainability_grade",
            dimensions["maintainability"].grade,
            policy.min_maintainability_grade,
        ),
        ("duplication_grade", dimensions["duplication"].grade, policy.min_duplication_grade),
    )
    for metric_name, actual_grade, min_letter in grade_checks:
        req = GradeRating.from_letter(min_letter)
        ok = actual_grade.meets_minimum(req)
        results.append(
            QualityGateConditionResult(
                metric=metric_name,
                operator=">=",
                expected=req.letter,
                actual=actual_grade.letter,
                passed=ok,
                message=f"requires grade `{req.letter}` or better",
            )
        )

    crit_cnt, high_cnt, med_cnt, _ = _count_severities(all_issues)
    numeric_checks: list[tuple[str, int, int | None]] = [
        ("critical_findings", crit_cnt, policy.max_critical_findings),
        ("high_findings", high_cnt, policy.max_high_findings),
        ("medium_findings", med_cnt, policy.max_medium_findings),
        ("security_findings", len(sec_issues), policy.max_security_findings),
    ]
    for metric_name, actual_val, limit in numeric_checks:
        if limit is None:
            continue
        ok = actual_val <= limit
        results.append(
            QualityGateConditionResult(
                metric=metric_name,
                operator="<=",
                expected=str(limit),
                actual=str(actual_val),
                passed=ok,
                message=f"allows at most {limit}",
            )
        )

    if policy.max_duplication_pct is not None and duplication_pct is not None:
        ok = duplication_pct <= policy.max_duplication_pct
        results.append(
            QualityGateConditionResult(
                metric="duplication_pct",
                operator="<=",
                expected=f"{policy.max_duplication_pct:.1f}%",
                actual=f"{duplication_pct:.1f}%",
                passed=ok,
                message=f"allows at most {policy.max_duplication_pct:.1f}% duplicated lines",
            )
        )

    if policy.require_tools_pass:
        ok = len(failed_tools) == 0
        results.append(
            QualityGateConditionResult(
                metric="quality_tools",
                operator="==",
                expected="0 failed",
                actual=f"{len(failed_tools)} failed",
                passed=ok,
                message="requires all executed quality tools to pass",
            )
        )

    return tuple(results)


__all__ = [
    "CWE_TITLES",
    "CWE_TOP_25_IDS",
    "OWASP_TOP_10_2021",
    "SOC2_CONTROL_TITLES",
    "ComplianceMapping",
    "ComplianceReport",
    "DimensionScore",
    "GradeRating",
    "QualityDimension",
    "QualityGateConditionResult",
    "QualityGateEvaluation",
    "QualityGateGradeLetter",
    "QualityGatePolicy",
    "StandardControlSummary",
    "build_compliance_report",
    "evaluate_quality_gate",
    "lookup_security_rule",
    "map_finding_compliance",
]
