export type ThemeMode = "dark" | "light";

export type PlatformRole = "owner" | "admin" | "reviewer" | "viewer";

export type NavSectionId =
  | "inbox"
  | "code-review"
  | "approvability"
  | "security"
  | "status"
  | "learnings"
  | "workspace"
  | "personal";

export interface PlatformUser {
  user_id: string;
  github_user_id: number | null;
  login: string;
  display_name: string;
  avatar_url: string;
  role: PlatformRole;
  disabled: boolean;
  created_at: string;
  last_login_at: string;
}

export interface AuthStatus {
  enabled: boolean;
  oauth_configured: boolean;
  bootstrap_token_configured: boolean;
}

export interface AuthPrincipal {
  user: PlatformUser;
  auth_method: "cookie" | "bearer_session" | "api_key";
  scopes: string[];
  session_id?: string;
  csrf_token?: string;
}

export type SseConnectionState =
  | "connecting"
  | "live"
  | "reconnecting"
  | "paused"
  | "offline";

export interface PlatformEvent {
  sequence: number;
  event_id: string;
  event_type: string;
  timestamp: string;
  repository: string | null;
  payload: Record<string, unknown>;
}

export interface NavItemSpec {
  id: NavSectionId;
  label: string;
  shortDescription: string;
  group: "primary" | "governance";
  parentId?: NavSectionId;
  badgeText?: string;
  badgeTone?: "accent" | "mixed" | "success" | "warning" | "neutral";
  shortcutHint?: string;
}
