export type InboxPrState = "open" | "draft" | "merged" | "closed";
export type InboxCiState = "passing" | "pending" | "failing";
export type QualityGateGrade = "A" | "B" | "C" | "D" | "E" | "F";
export type InboxApprovabilityVerdict =
  | "approved"
  | "would_approve"
  | "needs_human"
  | "blocked"
  | "pending";
export type InboxReviewStatus = "queued" | "in_progress" | "reviewed";
export type TriageBucket =
  | "needs_review"
  | "blocked_or_failing"
  | "ready_to_merge"
  | "waiting_on_author_or_stack"
  | "drafts_and_merged";

export type StackReadiness =
  | "standalone"
  | "ready_in_stack"
  | "blocked_by_parent"
  | "parent_draft"
  | "parent_merged_retarget_needed"
  | "cycle_detected";

export interface InboxStackMeta {
  is_stacked: boolean;
  readiness: StackReadiness;
  position_in_chain: number;
  chain_depth: number;
  root_pr_number: number;
  parent_pr_number: number | null;
  child_numbers: number[];
  blocking_ancestors: number[];
  markdown?: string;
  mermaid?: string | null;
}

export interface InboxFindingsBreakdown {
  critical: number;
  high: number;
  medium: number;
  low: number;
  total: number;
}

export interface InboxPullRequestItem {
  repository: string;
  pr_number: number;
  title: string;
  author_login: string;
  state: InboxPrState;
  head_ref: string;
  head_sha: string;
  base_ref: string;
  default_branch: string;
  html_url: string;
  additions: number;
  deletions: number;
  changed_files_count: number;
  labels: string[];
  quality_gate_grade: QualityGateGrade;
  quality_gate_passed: boolean;
  confidence_score: number;
  effort_score: number;
  approvability_verdict: InboxApprovabilityVerdict;
  findings: InboxFindingsBreakdown;
  unresolved_threads: number;
  ci_state: InboxCiState;
  review_status: InboxReviewStatus;
  detection_mode: "budget" | "balanced" | "precise" | "ultra";
  triage_bucket: TriageBucket;
  stack: InboxStackMeta;
  created_at: string;
  updated_at: string;
  detail?: Record<string, unknown>;
}

export interface InboxStackGroup {
  group_id: string;
  repository: string;
  root_pr_number: number;
  trunk_branch: string;
  is_stacked: boolean;
  chain_depth: number;
  prs: InboxPullRequestItem[];
}

export interface InboxQueryResponse {
  total: number;
  bucket_counts: Record<string, number>;
  repositories: string[];
  items: InboxPullRequestItem[];
  stack_groups: InboxStackGroup[];
}
