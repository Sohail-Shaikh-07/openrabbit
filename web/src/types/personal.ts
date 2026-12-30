export type PersonalToggleChoice = "repo_default" | "on" | "off";
export type PersonalCorrectnessChoice = "repo_default" | "automatic" | "manual" | "off";
export type PersonalCheckRunAgentsChoice =
  | "repo_default"
  | "automatic_with_files"
  | "always"
  | "manual"
  | "off";
export type PersonalDetectionModeChoice =
  | "repo_default"
  | "budget"
  | "balanced"
  | "precise"
  | "ultra";
export type PersonalMinSeverityChoice =
  | "repo_default"
  | "off"
  | "low"
  | "medium"
  | "high"
  | "critical";
export type MarkerStyleChoice = "full" | "short";
export type ConnectedAppProvider = "slack" | "jira" | "linear";

export interface PersonalAuthorOverridesRecord {
  correctness: PersonalCorrectnessChoice;
  check_run_agents: PersonalCheckRunAgentsChoice;
  detection_mode: PersonalDetectionModeChoice;
  min_comment_severity: PersonalMinSeverityChoice;
  review_draft_prs: PersonalToggleChoice;
  auto_merge_fix_prs: PersonalToggleChoice;
  summarize_prs_on_github: PersonalToggleChoice;
}

export interface PersonalPreferencesRecord {
  login: string;
  overrides: PersonalAuthorOverridesRecord;
  pr_summary_in_description: boolean;
  cost_limit_comments_enabled: boolean;
  slack_mentions_enabled: boolean;
  preferred_marker_style: MarkerStyleChoice;
  updated_at: string | null;
}

export interface SummaryMarkerVariant {
  start: string;
  end: string;
  template_snippet: string;
}

export interface SummaryMarkersBundle {
  full: SummaryMarkerVariant;
  short: SummaryMarkerVariant;
}

export interface PersonalMcpServerRecord {
  server_id: string;
  name: string;
  transport: string;
  url: string;
  auth_token_env: string | null;
  allowed_tools: string[];
  enabled: boolean;
  created_at: string;
}

export interface ConnectedAppRecord {
  provider: ConnectedAppProvider;
  external_handle: string;
  workspace_domain: string;
  linked_at: string;
}

export interface ActiveSessionRecord {
  session_id: string;
  user_id: string;
  user_agent: string;
  client_ip_masked: string;
  created_at: string;
  last_active_at: string;
  expires_at: string;
  is_current: boolean;
}
