export type ApprovabilityVerdictKind =
  | "approve"
  | "would_approve"
  | "needs_human_approval"
  | "skipped";

export type ApprovabilityMode = "permissive" | "strict";
export type ApprovabilityConclusion = "neutral" | "failure";
export type ApprovabilityMinSeverity =
  | "low"
  | "medium"
  | "high"
  | "critical"
  | "off";

export interface ApprovabilityPolicySummary {
  source_path: string;
  source_namespace: "openrabbit" | "macroscope" | "settings";
  enabled: boolean;
  mode: ApprovabilityMode;
  preview: boolean;
  conclusion: ApprovabilityConclusion;
  min_blocking_severity: ApprovabilityMinSeverity;
  auto_rerun: boolean;
  always_approve: string[];
  only_approve: string[];
  never_approve: string[];
  max_changed_lines: number | null;
  max_changed_files: number | null;
  require_tests_for_code_changes: boolean | null;
  skip_authors: string[];
  skip_labels: string[];
  always_review_labels: string[];
  target_branches: string[];
  skip_target_branches: string[];
  review_drafts: boolean;
  instructions: string;
  explicit_fields: string[];
  warnings: string[];
}

export interface ApprovabilityPolicyDocument {
  repository: string;
  is_default: boolean;
  markdown: string;
  policy: ApprovabilityPolicySummary;
  updated_by: string;
  updated_at: string | null;
}

export interface ApprovabilityValidationResult {
  valid: boolean;
  error: string | null;
  policy: ApprovabilityPolicySummary | null;
  warnings: string[];
}

export interface SimulatedChangedFile {
  filename: string;
  status: "added" | "modified" | "removed" | "renamed";
  additions: number;
  deletions: number;
}

export interface SimulatedDecision {
  verdict: ApprovabilityVerdictKind;
  should_submit_github_approval: boolean;
  eligible_once_threads_resolved: boolean;
  custom_guidelines_verified: boolean;
  mode: ApprovabilityMode;
  preview: boolean;
  reasons: string[];
  blocking_reasons: string[];
  blocking_findings_count: number;
  unresolved_threads: number;
  check_run: {
    name: string;
    conclusion: "success" | "neutral" | "failure" | "skipped";
    title: string;
    summary: string;
  };
}

export interface ApprovabilityLedgerEntry {
  entry_id: number;
  repository: string;
  pr_number: number;
  title: string;
  head_sha: string;
  author_login: string;
  verdict: ApprovabilityVerdictKind;
  mode: ApprovabilityMode;
  preview: boolean;
  conclusion: "success" | "neutral" | "failure" | "skipped";
  submission_status:
    | "approved"
    | "already_approved"
    | "preview_only"
    | "not_eligible"
    | "simulated";
  eligible_once_threads_resolved: boolean;
  blocking_findings_count: number;
  unresolved_threads: number;
  confidence_score: number;
  reasons: string[];
  evaluated_by: string;
  evaluated_at: string;
}

export interface ApprovabilityLedgerResponse {
  total: number;
  summary: {
    total: number;
    approve: number;
    would_approve: number;
    needs_human_approval: number;
    skipped: number;
    eligible_once_threads_resolved: number;
  };
  repositories: string[];
  entries: ApprovabilityLedgerEntry[];
}
