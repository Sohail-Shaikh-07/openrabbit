export type QualityGateGrade = "A" | "B" | "C" | "D" | "E" | "F";
export type QualityDimension =
  | "security"
  | "reliability"
  | "maintainability"
  | "duplication";
export type ScannerKind =
  | "secrets"
  | "sca_osv"
  | "iac"
  | "code_health"
  | "review";
export type FindingSeverity = "critical" | "high" | "medium" | "low";
export type SbomFormat = "cyclonedx" | "spdx";

export interface DimensionScorecard {
  dimension: QualityDimension;
  grade: QualityGateGrade;
  grade_index: number;
  issue_count: number;
  critical_count: number;
  high_count: number;
  medium_count: number;
  low_count: number;
  summary: string;
}

export interface QualityGateCondition {
  metric: string;
  operator: string;
  expected: string;
  actual: string;
  passed: boolean;
  message: string;
}

export interface StandardControlSummary {
  control_id: string;
  title: string;
  passed: boolean;
  finding_count: number;
  highest_severity: FindingSeverity | null;
  is_cwe_top_25?: boolean;
}

export interface ComplianceReportPayload {
  compliant: boolean;
  owasp_violation_count: number;
  cwe_top_25_violation_count: number;
  soc2_impacted_controls: string[];
  owasp_top_10: StandardControlSummary[];
  cwe_summary: StandardControlSummary[];
  soc2_controls: StandardControlSummary[];
}

export interface SecurityFindingItem {
  finding_id: string;
  repository: string;
  scanner: ScannerKind;
  rule_id: string | null;
  severity: FindingSeverity;
  category: string;
  file: string;
  line: number;
  title: string;
  reason: string;
  suggestion: string;
  cwe_ids: string[];
  cwe_top_25_ids: string[];
  is_cwe_top_25: boolean;
  owasp_categories: string[];
  soc2_controls: string[];
}

export interface SbomComponent {
  name: string;
  version: string;
  ecosystem: string;
  source_file: string;
  scope: string;
  purl: string;
}

export interface RepositorySecurityPosture {
  repository: string;
  is_default: boolean;
  updated_by: string;
  updated_at: string | null;
  scorecard: {
    passed: boolean;
    status: "passed" | "failed" | "advisory_failed" | "disabled";
    check_conclusion: "success" | "failure" | "neutral";
    overall_grade: QualityGateGrade;
    duplicated_lines: number;
    duplication_pct: number | null;
    dimensions: Record<QualityDimension, DimensionScorecard>;
    conditions: QualityGateCondition[];
    compliance: ComplianceReportPayload;
  };
  markdown_report: string;
  scanner_counts: Record<ScannerKind, number>;
  findings: SecurityFindingItem[];
  dependencies_count: number;
  dependencies: SbomComponent[];
}

export interface SbomGenerationResponse {
  format: SbomFormat;
  spec_label: string;
  component_count: number;
  components: SbomComponent[];
  sbom: Record<string, unknown>;
}
