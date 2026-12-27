"""Shared models and compliance metadata for OpenRabbit's deterministic security engine.

Designed with rule taxonomy and compliance standard mappings inspired by
SonarQube ``SecurityStandards`` (CWE, OWASP Top 10 2021, SOC2 Trust Services
Criteria) and CodeAnt AI / Macroscope deterministic PR security checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agents.models import Finding, Severity
from quality.models import ToolDiagnostic


@dataclass(frozen=True)
class SecurityRuleMetadata:
    """Immutable specification and compliance mapping for one deterministic rule."""

    rule_id: str
    slug: str
    title: str
    severity: Severity
    cwe_ids: tuple[str, ...] = ()
    owasp_categories: tuple[str, ...] = ()
    soc2_controls: tuple[str, ...] = ()
    remediation: str = ""

    def format_compliance_tags(self) -> str:
        """Render a concise compliance badge summary for review comments and Check Runs."""
        parts: list[str] = []
        if self.cwe_ids:
            parts.append(", ".join(self.cwe_ids))
        if self.owasp_categories:
            parts.append(", ".join(self.owasp_categories))
        if self.soc2_controls:
            parts.append("SOC2 " + ", ".join(self.soc2_controls))
        return " | ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "slug": self.slug,
            "title": self.title,
            "severity": self.severity.name,
            "cwe_ids": list(self.cwe_ids),
            "owasp_categories": list(self.owasp_categories),
            "soc2_controls": list(self.soc2_controls),
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class SecretDetection:
    """One deterministic secret or credential leak detected in changed source text.

    Raw secret material is intentionally never stored on this object; only a
    masked ``redacted_value`` and a non-reversible 16-hex SHA-256 ``fingerprint``
    are retained for display and cross-commit deduplication.
    """

    rule: SecurityRuleMetadata
    file: str
    line: int
    column: int
    end_column: int
    redacted_value: str
    entropy: float
    confidence: float
    fingerprint: str
    variable_name: str = ""

    def to_finding(self) -> Finding:
        """Convert this detection into an OpenRabbit review :class:`~agents.models.Finding`."""
        compliance = self.rule.format_compliance_tags()
        location_target = (
            f"variable `{self.variable_name}` (`{self.redacted_value}`)"
            if self.variable_name
            else f"`{self.redacted_value}`"
        )
        reason_parts = [
            f"Detected hardcoded {self.rule.title.lower()} in {location_target} "
            f"(Shannon entropy {self.entropy:.2f} bits/char)."
        ]
        if compliance:
            reason_parts.append(f"Compliance: {compliance}.")
        return Finding(
            severity=self.rule.severity,
            category="security",
            file=self.file,
            line=self.line,
            confidence=self.confidence,
            title=f"{self.rule.title} [{self.rule.rule_id}]",
            reason=" ".join(reason_parts),
            suggestion=self.rule.remediation,
            fix="",
        )

    def to_tool_diagnostic(self) -> ToolDiagnostic:
        """Convert this detection into a :class:`~quality.models.ToolDiagnostic`."""
        compliance = self.rule.format_compliance_tags()
        suffix = f" ({compliance})" if compliance else ""
        return ToolDiagnostic(
            severity=self.rule.severity.name,
            message=f"{self.rule.title}: {self.redacted_value}{suffix}",
            file=self.file,
            line=self.line,
            column=self.column,
            code=self.rule.rule_id,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule.rule_id,
            "slug": self.rule.slug,
            "title": self.rule.title,
            "severity": self.rule.severity.name,
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "end_column": self.end_column,
            "redacted_value": self.redacted_value,
            "entropy": round(self.entropy, 3),
            "confidence": round(self.confidence, 3),
            "fingerprint": self.fingerprint,
            "variable_name": self.variable_name,
            "cwe_ids": list(self.rule.cwe_ids),
            "owasp_categories": list(self.rule.owasp_categories),
            "soc2_controls": list(self.rule.soc2_controls),
            "remediation": self.rule.remediation,
        }


__all__ = [
    "SecretDetection",
    "SecurityRuleMetadata",
]
