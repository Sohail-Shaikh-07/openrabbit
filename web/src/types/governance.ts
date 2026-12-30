export type CorrectnessInvocation = "automatic" | "manual" | "off";
export type CheckRunAgentsInvocation =
  | "automatic_with_files"
  | "always"
  | "manual"
  | "off";
export type ApprovabilityInvocation =
  | "automatic_with_file"
  | "always"
  | "manual"
  | "off";
export type DetectionMode = "budget" | "balanced" | "precise" | "ultra";
export type MinCommentSeverity = "off" | "low" | "medium" | "high" | "critical";
export type ApprovabilityMode = "permissive" | "strict";
export type ApprovabilityConclusion = "neutral" | "failure";

export interface GovernedRepoFields {
  correctness_invocation: CorrectnessInvocation;
  check_run_agents_invocation: CheckRunAgentsInvocation;
  approvability_invocation: ApprovabilityInvocation;
  status_summaries_enabled: boolean;
  detection_mode: DetectionMode;
  min_comment_severity: MinCommentSeverity;
  max_automatic_reviews_per_pr: number | null;
  max_file_size_kb: number | null;
  review_draft_prs: boolean;
  auto_merge_fix_prs: boolean;
  summarize_prs_on_github: boolean;
  auto_assign_reviewer: boolean;
  skip_dependabot: boolean;
  review_cross_repo_prs: boolean;
  skip_authors: string[];
  skip_labels: string[];
  skip_target_branches: string[];
  always_review_labels: string[];
  release_ref_patterns: string[];
  approvability_min_blocking_severity: MinCommentSeverity;
  approvability_auto_rerun: boolean;
  approvability_conclusion: ApprovabilityConclusion;
  approvability_mode: ApprovabilityMode;
  approvability_preview: boolean;
  policy_repo: string | null;
}

export interface ManagedRepositoryRecord {
  full_name: string;
  default_branch: string;
  updated_at: string;
  policy_inheritance_cleared: boolean;
  effective: GovernedRepoFields;
  provenance: Record<string, string>;
}

export interface WorkspaceDefaultsRecord {
  policy_repo: string | null;
  policy_ref: string | null;
  correctness_invocation: CorrectnessInvocation;
  check_run_agents_invocation: CheckRunAgentsInvocation;
  approvability_invocation: ApprovabilityInvocation;
  status_summaries_enabled: boolean;
  detection_mode: DetectionMode;
  min_comment_severity: MinCommentSeverity;
  review_draft_prs: boolean;
  auto_merge_fix_prs: boolean;
  summarize_prs_on_github: boolean;
  auto_assign_reviewer: boolean;
  skip_dependabot: boolean;
  review_cross_repo_prs: boolean;
  approvability_min_blocking_severity: MinCommentSeverity;
  approvability_auto_rerun: boolean;
  approvability_conclusion: ApprovabilityConclusion;
  approvability_mode: ApprovabilityMode;
  approvability_preview: boolean;
}

export type BulkPatchDraft = Partial<GovernedRepoFields> & {
  clear_policy_inheritance?: boolean;
  inherit_workspace_policy_repo?: boolean;
};
