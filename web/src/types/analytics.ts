export type EffortMode = "all" | "shipped";
export type FocusCategory =
  | "feature"
  | "bugfix"
  | "security"
  | "refactor"
  | "testing"
  | "docs"
  | "infra";
export type DoraPerformanceTier =
  | "elite"
  | "high"
  | "medium"
  | "low"
  | "insufficient_data";
export type DigestCadenceKind = "daily" | "weekly" | "biweekly" | "monthly";
export type PrSizeBucket = "xs" | "s" | "m" | "l" | "xl";

export interface FocusBreakdownPayload {
  total_minutes: number;
  total_commits: number;
  dominant_category: FocusCategory | null;
  minutes_by_category: Record<FocusCategory, number>;
  commits_by_category: Record<FocusCategory, number>;
  percentage_by_category: Record<FocusCategory, number>;
}

export interface WorkstreamAreaPayload {
  area_id: string;
  name: string;
  commit_count: number;
  shipped_commit_count: number;
  pull_request_numbers: number[];
  contributors: string[];
  changed_files_count: number;
  additions: number;
  deletions: number;
  estimated_person_minutes: number;
  shipped_person_minutes: number;
  focus: FocusBreakdownPayload;
  highlights: string[];
  summary: string;
}

export interface ContributorStatsPayload {
  author_login: string;
  display_name?: string;
  commit_count: number;
  shipped_unit_count: number;
  merged_pr_count: number;
  additions: number;
  deletions: number;
  estimated_person_minutes: number;
  shipped_person_minutes: number;
  areas_touched: string[];
  dominant_focus: FocusCategory | null;
  productivity_score: number;
}

export interface ReleaseWindowPayload {
  release_ref: string;
  short_ref: string;
  ref_kind: "tag" | "branch" | "unknown";
  window_start: string | null;
  released_at: string | null;
  is_unreleased: boolean;
  commit_shas: string[];
  pull_request_numbers: number[];
  contributors: string[];
  estimated_person_minutes: number;
  focus: FocusBreakdownPayload;
  highlights: string[];
  summary: string;
}

export interface ExecutiveStatusPayload {
  repository: string;
  enabled: boolean;
  effort_mode: EffortMode;
  period_start: string;
  period_end: string;
  release_ref_patterns: string[];
  matched_release_refs: string[];
  executive_summary: string;
  total_commits: number;
  shipped_units: number;
  merged_pr_count: number;
  active_contributors: number;
  total_additions: number;
  total_deletions: number;
  estimated_person_minutes: number;
  tracked_person_minutes: number;
  shipped_person_minutes: number;
  focus: FocusBreakdownPayload;
  areas: WorkstreamAreaPayload[];
  contributors: ContributorStatsPayload[];
  release_windows: ReleaseWindowPayload[];
}

export interface DoraMetricsPayload {
  repository: string;
  deployment_source: string;
  total_deployments: number;
  successful_deployments: number;
  failed_deployments: number;
  deployments_per_day: number;
  deployments_per_week: number;
  deployment_frequency_tier: DoraPerformanceTier;
  lead_time_changes_count: number;
  lead_time_hours_median: number | null;
  lead_time_hours_p90: number | null;
  lead_time_tier: DoraPerformanceTier;
  change_failure_rate_pct: number | null;
  change_failure_rate_tier: DoraPerformanceTier;
  resolved_incidents_count: number;
  open_incidents_count: number;
  mttr_hours_mean: number | null;
  mttr_hours_median: number | null;
  mttr_tier: DoraPerformanceTier;
  overall_tier: DoraPerformanceTier;
}

export interface PrVelocityPayload {
  opened_prs: number;
  merged_prs: number;
  closed_unmerged_prs: number;
  reviews_per_day: number;
  time_to_first_review_hours_median: number | null;
  time_to_first_ai_review_minutes_median: number | null;
  merge_turnaround_hours_median: number | null;
  merge_turnaround_hours_p90: number | null;
  average_review_cycles: number;
  pr_size_distribution: Record<PrSizeBucket, number>;
  ai_findings_detected: number;
  ai_findings_fixed: number;
  ai_fix_resolution_rate_pct: number | null;
  auto_approved_prs: number;
  auto_approval_rate_pct: number | null;
}

export interface RepositoryAnalyticsResponse {
  repository: string;
  is_default: boolean;
  executive_status: ExecutiveStatusPayload;
  status_markdown: string;
  dora: DoraMetricsPayload;
  velocity: PrVelocityPayload;
}

export interface DigestPreviewResponse {
  repository: string;
  cadence: DigestCadenceKind;
  period_key: string;
  effort_mode: EffortMode;
  slack_payload: Record<string, unknown>;
  discord_payload: Record<string, unknown>;
  markdown: string;
}
