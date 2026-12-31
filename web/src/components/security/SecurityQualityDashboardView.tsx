import {
  CheckCircle2,
  ClipboardCopy,
  FileCheck2,
  FileCode2,
  PackageSearch,
  Search,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  FindingSeverity,
  QualityDimension,
  QualityGateGrade,
  RepositorySecurityPosture,
  SbomFormat,
  SbomGenerationResponse,
  ScannerKind,
  SecurityFindingItem,
} from "../../types/security";
import { Badge, Button, SurfaceCard, type BadgeTone } from "../ui/Primitives";

type SecurityTab = "findings" | "sbom" | "compliance";

const SAMPLE_REQUIREMENTS_TXT = `fastapi==0.115.6
httpx==0.28.1
pydantic==2.10.4
qdrant-client==1.12.2
`;

const SAMPLE_PACKAGE_LOCK = JSON.stringify(
  {
    name: "openrabbit-web",
    version: "2.4.0",
    lockfileVersion: 3,
    packages: {
      "": { name: "openrabbit-web", version: "2.4.0" },
      "node_modules/react": { version: "19.0.0" },
      "node_modules/lucide-react": { version: "0.475.0" },
    },
  },
  null,
  2,
);

const DEMO_POSTURES: Record<string, RepositorySecurityPosture> = {
  "Sohail-Shaikh-07/openrabbit": {
    repository: "Sohail-Shaikh-07/openrabbit",
    is_default: true,
    updated_by: "default",
    updated_at: "2026-12-31T08:00:00Z",
    scorecard: {
      passed: true,
      status: "passed",
      check_conclusion: "success",
      overall_grade: "A",
      duplicated_lines: 0,
      duplication_pct: 0,
      dimensions: {
        security: {
          dimension: "security",
          grade: "A",
          grade_index: 1,
          issue_count: 0,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 0,
          summary: "0 secrets, 0 CVEs, 0 IaC misconfigurations",
        },
        reliability: {
          dimension: "reliability",
          grade: "A",
          grade_index: 1,
          issue_count: 0,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 0,
          summary: "0 reliability defects, all quality tools passed",
        },
        maintainability: {
          dimension: "maintainability",
          grade: "A",
          grade_index: 1,
          issue_count: 1,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 1,
          summary: "1 low AST complexity finding",
        },
        duplication: {
          dimension: "duplication",
          grade: "A",
          grade_index: 1,
          issue_count: 0,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 0,
          summary: "0.0% duplicated lines",
        },
      },
      conditions: [
        {
          metric: "overall_grade",
          operator: ">=",
          expected: "C",
          actual: "A",
          passed: true,
          message: "requires grade C or better",
        },
        {
          metric: "security_grade",
          operator: ">=",
          expected: "B",
          actual: "A",
          passed: true,
          message: "requires grade B or better",
        },
        {
          metric: "critical_findings",
          operator: "<=",
          expected: "0",
          actual: "0",
          passed: true,
          message: "allows at most 0",
        },
      ],
      compliance: {
        compliant: true,
        owasp_violation_count: 0,
        cwe_top_25_violation_count: 0,
        soc2_impacted_controls: [],
        owasp_top_10: [
          { control_id: "A01:2021-Broken Access Control", title: "Broken Access Control", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "A02:2021-Cryptographic Failures", title: "Cryptographic Failures", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "A03:2021-Injection", title: "Injection", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "A05:2021-Security Misconfiguration", title: "Security Misconfiguration", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "A06:2021-Vulnerable and Outdated Components", title: "Vulnerable and Outdated Components", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "A07:2021-Identification and Authentication Failures", title: "Identification and Authentication Failures", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "A10:2021-Server-Side Request Forgery", title: "Server-Side Request Forgery", passed: true, finding_count: 0, highest_severity: null },
        ],
        cwe_summary: [],
        soc2_controls: [
          { control_id: "CC6.1", title: "Logical Access Security and Credential Protection", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "CC6.3", title: "Role-Based Access and Least-Privilege Authorization", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "CC6.6", title: "System Boundary and Network Ingress Protection", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "CC7.1", title: "Vulnerability, Configuration, and Integrity Detection", passed: true, finding_count: 0, highest_severity: null },
          { control_id: "CC8.1", title: "Change Management, Testing, and Software Quality", passed: true, finding_count: 0, highest_severity: null },
        ],
      },
    },
    markdown_report:
      "### OpenRabbit Quality Gate: **PASSED** - Overall Grade **`A`**\n\n- OWASP Top 10 2021: 10/10 categories clean\n- SOC2 Trust Services Criteria: all controls clean",
    scanner_counts: { secrets: 0, sca_osv: 0, iac: 0, code_health: 1, review: 0 },
    findings: [
      {
        finding_id: "hlth-cognitive",
        repository: "Sohail-Shaikh-07/openrabbit",
        scanner: "code_health",
        rule_id: "HLTH002",
        severity: "low",
        category: "architecture",
        file: "src/rag/code_graph.py",
        line: 214,
        title: "Elevated cognitive complexity in symbol resolver [HLTH002]",
        reason: "Nested branch depth increases maintenance cost.",
        suggestion: "Extract import-alias resolution helper.",
        cwe_ids: ["CWE-1121"],
        cwe_top_25_ids: [],
        is_cwe_top_25: false,
        owasp_categories: [],
        soc2_controls: ["CC8.1"],
      },
    ],
    dependencies_count: 4,
    dependencies: [
      { name: "fastapi", version: "0.115.6", ecosystem: "PyPI", source_file: "poetry.lock", scope: "runtime", purl: "pkg:pypi/fastapi@0.115.6" },
      { name: "httpx", version: "0.28.1", ecosystem: "PyPI", source_file: "poetry.lock", scope: "runtime", purl: "pkg:pypi/httpx@0.28.1" },
      { name: "pydantic", version: "2.10.4", ecosystem: "PyPI", source_file: "poetry.lock", scope: "runtime", purl: "pkg:pypi/pydantic@2.10.4" },
      { name: "qdrant-client", version: "1.12.2", ecosystem: "PyPI", source_file: "poetry.lock", scope: "runtime", purl: "pkg:pypi/qdrant-client@1.12.2" },
    ],
  },
  "Sohail-Shaikh-07/ml-copilot": {
    repository: "Sohail-Shaikh-07/ml-copilot",
    is_default: true,
    updated_by: "default",
    updated_at: "2026-12-31T08:00:00Z",
    scorecard: {
      passed: false,
      status: "failed",
      check_conclusion: "failure",
      overall_grade: "D",
      duplicated_lines: 18,
      duplication_pct: 5.63,
      dimensions: {
        security: {
          dimension: "security",
          grade: "D",
          grade_index: 4,
          issue_count: 3,
          critical_count: 1,
          high_count: 1,
          medium_count: 1,
          low_count: 0,
          summary: "1 redacted secret, 1 IaC root container, 1 OSV CVE",
        },
        reliability: {
          dimension: "reliability",
          grade: "A",
          grade_index: 1,
          issue_count: 0,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 0,
          summary: "0 reliability defects",
        },
        maintainability: {
          dimension: "maintainability",
          grade: "B",
          grade_index: 2,
          issue_count: 0,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 0,
          summary: "Maintainability within budget",
        },
        duplication: {
          dimension: "duplication",
          grade: "B",
          grade_index: 2,
          issue_count: 1,
          critical_count: 0,
          high_count: 0,
          medium_count: 0,
          low_count: 1,
          summary: "5.6% duplicated lines",
        },
      },
      conditions: [
        {
          metric: "overall_grade",
          operator: ">=",
          expected: "C",
          actual: "D",
          passed: false,
          message: "requires grade C or better",
        },
        {
          metric: "security_grade",
          operator: ">=",
          expected: "B",
          actual: "D",
          passed: false,
          message: "requires grade B or better",
        },
      ],
      compliance: {
        compliant: false,
        owasp_violation_count: 3,
        cwe_top_25_violation_count: 1,
        soc2_impacted_controls: ["CC6.1", "CC6.3", "CC7.1"],
        owasp_top_10: [
          { control_id: "A05:2021-Security Misconfiguration", title: "Security Misconfiguration", passed: false, finding_count: 1, highest_severity: "high" },
          { control_id: "A06:2021-Vulnerable and Outdated Components", title: "Vulnerable and Outdated Components", passed: false, finding_count: 1, highest_severity: "medium" },
          { control_id: "A07:2021-Identification and Authentication Failures", title: "Identification and Authentication Failures", passed: false, finding_count: 1, highest_severity: "critical" },
        ],
        cwe_summary: [
          { control_id: "CWE-798", title: "Use of Hard-coded Credentials", passed: false, finding_count: 1, highest_severity: "critical", is_cwe_top_25: true },
          { control_id: "CWE-250", title: "Execution with Unnecessary Privileges", passed: false, finding_count: 1, highest_severity: "high", is_cwe_top_25: false },
          { control_id: "CWE-1395", title: "Dependency on Vulnerable Third-Party Component", passed: false, finding_count: 1, highest_severity: "medium", is_cwe_top_25: false },
        ],
        soc2_controls: [
          { control_id: "CC6.1", title: "Logical Access Security and Credential Protection", passed: false, finding_count: 2, highest_severity: "critical" },
          { control_id: "CC6.3", title: "Role-Based Access and Least-Privilege Authorization", passed: false, finding_count: 1, highest_severity: "high" },
          { control_id: "CC7.1", title: "Vulnerability, Configuration, and Integrity Detection", passed: false, finding_count: 1, highest_severity: "medium" },
        ],
      },
    },
    markdown_report:
      "### OpenRabbit Quality Gate: **FAILED (Blocking)** - Overall Grade **`D`**\n\n- OWASP Top 10 2021: 7/10 categories clean (3 findings)\n- MITRE CWE: CWE-798 (Top 25), CWE-250, CWE-1395\n- SOC2 Impacted: CC6.1, CC6.3, CC7.1",
    scanner_counts: { secrets: 1, sca_osv: 1, iac: 1, code_health: 0, review: 0 },
    findings: [
      {
        finding_id: "sec-redacted-token",
        repository: "Sohail-Shaikh-07/ml-copilot",
        scanner: "secrets",
        rule_id: "SEC004",
        severity: "critical",
        category: "security",
        file: "scripts/deploy.py",
        line: 19,
        title: "Hardcoded AI provider credential detected (redacted) [SEC004]",
        reason: "Inline secret assignment committed to version control.",
        suggestion: "Rotate the credential immediately and load via environment variable.",
        cwe_ids: ["CWE-798"],
        cwe_top_25_ids: ["CWE-798"],
        is_cwe_top_25: true,
        owasp_categories: ["A07:2021-Identification and Authentication Failures"],
        soc2_controls: ["CC6.1", "CC6.7"],
      },
      {
        finding_id: "sec-dockerfile-root",
        repository: "Sohail-Shaikh-07/ml-copilot",
        scanner: "iac",
        rule_id: "IAC004",
        severity: "high",
        category: "security",
        file: "Dockerfile",
        line: 14,
        title: "Container final stage runs as root user [IAC004]",
        reason: "No non-root USER directive appears in the final runtime stage.",
        suggestion: "Add a dedicated non-root USER in the final runtime stage.",
        cwe_ids: ["CWE-250"],
        cwe_top_25_ids: [],
        is_cwe_top_25: false,
        owasp_categories: ["A05:2021-Security Misconfiguration"],
        soc2_controls: ["CC6.1", "CC6.3"],
      },
      {
        finding_id: "sca-urllib3-cve",
        repository: "Sohail-Shaikh-07/ml-copilot",
        scanner: "sca_osv",
        rule_id: "SCA002",
        severity: "medium",
        category: "security",
        file: "requirements.txt",
        line: 8,
        title: "Vulnerable dependency urllib3@2.0.5 (CVE-2023-45803) [SCA002]",
        reason: "Request body not stripped on HTTP redirect.",
        suggestion: "Upgrade urllib3 to 2.0.7 or newer.",
        cwe_ids: ["CWE-1395"],
        cwe_top_25_ids: [],
        is_cwe_top_25: false,
        owasp_categories: ["A06:2021-Vulnerable and Outdated Components"],
        soc2_controls: ["CC7.1"],
      },
    ],
    dependencies_count: 2,
    dependencies: [
      { name: "fastapi", version: "0.115.6", ecosystem: "PyPI", source_file: "requirements.txt", scope: "runtime", purl: "pkg:pypi/fastapi@0.115.6" },
      { name: "urllib3", version: "2.0.5", ecosystem: "PyPI", source_file: "requirements.txt", scope: "runtime", purl: "pkg:pypi/urllib3@2.0.5" },
    ],
  },
};

function gradeBadgeTone(grade: QualityGateGrade): BadgeTone {
  if (grade === "A" || grade === "B") {
    return "success";
  }
  if (grade === "C") {
    return "warning";
  }
  return "danger";
}

function severityBadgeTone(severity: FindingSeverity): BadgeTone {
  if (severity === "critical" || severity === "high") {
    return "danger";
  }
  if (severity === "medium") {
    return "warning";
  }
  return "neutral";
}

function scannerLabel(scanner: ScannerKind): string {
  switch (scanner) {
    case "secrets":
      return "Secrets (SEC)";
    case "sca_osv":
      return "Dependencies / OSV (SCA)";
    case "iac":
      return "IaC & Workflows (IAC)";
    case "code_health":
      return "AST Code Health (HLTH)";
    default:
      return "AI Security Review";
  }
}

function buildDemoSbom(
  format: SbomFormat,
  manifestFilename: string,
  manifestContent: string,
  projectName: string,
  projectVersion: string,
): SbomGenerationResponse {
  const components = [];
  if (manifestFilename.endsWith(".json")) {
    const parsed = JSON.parse(manifestContent) as {
      packages?: Record<string, { version?: string }>;
    };
    for (const [key, meta] of Object.entries(parsed.packages ?? {})) {
      if (!key.startsWith("node_modules/") || !meta.version) {
        continue;
      }
      const pkgName = key.replace(/^node_modules\//, "");
      components.push({
        name: pkgName,
        version: meta.version,
        ecosystem: "npm",
        source_file: manifestFilename,
        scope: "runtime",
        purl: `pkg:npm/${pkgName}@${meta.version}`,
      });
    }
  } else {
    for (const rawLine of manifestContent.split("\n")) {
      const line = rawLine.trim();
      if (!line || line.startsWith("#")) {
        continue;
      }
      const [namePart, verPart] = line.split("==");
      const name = (namePart ?? "").trim();
      const version = (verPart ?? "0.0.0").trim();
      if (name) {
        components.push({
          name,
          version,
          ecosystem: "PyPI",
          source_file: manifestFilename,
          scope: "runtime",
          purl: `pkg:pypi/${name.toLowerCase()}@${version}`,
        });
      }
    }
  }

  if (format === "cyclonedx") {
    return {
      format: "cyclonedx",
      spec_label: "CycloneDX 1.5",
      component_count: components.length,
      components,
      sbom: {
        bomFormat: "CycloneDX",
        specVersion: "1.5",
        version: 1,
        metadata: {
          component: { type: "application", name: projectName, version: projectVersion },
        },
        components: components.map((c) => ({
          type: "library",
          name: c.name,
          version: c.version,
          purl: c.purl,
        })),
      },
    };
  }
  return {
    format: "spdx",
    spec_label: "SPDX 2.3",
    component_count: components.length,
    components,
    sbom: {
      spdxVersion: "SPDX-2.3",
      dataLicense: "CC0-1.0",
      SPDXID: "SPDXRef-DOCUMENT",
      name: `${projectName}-${projectVersion}-sbom`,
      packages: components.map((c, idx) => ({
        SPDXID: `SPDXRef-Package-${idx + 1}-${c.name}`,
        name: c.name,
        versionInfo: c.version,
        externalRefs: [
          {
            referenceCategory: "PACKAGE-MANAGER",
            referenceType: "purl",
            referenceLocator: c.purl,
          },
        ],
      })),
    },
  };
}

export function SecurityQualityDashboardView() {
  const { demoMode } = useAuth();
  const [selectedRepo, setSelectedRepo] = useState<string>("Sohail-Shaikh-07/openrabbit");
  const [activeTab, setActiveTab] = useState<SecurityTab>("findings");
  const [posture, setPosture] = useState<RepositorySecurityPosture>(
    DEMO_POSTURES["Sohail-Shaikh-07/openrabbit"]!,
  );
  const [allFindings, setAllFindings] = useState<SecurityFindingItem[]>(() => [
    ...DEMO_POSTURES["Sohail-Shaikh-07/ml-copilot"]!.findings,
    ...DEMO_POSTURES["Sohail-Shaikh-07/openrabbit"]!.findings,
  ]);

  // Findings filters
  const [scannerFilter, setScannerFilter] = useState<"all" | ScannerKind>("all");
  const [severityFilter, setSeverityFilter] = useState<"all" | FindingSeverity>("all");
  const [repoScopeOnly, setRepoScopeOnly] = useState<boolean>(false);
  const [searchQuery, setSearchQuery] = useState<string>("");

  // SBOM state
  const [sbomFormat, setSbomFormat] = useState<SbomFormat>("cyclonedx");
  const [manifestFilename, setManifestFilename] = useState<string>("requirements.txt");
  const [manifestContent, setManifestContent] = useState<string>(SAMPLE_REQUIREMENTS_TXT);
  const [sbomResult, setSbomResult] = useState<SbomGenerationResponse>(() =>
    buildDemoSbom("cyclonedx", "requirements.txt", SAMPLE_REQUIREMENTS_TXT, "openrabbit", "2.4.0"),
  );
  const [banner, setBanner] = useState<string | null>(null);

  const loadPosture = useCallback(async () => {
    if (demoMode) {
      setPosture(
        DEMO_POSTURES[selectedRepo] ?? DEMO_POSTURES["Sohail-Shaikh-07/openrabbit"]!,
      );
      return;
    }
    const [owner, repo] = selectedRepo.split("/");
    try {
      const data = await apiRequest<RepositorySecurityPosture>(
        `/api/v1/security/posture/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}`,
      );
      setPosture(data);
    } catch {
      // keep demo posture offline
    }
    try {
      const listing = await apiRequest<{ items: SecurityFindingItem[] }>(
        "/api/v1/security/findings",
      );
      setAllFindings(listing.items);
    } catch {
      // keep demo findings offline
    }
  }, [demoMode, selectedRepo]);

  useEffect(() => {
    void loadPosture();
  }, [loadPosture]);

  const visibleFindings = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return allFindings.filter((item) => {
      if (repoScopeOnly && item.repository !== selectedRepo) {
        return false;
      }
      if (scannerFilter !== "all" && item.scanner !== scannerFilter) {
        return false;
      }
      if (severityFilter !== "all" && item.severity !== severityFilter) {
        return false;
      }
      if (q) {
        const hay = [
          item.repository,
          item.rule_id ?? "",
          item.title,
          item.file,
          ...item.cwe_ids,
          ...item.owasp_categories,
          ...item.soc2_controls,
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) {
          return false;
        }
      }
      return true;
    });
  }, [allFindings, repoScopeOnly, scannerFilter, searchQuery, selectedRepo, severityFilter]);

  const handleGenerateSbom = async (nextFormat = sbomFormat) => {
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<SbomGenerationResponse>("/api/v1/security/sbom", {
          method: "POST",
          body: JSON.stringify({
            format: nextFormat,
            repository: selectedRepo,
            project_name: selectedRepo.split("/")[1] ?? "openrabbit",
            project_version: "2.4.0",
            manifest_filename: manifestFilename,
            manifest_content: manifestContent,
          }),
        });
        setSbomResult(res);
        setBanner(`Generated ${res.spec_label} SBOM (${res.component_count} components).`);
        return;
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Failed to generate SBOM.");
        return;
      }
    }
    try {
      const res = buildDemoSbom(
        nextFormat,
        manifestFilename,
        manifestContent,
        selectedRepo.split("/")[1] ?? "openrabbit",
        "2.4.0",
      );
      setSbomResult(res);
      setBanner(`Generated ${res.spec_label} SBOM (${res.component_count} components).`);
    } catch {
      setBanner("Invalid manifest syntax. Check lockfile contents and retry.");
    }
  };

  const dimensionOrder: readonly QualityDimension[] = [
    "security",
    "reliability",
    "maintainability",
    "duplication",
  ];

  return (
    <div className="mx-auto max-w-7xl space-y-5">
      {banner ? (
        <div
          role="status"
          className="px-4 py-2.5 text-xs font-medium"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-accent-soft)",
            color: "var(--or-accent-hover)",
            border: "1px solid var(--or-border-strong)",
          }}
        >
          {banner}
        </div>
      ) : null}

      {/* Header + Repository Selector */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          {posture.scorecard.passed ? (
            <ShieldCheck size={18} style={{ color: "var(--or-status-ok)" }} />
          ) : (
            <ShieldAlert size={18} style={{ color: "var(--or-status-danger)" }} />
          )}
          <h2 className="text-base font-semibold">
            Quality Gate ({posture.repository})
          </h2>
          <Badge tone={posture.scorecard.passed ? "success" : "danger"}>
            {posture.scorecard.passed ? "Gate Passed" : "Gate Failed (Blocking)"}
          </Badge>
          <Badge tone={gradeBadgeTone(posture.scorecard.overall_grade)}>
            Overall Grade {posture.scorecard.overall_grade}
          </Badge>
        </div>

        <select
          aria-label="Inspect repository posture"
          value={selectedRepo}
          onChange={(ev) => setSelectedRepo(ev.target.value)}
          className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-bg-surface)",
            color: "var(--or-text-primary)",
            border: "1px solid var(--or-border-subtle)",
          }}
        >
          <option value="Sohail-Shaikh-07/openrabbit">Sohail-Shaikh-07/openrabbit</option>
          <option value="Sohail-Shaikh-07/ml-copilot">Sohail-Shaikh-07/ml-copilot</option>
        </select>
      </div>

      {/* A-F Dimension Scorecards */}
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {dimensionOrder.map((dimKey) => {
          const dim = posture.scorecard.dimensions[dimKey];
          return (
            <SurfaceCard key={dimKey} className="space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium capitalize" style={{ color: "var(--or-text-secondary)" }}>
                  {dim.dimension}
                </span>
                <Badge tone={gradeBadgeTone(dim.grade)}>Grade {dim.grade}</Badge>
              </div>
              <div className="text-2xl font-semibold or-tabular">
                {dim.issue_count} issue{dim.issue_count === 1 ? "" : "s"}
              </div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                {dim.summary}
              </div>
            </SurfaceCard>
          );
        })}
      </div>

      {/* Tabs */}
      <div role="tablist" aria-label="Security dashboard sections" className="flex flex-wrap gap-1.5">
        {(
          [
            { id: "findings", label: `Security & Health Findings (${visibleFindings.length})` },
            { id: "sbom", label: "SBOM Generator (CycloneDX 1.5 / SPDX 2.3)" },
            { id: "compliance", label: "Compliance Export (OWASP / CWE / SOC2)" },
          ] as const
        ).map((t) => {
          const active = activeTab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setActiveTab(t.id)}
              className="px-3 py-1.5 text-xs font-medium cursor-pointer or-tabular or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: active ? "var(--or-bg-elevated)" : "var(--or-bg-surface)",
                color: active ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                border: active
                  ? "1px solid var(--or-border-strong)"
                  : "1px solid var(--or-border-subtle)",
              }}
            >
              {t.label}
            </button>
          );
        })}
      </div>

      {/* Tab 1: Findings */}
      {activeTab === "findings" ? (
        <div className="space-y-3">
          <SurfaceCard className="p-3.5 flex flex-wrap items-center gap-2.5">
            <div className="relative flex-1 min-w-[200px] max-w-sm">
              <Search
                size={14}
                className="absolute left-3 top-1/2 -translate-y-1/2"
                style={{ color: "var(--or-text-muted)" }}
              />
              <input
                type="text"
                aria-label="Search security findings"
                value={searchQuery}
                onChange={(ev) => setSearchQuery(ev.target.value)}
                placeholder="Filter by rule (SEC004, IAC004), CWE, OWASP, or file..."
                className="w-full pl-8 pr-3 py-1.5 text-xs or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>

            <select
              aria-label="Filter by scanner"
              value={scannerFilter}
              onChange={(ev) => setScannerFilter(ev.target.value as "all" | ScannerKind)}
              className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="all">All Scanners</option>
              <option value="secrets">Secrets (SEC)</option>
              <option value="sca_osv">Dependencies / OSV (SCA)</option>
              <option value="iac">IaC & Workflows (IAC)</option>
              <option value="code_health">AST Code Health (HLTH)</option>
            </select>

            <select
              aria-label="Filter by severity"
              value={severityFilter}
              onChange={(ev) => setSeverityFilter(ev.target.value as "all" | FindingSeverity)}
              className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="all">All Severities</option>
              <option value="critical">Critical</option>
              <option value="high">High</option>
              <option value="medium">Medium</option>
              <option value="low">Low</option>
            </select>

            <button
              type="button"
              role="checkbox"
              aria-checked={repoScopeOnly}
              onClick={() => setRepoScopeOnly((prev) => !prev)}
              className="px-2.5 py-1.5 text-xs font-medium cursor-pointer or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: repoScopeOnly ? "var(--or-accent-soft)" : "var(--or-bg-canvas)",
                color: repoScopeOnly ? "var(--or-accent-hover)" : "var(--or-text-secondary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              Selected Repo Only
            </button>
          </SurfaceCard>

          <div className="space-y-2.5">
            {visibleFindings.map((item) => (
              <SurfaceCard key={`${item.repository}-${item.finding_id}`} className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone={severityBadgeTone(item.severity)}>
                      <span className="capitalize">{item.severity}</span>
                    </Badge>
                    {item.rule_id ? <Badge tone="accent">{item.rule_id}</Badge> : null}
                    <Badge tone="neutral">{scannerLabel(item.scanner)}</Badge>
                    <span className="text-xs or-mono" style={{ color: "var(--or-text-secondary)" }}>
                      {item.repository} | {item.file}:{item.line}
                    </span>
                  </div>
                  {item.is_cwe_top_25 ? (
                    <Badge tone="danger">MITRE CWE Top 25</Badge>
                  ) : null}
                </div>

                <div className="text-sm font-semibold">{item.title}</div>
                <div className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
                  {item.reason} {item.suggestion ? `Fix: ${item.suggestion}` : ""}
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  {item.cwe_ids.map((cwe) => (
                    <Badge key={cwe} tone="neutral">
                      {cwe}
                    </Badge>
                  ))}
                  {item.owasp_categories.map((owasp) => (
                    <Badge key={owasp} tone="warning">
                      {owasp}
                    </Badge>
                  ))}
                  {item.soc2_controls.map((soc2) => (
                    <Badge key={soc2} tone="accent">
                      SOC2 {soc2}
                    </Badge>
                  ))}
                </div>
              </SurfaceCard>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 2: SBOM Generator */}
      {activeTab === "sbom" ? (
        <div className="grid gap-4 lg:grid-cols-[1.15fr_1fr]">
          <SurfaceCard className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-sm font-semibold inline-flex items-center gap-1.5">
                <PackageSearch size={15} />
                Lockfile & Manifest Input
              </h3>
              <div className="flex items-center gap-1.5">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setManifestFilename("requirements.txt");
                    setManifestContent(SAMPLE_REQUIREMENTS_TXT);
                  }}
                >
                  Python requirements.txt
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setManifestFilename("package-lock.json");
                    setManifestContent(SAMPLE_PACKAGE_LOCK);
                  }}
                >
                  npm package-lock.json
                </Button>
              </div>
            </div>

            <div className="grid gap-2.5 sm:grid-cols-2 text-xs">
              <label className="space-y-1">
                <span style={{ color: "var(--or-text-secondary)" }}>SBOM Specification</span>
                <select
                  aria-label="SBOM format"
                  value={sbomFormat}
                  onChange={(ev) => {
                    const fmt = ev.target.value as SbomFormat;
                    setSbomFormat(fmt);
                    void handleGenerateSbom(fmt);
                  }}
                  className="w-full px-2.5 py-1.5 font-medium or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    color: "var(--or-text-primary)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <option value="cyclonedx">CycloneDX 1.5 JSON</option>
                  <option value="spdx">SPDX 2.3 JSON</option>
                </select>
              </label>

              <label className="space-y-1">
                <span style={{ color: "var(--or-text-secondary)" }}>Manifest Filename</span>
                <input
                  type="text"
                  aria-label="Manifest filename"
                  value={manifestFilename}
                  onChange={(ev) => setManifestFilename(ev.target.value)}
                  className="w-full px-2.5 py-1.5 or-mono or-focus-ring"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    color: "var(--or-text-primary)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                />
              </label>
            </div>

            <textarea
              aria-label="Manifest content"
              rows={11}
              value={manifestContent}
              onChange={(ev) => setManifestContent(ev.target.value)}
              className="w-full p-3 text-xs or-mono or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />

            <Button variant="primary" size="sm" onClick={() => void handleGenerateSbom()}>
              <FileCode2 size={13} />
              Generate SBOM
            </Button>
          </SurfaceCard>

          <SurfaceCard className="space-y-3">
            <div className="flex items-center justify-between">
              <div className="space-y-0.5">
                <h3 className="text-sm font-semibold">{sbomResult.spec_label} Output</h3>
                <div className="text-xs or-tabular" style={{ color: "var(--or-text-secondary)" }}>
                  {sbomResult.component_count} Package URL (PURL) component
                  {sbomResult.component_count === 1 ? "" : "s"}
                </div>
              </div>
              <Button
                variant="secondary"
                size="sm"
                onClick={() => {
                  void navigator.clipboard
                    ?.writeText(JSON.stringify(sbomResult.sbom, null, 2))
                    .catch(() => undefined);
                  setBanner(`Copied ${sbomResult.spec_label} JSON to clipboard.`);
                }}
              >
                <ClipboardCopy size={13} />
                Copy SBOM JSON
              </Button>
            </div>

            <div className="space-y-1 text-xs">
              {sbomResult.components.map((c) => (
                <div
                  key={c.purl}
                  className="flex items-center justify-between px-2.5 py-1.5 or-mono"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <span>{c.purl}</span>
                  <Badge tone="neutral">{c.ecosystem}</Badge>
                </div>
              ))}
            </div>

            <pre
              aria-label="Generated SBOM JSON"
              className="p-3 text-xs or-mono overflow-x-auto max-h-60"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              {JSON.stringify(sbomResult.sbom, null, 2)}
            </pre>
          </SurfaceCard>
        </div>
      ) : null}

      {/* Tab 3: Compliance Export */}
      {activeTab === "compliance" ? (
        <div className="grid gap-4 lg:grid-cols-2">
          <SurfaceCard className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold inline-flex items-center gap-1.5">
                <FileCheck2 size={15} />
                OWASP Top 10 2021 & AICPA SOC2 Posture
              </h3>
              <Badge tone={posture.scorecard.compliance.compliant ? "success" : "danger"}>
                {posture.scorecard.compliance.compliant ? "Compliant" : "Violations Detected"}
              </Badge>
            </div>

            <div className="space-y-1.5 text-xs">
              <div className="font-medium">OWASP Top 10 (2021)</div>
              {posture.scorecard.compliance.owasp_top_10.map((ctrl) => (
                <div
                  key={ctrl.control_id}
                  className="flex items-center justify-between px-2.5 py-1.5"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <span className="or-mono">{ctrl.control_id}</span>
                  <Badge tone={ctrl.passed ? "success" : "danger"}>
                    {ctrl.passed ? (
                      <>
                        <CheckCircle2 size={11} />
                        Clean
                      </>
                    ) : (
                      `${ctrl.finding_count} finding(s)`
                    )}
                  </Badge>
                </div>
              ))}
            </div>

            <div className="space-y-1.5 text-xs">
              <div className="font-medium">AICPA SOC2 Trust Services Criteria</div>
              {posture.scorecard.compliance.soc2_controls.map((ctrl) => (
                <div
                  key={ctrl.control_id}
                  className="flex items-center justify-between px-2.5 py-1.5"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-canvas)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <span>
                    <strong className="or-mono">{ctrl.control_id}</strong> - {ctrl.title}
                  </span>
                  <Badge tone={ctrl.passed ? "success" : "warning"}>
                    {ctrl.passed ? "Clean" : `Impacted (${ctrl.finding_count})`}
                  </Badge>
                </div>
              ))}
            </div>
          </SurfaceCard>

          <SurfaceCard className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Audit Report Export (Markdown / JSON)</h3>
              <div className="flex items-center gap-1.5">
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => {
                    void navigator.clipboard
                      ?.writeText(posture.markdown_report)
                      .catch(() => undefined);
                    setBanner(`Copied ${posture.repository} compliance Markdown report.`);
                  }}
                >
                  <ClipboardCopy size={13} />
                  Export Markdown Report
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    void navigator.clipboard
                      ?.writeText(JSON.stringify(posture.scorecard.compliance, null, 2))
                      .catch(() => undefined);
                    setBanner(`Copied ${posture.repository} compliance JSON payload.`);
                  }}
                >
                  Copy JSON
                </Button>
              </div>
            </div>

            <pre
              aria-label="Compliance Markdown export"
              className="p-3 text-xs or-mono whitespace-pre-wrap overflow-x-auto"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              {posture.markdown_report}
            </pre>
          </SurfaceCard>
        </div>
      ) : null}
    </div>
  );
}
