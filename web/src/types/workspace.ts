import type { PlatformRole, PlatformUser } from "./platform";

export type DigestCadence = "daily" | "weekly" | "biweekly" | "monthly";

export interface WorkspaceProfileRecord {
  workspace_name: string;
  timezone: string;
  reporting_boundary_weekday: number;
  reporting_boundary_hour: number;
  custom_agent_instructions: string;
  include_external_contributors: boolean;
}

export interface GitHubAppStatusRecord {
  registered: boolean;
  app_id?: number;
  slug?: string;
  html_url?: string;
  setup_path: string;
  manifest_path: string;
}

export interface ModelProviderRecord {
  provider: string;
  model_name: string;
  base_model: string;
  base_url: string | null;
  api_key_env: string;
  api_key_present: boolean;
}

export interface WorkspaceMcpServerRecord {
  name: string;
  transport: "stdio" | "streamable-http";
  url: string | null;
  command: string | null;
  allowed_tools: string[];
  timeout_seconds: number;
}

export interface ConnectorHealthRecord {
  name: string;
  enabled: boolean;
  available: boolean;
  source_kind: string;
  reason: string;
}

export interface WorkspaceConnectorsRecord {
  mcp: {
    enabled: boolean;
    servers: WorkspaceMcpServerRecord[];
    max_items: number;
    timeout_seconds: number;
  };
  web_search: {
    enabled: boolean;
    mcp_server: string | null;
    allow_private_code_queries: boolean;
    max_items: number;
  };
  jira: {
    enabled: boolean;
    base_url: string | null;
    token_env: string;
    write_enabled: boolean;
    token_present: boolean;
  };
  linear: {
    enabled: boolean;
    base_url: string | null;
    token_env: string;
    write_enabled: boolean;
    token_present: boolean;
  };
  health: ConnectorHealthRecord[];
}

export interface WorkspaceDigestsRecord {
  enabled: boolean;
  cadence: DigestCadence;
  day_of_week: number;
  hour_utc: number;
  slack_webhook_url_env: string;
  slack_webhook_present: boolean;
  discord_webhook_url_env: string;
  discord_webhook_present: boolean;
  include_dora: boolean;
  include_pr_velocity: boolean;
  include_executive_status: boolean;
}

export interface ScopedApiKeyRecord {
  key_id: string;
  user_id: string;
  name: string;
  key_prefix: string;
  scopes: string[];
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
}

export interface WorkspaceOverviewResponse {
  updated_at: string;
  profile: WorkspaceProfileRecord;
  github_app: GitHubAppStatusRecord;
  model: ModelProviderRecord;
  connectors: WorkspaceConnectorsRecord;
  digests: WorkspaceDigestsRecord;
  available_scopes: string[];
}

export type WorkspaceMemberRecord = PlatformUser & { role: PlatformRole };
