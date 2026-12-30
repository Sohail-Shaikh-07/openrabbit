import {
  Check,
  Copy,
  Laptop,
  Link2,
  Plus,
  RotateCcw,
  Save,
  Server,
  ShieldCheck,
  Trash2,
  Unlink,
} from "lucide-react";
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  ActiveSessionRecord,
  ConnectedAppProvider,
  ConnectedAppRecord,
  MarkerStyleChoice,
  PersonalAuthorOverridesRecord,
  PersonalCheckRunAgentsChoice,
  PersonalCorrectnessChoice,
  PersonalDetectionModeChoice,
  PersonalMcpServerRecord,
  PersonalMinSeverityChoice,
  PersonalPreferencesRecord,
  PersonalToggleChoice,
  SummaryMarkersBundle,
} from "../../types/personal";
import { Badge, Button, SurfaceCard, ToggleSwitch } from "../ui/Primitives";

const DEFAULT_OVERRIDES: PersonalAuthorOverridesRecord = {
  correctness: "repo_default",
  check_run_agents: "repo_default",
  detection_mode: "repo_default",
  min_comment_severity: "repo_default",
  review_draft_prs: "repo_default",
  auto_merge_fix_prs: "repo_default",
  summarize_prs_on_github: "repo_default",
};

const DEFAULT_MARKERS: SummaryMarkersBundle = {
  full: {
    start: "<!-- OpenRabbit's pull request summary starts here -->",
    end: "<!-- OpenRabbit's pull request summary ends here -->",
    template_snippet:
      "## Summary\n\n<!-- OpenRabbit's pull request summary starts here -->\n_(OpenRabbit will automatically populate and update this section.)_\n<!-- OpenRabbit's pull request summary ends here -->\n",
  },
  short: {
    start: "<!-- openrabbit:summary:start -->",
    end: "<!-- openrabbit:summary:end -->",
    template_snippet:
      "## Summary\n\n<!-- openrabbit:summary:start -->\n<!-- openrabbit:summary:end -->\n",
  },
};

const PREVIEW_SESSIONS: ActiveSessionRecord[] = [
  {
    session_id: "sess-current-1",
    user_id: "local-preview-owner",
    user_agent: "Chrome 134 on Windows 11 (Workstation)",
    client_ip_masked: "local",
    created_at: "2026-12-30T18:00:00Z",
    last_active_at: "2026-12-31T01:45:00Z",
    expires_at: "2027-01-06T18:00:00Z",
    is_current: true,
  },
  {
    session_id: "sess-other-2",
    user_id: "local-preview-owner",
    user_agent: "Safari 18 on macOS 15 (MacBook Pro)",
    client_ip_masked: "203.0.113.xxx",
    created_at: "2026-12-28T10:20:00Z",
    last_active_at: "2026-12-29T21:10:00Z",
    expires_at: "2027-01-04T10:20:00Z",
    is_current: false,
  },
];

const PREVIEW_MCP_SERVERS: PersonalMcpServerRecord[] = [
  {
    server_id: "mcp-personal-1",
    name: "notion-personal-notes",
    transport: "streamable-http",
    url: "https://mcp.notion.com/mcp",
    auth_token_env: "PERSONAL_NOTION_MCP_TOKEN",
    allowed_tools: ["notion-search", "notion-fetch"],
    enabled: true,
    created_at: "2026-12-30T12:00:00Z",
  },
];

const CONNECTED_APP_LABELS: Record<
  ConnectedAppProvider,
  { title: string; placeholder: string; domainPlaceholder: string; desc: string }
> = {
  slack: {
    title: "Slack",
    placeholder: "@sohail or U012ABCDEF",
    domainPlaceholder: "openrabbit.slack.com",
    desc: "Link your Slack member handle to receive @mentions on PR digests and review threads.",
  },
  jira: {
    title: "Jira",
    placeholder: "engineer@company.example",
    domainPlaceholder: "company.atlassian.net",
    desc: "Link your personal Jira identity for Ticket Compliance attribution on your authored PRs.",
  },
  linear: {
    title: "Linear",
    placeholder: "@sohail",
    domainPlaceholder: "linear.app/openrabbit",
    desc: "Link your Linear handle to correlate linked issues and personal cycle velocity.",
  },
};

export function PersonalSettingsView() {
  const { principal, demoMode } = useAuth();
  const [prefs, setPrefs] = useState<PersonalPreferencesRecord>(() => ({
    login: principal?.user.login ?? "operator",
    overrides: { ...DEFAULT_OVERRIDES },
    pr_summary_in_description: true,
    cost_limit_comments_enabled: true,
    slack_mentions_enabled: false,
    preferred_marker_style: "full",
    updated_at: null,
  }));
  const [markers, setMarkers] = useState<SummaryMarkersBundle>(DEFAULT_MARKERS);
  const [mcpServers, setMcpServers] =
    useState<PersonalMcpServerRecord[]>(PREVIEW_MCP_SERVERS);
  const [connectedApps, setConnectedApps] = useState<
    Record<ConnectedAppProvider, ConnectedAppRecord | null>
  >({
    slack: {
      provider: "slack",
      external_handle: "@sohail-shaikh",
      workspace_domain: "openrabbit.slack.com",
      linked_at: "2026-12-30T09:00:00Z",
    },
    jira: null,
    linear: null,
  });
  const [sessions, setSessions] = useState<ActiveSessionRecord[]>(PREVIEW_SESSIONS);

  // Add Personal MCP form state
  const [mcpName, setMcpName] = useState("");
  const [mcpUrl, setMcpUrl] = useState("");
  const [mcpTokenEnv, setMcpTokenEnv] = useState("");
  const [mcpTools, setMcpTools] = useState("");

  // Connected app link inputs
  const [appHandles, setAppHandles] = useState<Record<ConnectedAppProvider, string>>({
    slack: "",
    jira: "",
    linear: "",
  });
  const [appDomains, setAppDomains] = useState<Record<ConnectedAppProvider, string>>({
    slack: "",
    jira: "",
    linear: "",
  });

  const [copiedMarker, setCopiedMarker] = useState<boolean>(false);
  const [saving, setSaving] = useState<boolean>(false);
  const [banner, setBanner] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  const loadPersonalSettings = useCallback(async () => {
    if (demoMode) {
      return;
    }
    try {
      const [personalData, sessionsData] = await Promise.all([
        apiRequest<{
          preferences: PersonalPreferencesRecord;
          summary_markers: SummaryMarkersBundle;
          mcp_servers: PersonalMcpServerRecord[];
          connected_apps: Record<ConnectedAppProvider, ConnectedAppRecord | null>;
        }>("/api/v1/personal/settings"),
        apiRequest<{ sessions: ActiveSessionRecord[] }>("/api/v1/auth/sessions"),
      ]);
      setPrefs(personalData.preferences);
      setMarkers(personalData.summary_markers);
      setMcpServers(personalData.mcp_servers);
      setConnectedApps(personalData.connected_apps);
      setSessions(sessionsData.sessions);
    } catch {
      // preserve local preview defaults if backend unreachable
    }
  }, [demoMode]);

  useEffect(() => {
    void loadPersonalSettings();
  }, [loadPersonalSettings]);

  const setOverrideField = <K extends keyof PersonalAuthorOverridesRecord>(
    key: K,
    value: PersonalAuthorOverridesRecord[K],
  ) => {
    setBanner(null);
    setPrefs((prev) => ({
      ...prev,
      overrides: {
        ...prev.overrides,
        [key]: value,
      },
    }));
  };

  const handleResetOverrides = () => {
    setBanner(null);
    setPrefs((prev) => ({
      ...prev,
      overrides: { ...DEFAULT_OVERRIDES },
    }));
  };

  const handleSavePreferences = async () => {
    setSaving(true);
    setBanner(null);
    try {
      if (!demoMode) {
        const res = await apiRequest<{ preferences: PersonalPreferencesRecord }>(
          "/api/v1/personal/settings",
          {
            method: "PATCH",
            body: JSON.stringify({
              ...prefs.overrides,
              pr_summary_in_description: prefs.pr_summary_in_description,
              cost_limit_comments_enabled: prefs.cost_limit_comments_enabled,
              slack_mentions_enabled: prefs.slack_mentions_enabled,
              preferred_marker_style: prefs.preferred_marker_style,
            }),
          },
        );
        setPrefs(res.preferences);
      } else {
        setPrefs((prev) => ({ ...prev, updated_at: new Date().toISOString() }));
      }
      setBanner({
        tone: "ok",
        text: "Saved personal PR author overrides and summary preferences.",
      });
    } catch (err) {
      setBanner({
        tone: "err",
        text:
          err instanceof ApiHttpError ? err.detail : "Failed to save personal settings.",
      });
    } finally {
      setSaving(false);
    }
  };

  const activeMarkerVariant = markers[prefs.preferred_marker_style];

  const handleCopyMarkers = async () => {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(activeMarkerVariant.template_snippet);
      }
    } catch {
      // clipboard permission blocked in headless environments
    }
    setCopiedMarker(true);
    window.setTimeout(() => setCopiedMarker(false), 2000);
  };

  const handleAddMcpServer = async (ev: FormEvent) => {
    ev.preventDefault();
    setBanner(null);
    const nameTrim = mcpName.trim();
    const urlTrim = mcpUrl.trim();
    if (!nameTrim || !urlTrim) {
      setBanner({ tone: "err", text: "Provide both a server name and an HTTPS URL." });
      return;
    }
    if (!urlTrim.startsWith("https://")) {
      setBanner({
        tone: "err",
        text: "Personal MCP URL must use https://.",
      });
      return;
    }
    if (mcpTokenEnv.trim() && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(mcpTokenEnv.trim())) {
      setBanner({
        tone: "err",
        text: "Auth token env must be an environment variable name (never a raw token).",
      });
      return;
    }
    const parsedTools = mcpTools
      .split(",")
      .map((t) => t.trim())
      .filter(Boolean);

    if (!demoMode) {
      try {
        const res = await apiRequest<{ mcp_server: PersonalMcpServerRecord }>(
          "/api/v1/personal/mcp-servers",
          {
            method: "POST",
            body: JSON.stringify({
              name: nameTrim,
              url: urlTrim,
              auth_token_env: mcpTokenEnv.trim() || null,
              allowed_tools: parsedTools,
              enabled: true,
            }),
          },
        );
        setMcpServers((prev) => [...prev, res.mcp_server]);
      } catch (err) {
        setBanner({
          tone: "err",
          text:
            err instanceof ApiHttpError
              ? err.detail
              : "Failed to register Personal MCP server.",
        });
        return;
      }
    } else {
      setMcpServers((prev) => [
        ...prev,
        {
          server_id: `mcp-${Date.now()}`,
          name: nameTrim,
          transport: "streamable-http",
          url: urlTrim,
          auth_token_env: mcpTokenEnv.trim() || null,
          allowed_tools: parsedTools,
          enabled: true,
          created_at: new Date().toISOString(),
        },
      ]);
    }

    setMcpName("");
    setMcpUrl("");
    setMcpTokenEnv("");
    setMcpTools("");
    setBanner({
      tone: "ok",
      text: `Registered personal MCP server '${nameTrim}'.`,
    });
  };

  const handleToggleMcpServer = async (serverId: string, nextEnabled: boolean) => {
    if (!demoMode) {
      try {
        const res = await apiRequest<{ mcp_server: PersonalMcpServerRecord }>(
          `/api/v1/personal/mcp-servers/${encodeURIComponent(serverId)}`,
          {
            method: "PATCH",
            body: JSON.stringify({ enabled: nextEnabled }),
          },
        );
        setMcpServers((prev) =>
          prev.map((s) => (s.server_id === serverId ? res.mcp_server : s)),
        );
        return;
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to update MCP server.",
        });
        return;
      }
    }
    setMcpServers((prev) =>
      prev.map((s) => (s.server_id === serverId ? { ...s, enabled: nextEnabled } : s)),
    );
  };

  const handleDeleteMcpServer = async (serverId: string) => {
    if (!demoMode) {
      try {
        await apiRequest(`/api/v1/personal/mcp-servers/${encodeURIComponent(serverId)}`, {
          method: "DELETE",
        });
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to remove MCP server.",
        });
        return;
      }
    }
    setMcpServers((prev) => prev.filter((s) => s.server_id !== serverId));
  };

  const handleLinkApp = async (provider: ConnectedAppProvider) => {
    const handle = appHandles[provider].trim();
    const domain = appDomains[provider].trim();
    if (!handle) {
      return;
    }
    setBanner(null);
    if (!demoMode) {
      try {
        const res = await apiRequest<{ connected_app: ConnectedAppRecord }>(
          `/api/v1/personal/connected-apps/${provider}`,
          {
            method: "PUT",
            body: JSON.stringify({
              external_handle: handle,
              workspace_domain: domain,
            }),
          },
        );
        setConnectedApps((prev) => ({ ...prev, [provider]: res.connected_app }));
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : `Failed to link ${provider}.`,
        });
        return;
      }
    } else {
      setConnectedApps((prev) => ({
        ...prev,
        [provider]: {
          provider,
          external_handle: handle,
          workspace_domain: domain,
          linked_at: new Date().toISOString(),
        },
      }));
    }
    setAppHandles((prev) => ({ ...prev, [provider]: "" }));
    setAppDomains((prev) => ({ ...prev, [provider]: "" }));
    setBanner({
      tone: "ok",
      text: `Linked personal ${CONNECTED_APP_LABELS[provider].title} identity (${handle}).`,
    });
  };

  const handleUnlinkApp = async (provider: ConnectedAppProvider) => {
    if (!demoMode) {
      try {
        await apiRequest(`/api/v1/personal/connected-apps/${provider}`, {
          method: "DELETE",
        });
      } catch (err) {
        setBanner({
          tone: "err",
          text:
            err instanceof ApiHttpError ? err.detail : `Failed to unlink ${provider}.`,
        });
        return;
      }
    }
    setConnectedApps((prev) => ({ ...prev, [provider]: null }));
  };

  const handleRevokeSession = async (sessionId: string) => {
    if (!demoMode) {
      try {
        await apiRequest(`/api/v1/auth/sessions/${encodeURIComponent(sessionId)}`, {
          method: "DELETE",
        });
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to revoke session.",
        });
        return;
      }
    }
    setSessions((prev) => prev.filter((s) => s.session_id !== sessionId));
  };

  const handleRevokeOtherSessions = async () => {
    if (!demoMode) {
      try {
        await apiRequest("/api/v1/auth/sessions/revoke-others", { method: "POST" });
      } catch (err) {
        setBanner({
          tone: "err",
          text:
            err instanceof ApiHttpError ? err.detail : "Failed to revoke other sessions.",
        });
        return;
      }
    }
    setSessions((prev) => prev.filter((s) => s.is_current));
    setBanner({ tone: "ok", text: "Revoked all other browser and device sessions." });
  };

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      {banner ? (
        <div
          role="status"
          className="px-4 py-2.5 text-xs font-medium"
          style={{
            borderRadius: "8px",
            backgroundColor:
              banner.tone === "ok"
                ? "var(--or-status-ok-soft)"
                : "var(--or-status-danger-soft)",
            color:
              banner.tone === "ok" ? "var(--or-status-ok)" : "var(--or-status-danger)",
            border: `1px solid ${
              banner.tone === "ok"
                ? "rgba(16, 185, 129, 0.35)"
                : "rgba(239, 68, 68, 0.35)"
            }`,
          }}
        >
          {banner.text}
        </div>
      ) : null}

      {/* Card 1: Personal PR Author Overrides */}
      <SurfaceCard className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              <h2 className="text-base font-semibold m-0">
                Pull Request Author Overrides
              </h2>
              <Badge tone="accent">@{prefs.login}</Badge>
            </div>
            <p className="text-xs m-0" style={{ color: "var(--or-text-secondary)" }}>
              Customize how OpenRabbit reviews pull requests <strong>you author</strong>.{" "}
              <code>Repo default</code> inherits each repository&apos;s setting;{" "}
              <code>Skip PRs by Author</code> rules on a repository take precedence.
            </p>
          </div>

          <div className="flex items-center gap-2">
            <Button variant="ghost" size="sm" onClick={handleResetOverrides}>
              <RotateCcw size={13} />
              Reset to Repo Defaults
            </Button>
            <Button
              variant="primary"
              size="sm"
              disabled={saving}
              onClick={() => void handleSavePreferences()}
            >
              <Save size={13} />
              {saving ? "Saving..." : "Save Personal Settings"}
            </Button>
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
          <div>
            <label
              htmlFor="personal-correctness"
              className="block text-xs font-medium mb-1"
            >
              Correctness Reviews on My PRs
            </label>
            <select
              id="personal-correctness"
              aria-label="Correctness Reviews on My PRs"
              value={prefs.overrides.correctness}
              onChange={(ev) =>
                setOverrideField(
                  "correctness",
                  ev.target.value as PersonalCorrectnessChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="automatic">Always on (Automatic)</option>
              <option value="manual">Manual invocation only</option>
              <option value="off">Always off</option>
            </select>
          </div>

          <div>
            <label htmlFor="personal-cra" className="block text-xs font-medium mb-1">
              Check Run Agents on My PRs
            </label>
            <select
              id="personal-cra"
              aria-label="Check Run Agents on My PRs"
              value={prefs.overrides.check_run_agents}
              onChange={(ev) =>
                setOverrideField(
                  "check_run_agents",
                  ev.target.value as PersonalCheckRunAgentsChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="automatic_with_files">Automatic (when agent files exist)</option>
              <option value="always">Always on</option>
              <option value="manual">Manual invocation only</option>
              <option value="off">Always off</option>
            </select>
          </div>

          <div>
            <label
              htmlFor="personal-detection-mode"
              className="block text-xs font-medium mb-1"
            >
              Detection Mode Override
            </label>
            <select
              id="personal-detection-mode"
              aria-label="Detection Mode Override"
              value={prefs.overrides.detection_mode}
              onChange={(ev) =>
                setOverrideField(
                  "detection_mode",
                  ev.target.value as PersonalDetectionModeChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="budget">Budget</option>
              <option value="balanced">Balanced</option>
              <option value="precise">Precise</option>
              <option value="ultra">Ultra</option>
            </select>
          </div>

          <div>
            <label
              htmlFor="personal-min-severity"
              className="block text-xs font-medium mb-1"
            >
              Minimum Comment Severity Override
            </label>
            <select
              id="personal-min-severity"
              aria-label="Minimum Comment Severity Override"
              value={prefs.overrides.min_comment_severity}
              onChange={(ev) =>
                setOverrideField(
                  "min_comment_severity",
                  ev.target.value as PersonalMinSeverityChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="off">Off (all severities)</option>
              <option value="low">Low and above</option>
              <option value="medium">Medium and above</option>
              <option value="high">High and above</option>
              <option value="critical">Critical only</option>
            </select>
          </div>

          <div>
            <label htmlFor="personal-drafts" className="block text-xs font-medium mb-1">
              Review My Draft PRs
            </label>
            <select
              id="personal-drafts"
              aria-label="Review My Draft PRs"
              value={prefs.overrides.review_draft_prs}
              onChange={(ev) =>
                setOverrideField(
                  "review_draft_prs",
                  ev.target.value as PersonalToggleChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="on">Always on</option>
              <option value="off">Always off</option>
            </select>
          </div>

          <div>
            <label
              htmlFor="personal-automerge-fix"
              className="block text-xs font-medium mb-1"
            >
              Automatically Merge Fix PRs on My PRs
            </label>
            <select
              id="personal-automerge-fix"
              aria-label="Automatically Merge Fix PRs on My PRs"
              value={prefs.overrides.auto_merge_fix_prs}
              onChange={(ev) =>
                setOverrideField(
                  "auto_merge_fix_prs",
                  ev.target.value as PersonalToggleChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="on">Always on</option>
              <option value="off">Always off</option>
            </select>
          </div>

          <div>
            <label
              htmlFor="personal-summarize"
              className="block text-xs font-medium mb-1"
            >
              Summarize My PRs on GitHub
            </label>
            <select
              id="personal-summarize"
              aria-label="Summarize My PRs on GitHub"
              value={prefs.overrides.summarize_prs_on_github}
              onChange={(ev) =>
                setOverrideField(
                  "summarize_prs_on_github",
                  ev.target.value as PersonalToggleChoice,
                )
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="repo_default">Repo default</option>
              <option value="on">Always on</option>
              <option value="off">Always off</option>
            </select>
          </div>
        </div>

        {/* Personal Delivery & Mention Toggles */}
        <div
          className="pt-3 space-y-3"
          style={{ borderTop: "1px solid var(--or-border-subtle)" }}
        >
          <div className="flex items-center justify-between gap-3">
            <div>
              <div className="text-sm font-medium">Post Summaries in PR Description</div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                Inject summaries into PR description HTML markers when empty or present
                instead of posting a comment.
              </div>
            </div>
            <ToggleSwitch
              checked={prefs.pr_summary_in_description}
              onChange={(next) =>
                setPrefs((prev) => ({ ...prev, pr_summary_in_description: next }))
              }
              label="Post Summaries in PR Description"
            />
          </div>

          <div className="flex items-center justify-between gap-3">
            <div>
              <div className="text-sm font-medium">Cost-Limit Skip Comments</div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                Post an informational note on your PR if an automatic review is skipped due
                to a token/cost budget cap.
              </div>
            </div>
            <ToggleSwitch
              checked={prefs.cost_limit_comments_enabled}
              onChange={(next) =>
                setPrefs((prev) => ({ ...prev, cost_limit_comments_enabled: next }))
              }
              label="Cost-Limit Skip Comments"
            />
          </div>

          <div className="flex items-center justify-between gap-3">
            <div>
              <div className="text-sm font-medium">Slack @mentions in Subscriptions</div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                Allow scheduled Slack digests and review alerts to @mention your linked
                Slack handle.
              </div>
            </div>
            <ToggleSwitch
              checked={prefs.slack_mentions_enabled}
              onChange={(next) =>
                setPrefs((prev) => ({ ...prev, slack_mentions_enabled: next }))
              }
              label="Slack @mentions in Subscriptions"
            />
          </div>
        </div>
      </SurfaceCard>

      {/* Card 2: PR Description HTML Summary Markers */}
      <SurfaceCard className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold m-0">
              PR Description HTML Summary Markers
            </h2>
            <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
              Drop these invisible HTML markers into{" "}
              <code>.github/pull_request_template.md</code> so OpenRabbit updates only the
              summary block without touching your human notes.
            </p>
          </div>

          <div className="flex items-center gap-2">
            <select
              aria-label="Summary marker style"
              value={prefs.preferred_marker_style}
              onChange={(ev) =>
                setPrefs((prev) => ({
                  ...prev,
                  preferred_marker_style: ev.target.value as MarkerStyleChoice,
                }))
              }
              className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="full">Full HTML Markers</option>
              <option value="short">Shorthand Markers</option>
            </select>

            <Button
              variant="secondary"
              size="sm"
              onClick={() => void handleCopyMarkers()}
            >
              {copiedMarker ? <Check size={13} /> : <Copy size={13} />}
              {copiedMarker ? "Copied" : "Copy Snippet"}
            </Button>
          </div>
        </div>

        <pre
          className="p-3.5 text-xs overflow-x-auto m-0 or-mono"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-bg-canvas)",
            color: "var(--or-text-primary)",
            border: "1px solid var(--or-border-subtle)",
          }}
        >
          {activeMarkerVariant.template_snippet}
        </pre>
      </SurfaceCard>

      {/* Card 3: Personal Outbound MCP Connections */}
      <SurfaceCard className="space-y-4">
        <div>
          <div className="flex items-center gap-2">
            <Server size={16} style={{ color: "var(--or-accent-hover)" }} />
            <h2 className="text-base font-semibold m-0">Personal MCP Connections</h2>
          </div>
          <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
            User-scoped Streamable HTTP MCP endpoints used only when reviewing pull
            requests you author or trigger. Secrets stay in environment variables.
          </p>
        </div>

        <form
          onSubmit={(ev) => void handleAddMcpServer(ev)}
          className="grid grid-cols-1 md:grid-cols-12 gap-2.5"
        >
          <input
            type="text"
            value={mcpName}
            onChange={(ev) => setMcpName(ev.target.value)}
            placeholder="Server name (e.g. linear-personal)"
            aria-label="Personal MCP server name"
            className="md:col-span-3 px-3 py-1.5 text-xs or-mono or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          />
          <input
            type="url"
            value={mcpUrl}
            onChange={(ev) => setMcpUrl(ev.target.value)}
            placeholder="https://mcp.example.com/mcp"
            aria-label="Personal MCP server HTTPS URL"
            className="md:col-span-4 px-3 py-1.5 text-xs or-mono or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          />
          <input
            type="text"
            value={mcpTokenEnv}
            onChange={(ev) => setMcpTokenEnv(ev.target.value)}
            placeholder="TOKEN_ENV_NAME (optional)"
            aria-label="Personal MCP auth token env var"
            className="md:col-span-3 px-3 py-1.5 text-xs or-mono or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          />
          <div className="md:col-span-2 flex">
            <Button type="submit" variant="secondary" size="sm" className="w-full">
              <Plus size={13} />
              Add MCP
            </Button>
          </div>
          <input
            type="text"
            value={mcpTools}
            onChange={(ev) => setMcpTools(ev.target.value)}
            placeholder="Allowed tools (comma-separated, optional)"
            aria-label="Personal MCP allowed tools"
            className="md:col-span-12 px-3 py-1.5 text-xs or-mono or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-canvas)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          />
        </form>

        <div className="space-y-2">
          {mcpServers.length === 0 ? (
            <div className="text-xs py-3" style={{ color: "var(--or-text-muted)" }}>
              No personal MCP servers registered.
            </div>
          ) : (
            mcpServers.map((srv) => (
              <div
                key={srv.server_id}
                className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <div className="space-y-0.5 min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium or-mono">{srv.name}</span>
                    <Badge tone={srv.enabled ? "success" : "neutral"}>
                      {srv.enabled ? "enabled" : "disabled"}
                    </Badge>
                    {srv.auth_token_env ? (
                      <Badge tone="neutral">env:{srv.auth_token_env}</Badge>
                    ) : null}
                  </div>
                  <div
                    className="text-xs or-mono truncate"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    {srv.url}
                  </div>
                </div>

                <div className="flex items-center gap-2.5">
                  <ToggleSwitch
                    checked={srv.enabled}
                    onChange={(next) => void handleToggleMcpServer(srv.server_id, next)}
                    label={`Toggle ${srv.name}`}
                  />
                  <Button
                    variant="danger"
                    size="sm"
                    aria-label={`Remove ${srv.name}`}
                    onClick={() => void handleDeleteMcpServer(srv.server_id)}
                  >
                    <Trash2 size={13} />
                  </Button>
                </div>
              </div>
            ))
          )}
        </div>
      </SurfaceCard>

      {/* Card 4: Connected Apps (Slack, Jira, Linear) */}
      <SurfaceCard className="space-y-4">
        <div>
          <div className="flex items-center gap-2">
            <Link2 size={16} style={{ color: "var(--or-accent-hover)" }} />
            <h2 className="text-base font-semibold m-0">Connected Apps</h2>
          </div>
          <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
            Link your personal Slack, Jira, and Linear handles for digest mentions and
            ticket compliance attribution.
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {(["slack", "jira", "linear"] as const).map((provider) => {
            const meta = CONNECTED_APP_LABELS[provider];
            const linked = connectedApps[provider];
            return (
              <div
                key={provider}
                className="p-3.5 flex flex-col justify-between gap-3"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="text-sm font-semibold">{meta.title}</span>
                    <Badge tone={linked ? "success" : "neutral"}>
                      {linked ? "Connected" : "Not linked"}
                    </Badge>
                  </div>
                  <p className="text-xs m-0" style={{ color: "var(--or-text-muted)" }}>
                    {meta.desc}
                  </p>
                </div>

                {linked ? (
                  <div className="space-y-2">
                    <div className="text-xs or-mono font-medium">
                      {linked.external_handle}
                    </div>
                    {linked.workspace_domain ? (
                      <div
                        className="text-[11px] or-mono"
                        style={{ color: "var(--or-text-muted)" }}
                      >
                        {linked.workspace_domain}
                      </div>
                    ) : null}
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`Unlink ${meta.title}`}
                      onClick={() => void handleUnlinkApp(provider)}
                    >
                      <Unlink size={12} />
                      Disconnect
                    </Button>
                  </div>
                ) : (
                  <div className="space-y-2">
                    <input
                      type="text"
                      value={appHandles[provider]}
                      onChange={(ev) =>
                        setAppHandles((prev) => ({
                          ...prev,
                          [provider]: ev.target.value,
                        }))
                      }
                      placeholder={meta.placeholder}
                      aria-label={`${meta.title} handle`}
                      className="w-full px-2.5 py-1.5 text-xs or-mono or-focus-ring"
                      style={{
                        borderRadius: "6px",
                        backgroundColor: "var(--or-bg-surface)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    />
                    <input
                      type="text"
                      value={appDomains[provider]}
                      onChange={(ev) =>
                        setAppDomains((prev) => ({
                          ...prev,
                          [provider]: ev.target.value,
                        }))
                      }
                      placeholder={meta.domainPlaceholder}
                      aria-label={`${meta.title} workspace domain`}
                      className="w-full px-2.5 py-1.5 text-xs or-mono or-focus-ring"
                      style={{
                        borderRadius: "6px",
                        backgroundColor: "var(--or-bg-surface)",
                        color: "var(--or-text-primary)",
                        border: "1px solid var(--or-border-subtle)",
                      }}
                    />
                    <Button
                      variant="secondary"
                      size="sm"
                      className="w-full"
                      disabled={!appHandles[provider].trim()}
                      onClick={() => void handleLinkApp(provider)}
                    >
                      Connect {meta.title}
                    </Button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </SurfaceCard>

      {/* Card 5: Active Browser & Device Sessions */}
      <SurfaceCard className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <ShieldCheck size={16} style={{ color: "var(--or-status-ok)" }} />
              <h2 className="text-base font-semibold m-0">Active Sessions</h2>
            </div>
            <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
              Devices currently signed into your OpenRabbit account. Session tokens are
              stored as SHA-256 digests and can be revoked immediately.
            </p>
          </div>

          {sessions.length > 1 ? (
            <Button
              variant="danger"
              size="sm"
              onClick={() => void handleRevokeOtherSessions()}
            >
              Revoke Other Sessions
            </Button>
          ) : null}
        </div>

        <div className="space-y-2">
          {sessions.map((sess) => (
            <div
              key={sess.session_id}
              className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <div className="flex items-center gap-3 min-w-0">
                <Laptop size={16} style={{ color: "var(--or-text-muted)" }} />
                <div className="min-w-0">
                  <div className="flex items-center gap-2 text-sm font-medium">
                    <span className="truncate">
                      {sess.user_agent || "Browser session"}
                    </span>
                    {sess.is_current ? <Badge tone="success">Current</Badge> : null}
                  </div>
                  <div
                    className="text-xs or-mono"
                    style={{ color: "var(--or-text-muted)" }}
                  >
                    IP: {sess.client_ip_masked} | Last active: {sess.last_active_at}
                  </div>
                </div>
              </div>

              {!sess.is_current ? (
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={`Revoke session ${sess.session_id}`}
                  onClick={() => void handleRevokeSession(sess.session_id)}
                >
                  Revoke
                </Button>
              ) : null}
            </div>
          ))}
        </div>
      </SurfaceCard>
    </div>
  );
}
