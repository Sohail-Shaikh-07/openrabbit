"""Code Security, Quality Gate Scorecards, SBOM, and Compliance Export API (OP-215).

Exposes `/api/v1/security` endpoints backed by :mod:`security_engine.quality_gates`,
:mod:`security_engine.sca_osv`, and :mod:`security_engine.secrets`:

* ``GET/PUT /api/v1/security/posture/{owner}/{repo}``: computes live ``A``-``F``
  Blocking Quality Gate scorecards across ``security``, ``reliability``,
  ``maintainability``, ``duplication``, and ``overall`` with secret redaction.
* ``GET /api/v1/security/findings``: returns filterable Secrets, SCA/OSV, IaC,
  and AST Code Health findings enriched with OWASP Top 10 2021, MITRE CWE
  (including CWE Top 25), and AICPA SOC2 mappings.
* ``POST /api/v1/security/sbom``: generates deterministic **CycloneDX 1.5** and
  **SPDX 2.3** JSON SBOMs from repository lockfiles/manifests with XXE and size
  guardrails.
* ``GET /api/v1/security/compliance/{owner}/{repo}``: exports canonical OWASP
  Top 10 2021, MITRE CWE, and SOC2 compliance reports in JSON and Markdown.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents.models import Finding, Severity
from api.v1.auth_routes import PlatformAuthRuntime
from api.v1.events import PlatformEventBus
from configs.schema import QualityGateGrade, parse_owner_repo
from configs.settings import Settings
from github_.inline_comments import normalize_repo_path
from security_engine.code_health import DuplicateBlock
from security_engine.quality_gates import (
    QualityGatePolicy,
    evaluate_quality_gate,
    map_finding_compliance,
)
from security_engine.sca_osv import (
    LockedDependency,
    ManifestFormat,
    OSVEcosystem,
    UnsafeManifestError,
    detect_manifest_format,
    generate_cyclonedx_sbom,
    generate_spdx_sbom,
    parse_dependency_manifest,
)
from security_engine.secrets import redact_secrets_in_text

ScannerKind = Literal["secrets", "sca_osv", "iac", "code_health", "review"]
FindingSeverity = Literal["critical", "high", "medium", "low"]
SbomFormat = Literal["cyclonedx", "spdx"]

_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
_RULE_PREFIX_TO_SCANNER: tuple[tuple[str, ScannerKind], ...] = (
    ("SEC", "secrets"),
    ("SCA", "sca_osv"),
    ("IAC", "iac"),
    ("HLTH", "code_health"),
)
_RULE_TAG_RE = re.compile(r"\[((?:SEC|SCA|IAC|HLTH)\d{3})\]", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_repo(raw: str) -> tuple[str, str]:
    owner, repo = parse_owner_repo(raw, field_name="repository")
    canonical = f"{owner}/{repo}"
    return canonical.lower(), canonical


def _infer_scanner(rule_id: str | None, explicit: ScannerKind | None) -> ScannerKind:
    if explicit is not None:
        return explicit
    if rule_id:
        upper = rule_id.upper()
        for prefix, kind in _RULE_PREFIX_TO_SCANNER:
            if upper.startswith(prefix):
                return kind
    return "review"


class SecurityPolicyInput(BaseModel):
    """Quality Gate thresholds configurable per repository."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    blocking: bool = True
    min_overall_grade: QualityGateGrade = "C"
    min_security_grade: QualityGateGrade = "B"
    min_reliability_grade: QualityGateGrade = "C"
    min_maintainability_grade: QualityGateGrade = "C"
    min_duplication_grade: QualityGateGrade = "C"
    max_critical_findings: int | None = Field(default=0, ge=0)
    max_high_findings: int | None = Field(default=0, ge=0)
    max_duplication_pct: float | None = Field(default=10.0, ge=0.0, le=100.0)
    require_tools_pass: bool = True

    def to_engine_policy(self) -> QualityGatePolicy:
        return QualityGatePolicy(
            enabled=self.enabled,
            blocking=self.blocking,
            min_overall_grade=self.min_overall_grade,
            min_security_grade=self.min_security_grade,
            min_reliability_grade=self.min_reliability_grade,
            min_maintainability_grade=self.min_maintainability_grade,
            min_duplication_grade=self.min_duplication_grade,
            max_critical_findings=self.max_critical_findings,
            max_high_findings=self.max_high_findings,
            max_duplication_pct=self.max_duplication_pct,
            require_tools_pass=self.require_tools_pass,
        )


class SecurityFindingInput(BaseModel):
    """One security, dependency, IaC, or AST code-health finding."""

    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(min_length=1, max_length=80)
    scanner: ScannerKind | None = None
    rule_id: str | None = Field(default=None, max_length=24)
    severity: FindingSeverity = "medium"
    category: str = Field(default="security", min_length=1, max_length=40)
    file: str = Field(min_length=1, max_length=400)
    line: int = Field(default=1, ge=0)
    title: str = Field(min_length=1, max_length=300)
    reason: str = Field(default="", max_length=4_000)
    suggestion: str = Field(default="", max_length=2_000)

    @field_validator("finding_id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _FINDING_ID_RE.match(value):
            raise ValueError("finding_id contains invalid characters")
        return value

    @field_validator("file")
    @classmethod
    def _validate_file(cls, value: str) -> str:
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("file must be a safe repository-relative path")
        return norm

    @field_validator("title", "reason", "suggestion")
    @classmethod
    def _redact_secrets(cls, value: str) -> str:
        return redact_secrets_in_text(value.strip()) if value else ""


class StoredDependencyInput(BaseModel):
    """Serializable dependency record for repository SBOM generation."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=100)
    ecosystem: OSVEcosystem = "PyPI"
    source_file: str = Field(default="requirements.txt", min_length=1, max_length=300)
    manifest_format: ManifestFormat = "requirements.txt"
    scope: Literal["runtime", "dev"] = "runtime"

    @field_validator("source_file")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("source_file must be a safe repository-relative path")
        return norm

    def to_locked_dependency(self) -> LockedDependency:
        return LockedDependency(
            name=self.name,
            version=self.version,
            raw_version=self.version,
            ecosystem=self.ecosystem,
            source_file=self.source_file,
            manifest_format=self.manifest_format,
            scope=self.scope,
        )


class UpsertSecurityPostureRequest(BaseModel):
    """Update a repository's Quality Gate scorecard, findings, and dependencies."""

    model_config = ConfigDict(extra="forbid")

    policy: SecurityPolicyInput = Field(default_factory=SecurityPolicyInput)
    findings: list[SecurityFindingInput] = Field(default_factory=list, max_length=400)
    duplicated_lines: int = Field(default=0, ge=0, le=500_000)
    total_changed_lines: int = Field(default=500, ge=1, le=5_000_000)
    dependencies: list[StoredDependencyInput] = Field(default_factory=list, max_length=2_000)

    @field_validator("findings")
    @classmethod
    def _unique_ids(cls, values: list[SecurityFindingInput]) -> list[SecurityFindingInput]:
        seen: set[str] = set()
        for item in values:
            if item.finding_id in seen:
                raise ValueError(f"duplicate finding_id '{item.finding_id}'")
            seen.add(item.finding_id)
        return values


class GenerateSbomRequest(BaseModel):
    """Generate a CycloneDX 1.5 or SPDX 2.3 JSON SBOM."""

    model_config = ConfigDict(extra="forbid")

    format: SbomFormat = "cyclonedx"
    repository: str = "Sohail-Shaikh-07/openrabbit"
    project_name: str = Field(default="openrabbit", min_length=1, max_length=120)
    project_version: str = Field(default="2.4.0", min_length=1, max_length=60)
    manifest_filename: str | None = Field(default=None, max_length=300)
    manifest_content: str | None = Field(default=None, max_length=1_000_000)
    deterministic: bool = True

    @field_validator("repository")
    @classmethod
    def _validate_repository(cls, value: str) -> str:
        _, canonical = _normalize_repo(value)
        return canonical

    @field_validator("manifest_filename")
    @classmethod
    def _validate_manifest_filename(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        norm = normalize_repo_path(value)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise ValueError("manifest_filename must be a safe repository-relative path")
        return norm


def _default_posture_payload(repository: str) -> UpsertSecurityPostureRequest:
    """Provide realistic baseline findings & dependencies when a repo has no saved snapshot yet."""
    if repository.lower().endswith("/ml-copilot"):
        return UpsertSecurityPostureRequest(
            policy=SecurityPolicyInput(),
            duplicated_lines=18,
            total_changed_lines=320,
            findings=[
                SecurityFindingInput(
                    finding_id="sec-dockerfile-root",
                    scanner="iac",
                    rule_id="IAC004",
                    severity="high",
                    category="security",
                    file="Dockerfile",
                    line=14,
                    title="Container final stage runs as root user [IAC004]",
                    reason="No non-root USER directive appears in the final runtime stage.",
                    suggestion="Add a dedicated non-root USER in the final runtime stage.",
                ),
                SecurityFindingInput(
                    finding_id="sca-urllib3-cve",
                    scanner="sca_osv",
                    rule_id="SCA002",
                    severity="medium",
                    category="security",
                    file="requirements.txt",
                    line=8,
                    title="Vulnerable dependency urllib3@2.0.5 (CVE-2023-45803) [SCA002]",
                    reason="Request body not stripped on HTTP redirect.",
                    suggestion="Upgrade urllib3 to 2.0.7 or newer.",
                ),
            ],
            dependencies=[
                StoredDependencyInput(
                    name="fastapi",
                    version="0.115.6",
                    ecosystem="PyPI",
                    source_file="requirements.txt",
                ),
                StoredDependencyInput(
                    name="urllib3",
                    version="2.0.5",
                    ecosystem="PyPI",
                    source_file="requirements.txt",
                ),
            ],
        )

    return UpsertSecurityPostureRequest(
        policy=SecurityPolicyInput(),
        duplicated_lines=0,
        total_changed_lines=640,
        findings=[
            SecurityFindingInput(
                finding_id="hlth-cognitive",
                scanner="code_health",
                rule_id="HLTH002",
                severity="low",
                category="architecture",
                file="src/rag/code_graph.py",
                line=214,
                title="Elevated cognitive complexity in symbol resolver [HLTH002]",
                reason="Nested branch depth increases maintenance cost.",
                suggestion="Extract import-alias resolution helper.",
            ),
        ],
        dependencies=[
            StoredDependencyInput(
                name="fastapi",
                version="0.115.6",
                ecosystem="PyPI",
                source_file="poetry.lock",
                manifest_format="poetry.lock",
            ),
            StoredDependencyInput(
                name="httpx",
                version="0.28.1",
                ecosystem="PyPI",
                source_file="poetry.lock",
                manifest_format="poetry.lock",
            ),
            StoredDependencyInput(
                name="pydantic",
                version="2.10.4",
                ecosystem="PyPI",
                source_file="poetry.lock",
                manifest_format="poetry.lock",
            ),
            StoredDependencyInput(
                name="qdrant-client",
                version="1.12.2",
                ecosystem="PyPI",
                source_file="poetry.lock",
                manifest_format="poetry.lock",
            ),
        ],
    )


def _to_core_finding(item: SecurityFindingInput) -> tuple[Finding, str | None, ScannerKind]:
    tag_match = _RULE_TAG_RE.search(item.title)
    rule_id = (
        item.rule_id.strip().upper()
        if item.rule_id and item.rule_id.strip()
        else (tag_match.group(1).upper() if tag_match else None)
    )
    title_with_tag = (
        item.title
        if (not rule_id or f"[{rule_id}]" in item.title.upper())
        else f"{item.title} [{rule_id}]"
    )
    scanner = _infer_scanner(rule_id, item.scanner)
    finding = Finding(
        severity=Severity[item.severity],
        category=item.category.strip().lower(),
        file=item.file,
        line=item.line,
        confidence=0.95,
        title=title_with_tag,
        reason=item.reason or item.title,
        suggestion=item.suggestion,
    )
    return finding, rule_id, scanner


def _evaluate_posture_payload(
    repository: str,
    payload: UpsertSecurityPostureRequest,
    *,
    is_default: bool,
    updated_by: str,
    updated_at: str | None,
) -> dict[str, Any]:
    core_findings: list[Finding] = []
    enriched_findings: list[dict[str, Any]] = []
    scanner_counts: dict[str, int] = {
        "secrets": 0,
        "sca_osv": 0,
        "iac": 0,
        "code_health": 0,
        "review": 0,
    }

    for raw in payload.findings:
        core, rule_id, scanner = _to_core_finding(raw)
        core_findings.append(core)
        scanner_counts[scanner] += 1
        comp = map_finding_compliance(core)
        enriched_findings.append(
            {
                "finding_id": raw.finding_id,
                "repository": repository,
                "scanner": scanner,
                "rule_id": comp.rule_id or rule_id,
                "severity": raw.severity,
                "category": core.category,
                "file": raw.file,
                "line": raw.line,
                "title": core.title,
                "reason": core.reason,
                "suggestion": core.suggestion,
                "cwe_ids": list(comp.cwe_ids),
                "cwe_top_25_ids": list(comp.cwe_top_25_ids),
                "is_cwe_top_25": bool(comp.cwe_top_25_ids),
                "owasp_categories": list(comp.owasp_categories),
                "soc2_controls": list(comp.soc2_controls),
            }
        )

    dup_blocks: tuple[DuplicateBlock, ...] = ()
    if payload.duplicated_lines > 0:
        dup_blocks = (
            DuplicateBlock(
                file="src/module_a.py",
                start_line=1,
                end_line=payload.duplicated_lines,
                other_file="src/module_b.py",
                other_start_line=1,
                other_end_line=payload.duplicated_lines,
                token_count=payload.duplicated_lines * 6,
            ),
        )

    evaluation = evaluate_quality_gate(
        core_findings,
        policy=payload.policy.to_engine_policy(),
        duplicate_blocks=dup_blocks,
        total_changed_lines=payload.total_changed_lines,
    )
    enriched_findings.sort(
        key=lambda f: (-Severity[f["severity"]].value, f["file"], int(f["line"]))
    )

    return {
        "repository": repository,
        "is_default": is_default,
        "updated_by": updated_by,
        "updated_at": updated_at,
        "policy": payload.policy.model_dump(),
        "scorecard": evaluation.as_dict(),
        "markdown_report": evaluation.to_markdown(),
        "scanner_counts": scanner_counts,
        "findings": enriched_findings,
        "dependencies_count": len(payload.dependencies),
        "dependencies": [d.to_locked_dependency().as_dict() for d in payload.dependencies],
    }


class SecurityDashboardStore:
    """SQLite persistence for repository Security & Quality Gate scorecards."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS security_postures (
                    repo_key TEXT PRIMARY KEY,
                    repository TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """)

    def _load_or_default(
        self,
        repository: str,
    ) -> tuple[str, UpsertSecurityPostureRequest, bool, str, str | None]:
        repo_key, canonical = _normalize_repo(repository)
        with contextlib.closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT repository, payload_json, updated_by, updated_at
                FROM security_postures WHERE repo_key = ?
                """,
                (repo_key,),
            ).fetchone()
        if row is not None:
            parsed = UpsertSecurityPostureRequest.model_validate(
                json.loads(str(row["payload_json"]))
            )
            return (
                str(row["repository"]),
                parsed,
                False,
                str(row["updated_by"]),
                str(row["updated_at"]),
            )
        return canonical, _default_posture_payload(canonical), True, "default", None

    def get_posture(self, repository: str) -> dict[str, Any]:
        canonical, payload, is_default, updated_by, updated_at = self._load_or_default(repository)
        return _evaluate_posture_payload(
            canonical,
            payload,
            is_default=is_default,
            updated_by=updated_by,
            updated_at=updated_at,
        )

    def upsert_posture(
        self,
        repository: str,
        payload: UpsertSecurityPostureRequest,
        *,
        actor: str,
    ) -> dict[str, Any]:
        repo_key, canonical = _normalize_repo(repository)
        now_iso = _utc_now_iso()
        actor_clean = actor.strip() or "operator"
        serialized = json.dumps(payload.model_dump())
        with contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO security_postures (
                        repo_key, repository, payload_json, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(repo_key) DO UPDATE SET
                        repository = excluded.repository,
                        payload_json = excluded.payload_json,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (repo_key, canonical, serialized, actor_clean, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return _evaluate_posture_payload(
            canonical,
            payload,
            is_default=False,
            updated_by=actor_clean,
            updated_at=now_iso,
        )

    def list_findings(
        self,
        *,
        repository: str | None = None,
        scanner: ScannerKind | None = None,
        severity: FindingSeverity | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT repository FROM security_postures ORDER BY repository ASC"
            ).fetchall()

        known_repos = {str(r["repository"]) for r in rows}
        known_repos.update(
            {
                "Sohail-Shaikh-07/openrabbit",
                "Sohail-Shaikh-07/ml-copilot",
            }
        )
        if repository and repository.strip():
            _, target_canonical = _normalize_repo(repository)
            target_repos = [target_canonical]
        else:
            target_repos = sorted(known_repos)

        all_findings: list[dict[str, Any]] = []
        for repo_name in target_repos:
            posture = self.get_posture(repo_name)
            all_findings.extend(posture["findings"])

        q = search.strip().lower() if (search and search.strip()) else None
        filtered: list[dict[str, Any]] = []
        for item in all_findings:
            if scanner and item["scanner"] != scanner:
                continue
            if severity and item["severity"] != severity:
                continue
            if q:
                haystack = " ".join(
                    [
                        str(item["repository"]),
                        str(item["rule_id"] or ""),
                        str(item["title"]),
                        str(item["file"]),
                        " ".join(item["cwe_ids"]),
                        " ".join(item["owasp_categories"]),
                        " ".join(item["soc2_controls"]),
                    ]
                ).lower()
                if q not in haystack:
                    continue
            filtered.append(item)

        filtered.sort(key=lambda f: (-Severity[f["severity"]].value, f["repository"], f["file"]))
        return {
            "total": len(filtered),
            "repositories": sorted(known_repos),
            "items": filtered,
        }

    def generate_sbom(self, payload: GenerateSbomRequest) -> dict[str, Any]:
        if payload.manifest_content is not None and payload.manifest_content.strip():
            filename = payload.manifest_filename or "requirements.txt"
            if detect_manifest_format(filename) is None:
                raise ValueError(
                    f"Unsupported manifest filename '{filename}'. Expected poetry.lock, "
                    "uv.lock, requirements.txt, package-lock.json, pnpm-lock.yaml, "
                    "yarn.lock, go.sum, go.mod, Cargo.lock, or pom.xml."
                )
            deps = parse_dependency_manifest(filename, payload.manifest_content)
        else:
            _, stored, _, _, _ = self._load_or_default(payload.repository)
            deps = [d.to_locked_dependency() for d in stored.dependencies]

        ts = "2026-12-31T00:00:00Z" if payload.deterministic else None
        if payload.format == "cyclonedx":
            doc = generate_cyclonedx_sbom(
                deps,
                project_name=payload.project_name,
                project_version=payload.project_version,
                timestamp=ts,
                deterministic=payload.deterministic,
            )
            spec_label = "CycloneDX 1.5"
        else:
            doc = generate_spdx_sbom(
                deps,
                project_name=payload.project_name,
                project_version=payload.project_version,
                timestamp=ts,
                deterministic=payload.deterministic,
            )
            spec_label = "SPDX 2.3"

        return {
            "format": payload.format,
            "spec_label": spec_label,
            "component_count": len(deps),
            "components": [d.as_dict() for d in deps],
            "sbom": doc,
        }


class LazySecurityStoreHolder:
    """Defers SQLite file creation until an `/api/v1/security` route is invoked."""

    def __init__(
        self,
        settings: Settings,
        store: SecurityDashboardStore | None = None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def store(self) -> SecurityDashboardStore:
        if self._store is None:
            db_path = (
                self._settings.resolved_platform_auth_db_path().parent / "security_dashboard.db"
            )
            self._store = SecurityDashboardStore(db_path)
        return self._store


def build_security_router(
    runtime: PlatformAuthRuntime,
    holder: LazySecurityStoreHolder,
    *,
    event_bus: PlatformEventBus | None = None,
) -> APIRouter:
    """Create the `/api/v1/security` Security, Quality Gates, SBOM & Compliance router."""
    router = APIRouter(prefix="/api/v1/security", tags=["security"])
    require_read = runtime.require_scope("security:read")
    require_write = runtime.require_scope("reviews:write")

    @router.get("/posture/{owner}/{repo}")
    async def get_repository_security_posture(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return holder.store.get_posture(canonical)

    @router.put("/posture/{owner}/{repo}")
    async def put_repository_security_posture(
        owner: str,
        repo: str,
        payload: UpsertSecurityPostureRequest,
        request: Request,
    ) -> dict[str, Any]:
        principal = require_write(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        posture = holder.store.upsert_posture(
            canonical,
            payload,
            actor=principal.user.login,
        )
        if event_bus is not None:
            event_bus.publish(
                "security.posture_updated",
                {
                    "overall_grade": posture["scorecard"]["overall_grade"],
                    "passed": posture["scorecard"]["passed"],
                    "findings_count": len(posture["findings"]),
                },
                repository=canonical,
            )
        return posture

    @router.get("/findings")
    async def list_security_findings(
        request: Request,
        repository: str | None = None,
        scanner: ScannerKind | None = None,
        severity: FindingSeverity | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            return holder.store.list_findings(
                repository=repository,
                scanner=scanner,
                severity=severity,
                search=search,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.post("/sbom")
    async def post_generate_sbom(
        payload: GenerateSbomRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            return holder.store.generate_sbom(payload)
        except (UnsafeManifestError, ValueError, yaml.YAMLError, ET.ParseError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    @router.get("/compliance/{owner}/{repo}")
    async def get_repository_compliance_report(
        owner: str,
        repo: str,
        request: Request,
    ) -> dict[str, Any]:
        require_read(request)
        try:
            _, canonical = _normalize_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        posture = holder.store.get_posture(canonical)
        return {
            "repository": canonical,
            "overall_grade": posture["scorecard"]["overall_grade"],
            "passed": posture["scorecard"]["passed"],
            "compliance": posture["scorecard"]["compliance"],
            "markdown": posture["markdown_report"],
        }

    return router
