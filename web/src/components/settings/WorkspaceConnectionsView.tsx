import {
  Bell,
  Bot,
  Check,
  Copy,
  Cpu,
  ExternalLink,
  KeyRound,
  Plug,
  Plus,
  Save,
  Trash2,
  Users,
} from "lucide-react";
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type { PlatformRole } from "../../types/platform";
import type {
  DigestCadence,
  ModelProviderRecord,
  ScopedApiKeyRecord,
  WorkspaceConnectorsRecord,
  WorkspaceDigestsRecord,
  WorkspaceMemberRecord,
  WorkspaceMcpServerRecord,
  WorkspaceOverviewResponse,
  WorkspaceProfileRecord,
} from "../../types/workspace";
import { Badge, Button, SurfaceCard, ToggleSwitch } from "../ui/Primitives";

const ALL_SCOPES = [
  "reviews:read",
  "reviews:write",
  "settings:read",
  "settings:write",
  "analytics:read",
  "approvability:write",
  "security:read",
  "admin:manage",
] as const;

const WEEKDAYS = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
] as const;

const PREVIEW_OVERVIEW: WorkspaceOverviewResponse = {
  updated_at: "2026-12-30T19:00:00Z",
  profile: {
    workspace_name: "OpenRabbit Engineering",
    timezone: "UTC",
    reporting_boundary_weekday: 0,
    reporting_boundary_hour: 9,
    custom_agent_instructions:
      "Enforce strict mypy typing, parameterized SQL queries, and deterministic resource cleanup.",
    include_external_contributors: true,
  },
  github_app: {
    registered: true,
    app_id: 941820,
    slug: "openrabbit-reviewer",
    html_url: "https://github.com/apps/openrabbit-reviewer",
    setup_path: "/github-app/setup",
    manifest_path: "/github-app/manifest",
  },
  model: {
    provider: "ollama",
    model_name: "openrabbit-reviewer-v1",
    base_model: "qwen2.5-coder:7b-instruct",
    base_url: null,
    api_key_env: "OPENAI_API_KEY",
    api_key_present: true,
  },
  connectors: {
    mcp: {
      enabled: true,
      servers: [
        {
          name: "context7-docs",
          transport: "streamable-http",
          url: "https://mcp.context7.com/mcp",
          command: null,
          allowed_tools: ["resolve-library-id", "get-library-docs"],
          timeout_seconds: 10,
        },
      ],
      max_items: 8,
      timeout_seconds: 10,
    },
    web_search: {
      enabled: false,
      mcp_server: "context7-docs",
      allow_private_code_queries: false,
      max_items: 5,
    },
    jira: {
      enabled: false,
      base_url: null,
      token_env: "JIRA_API_TOKEN",
      write_enabled: false,
      token_present: false,
    },
    linear: {
      enabled: true,
      base_url: null,
      token_env: "LINEAR_API_KEY",
      write_enabled: false,
      token_present: true,
    },
    health: [
      {
        name: "mcp",
        enabled: true,
        available: true,
        source_kind: "mcp",
        reason: "configured",
      },
      {
        name: "linear",
        enabled: true,
        available: true,
        source_kind: "issue_tracker",
        reason: "token present",
      },
      {
        name: "jira",
        enabled: false,
        available: false,
        source_kind: "issue_tracker",
        reason: "disabled",
      },
    ],
  },
  digests: {
    enabled: true,
    cadence: "weekly",
    day_of_week: 0,
    hour_utc: 9,
    slack_webhook_url_env: "OPENRABBIT_SLACK_WEBHOOK_URL",
    slack_webhook_present: true,
    discord_webhook_url_env: "OPENRABBIT_DISCORD_WEBHOOK_URL",
    discord_webhook_present: false,
    include_dora: true,
    include_pr_velocity: true,
    include_executive_status: true,
  },
  available_scopes: [...ALL_SCOPES],
};

const PREVIEW_KEYS: ScopedApiKeyRecord[] = [
  {
    key_id: "key-ci-1",
    user_id: "local-preview-owner",
    name: "GitHub Actions Quality Gate Runner",
    key_prefix: "or_live_9f8a7b6c",
    scopes: ["reviews:read", "reviews:write", "security:read"],
    created_at: "2026-12-20T10:00:00Z",
    last_used_at: "2026-12-30T18:55:00Z",
    expires_at: "2027-03-20T10:00:00Z",
    revoked_at: null,
  },
];

const PREVIEW_MEMBERS: WorkspaceMemberRecord[] = [
  {
    user_id: "local-preview-owner",
    github_user_id: 77,
    login: "sohail-shaikh-07",
    display_name: "Sohail Shaikh",
    avatar_url: "",
    role: "owner",
    disabled: false,
    created_at: "2026-12-01T00:00:00Z",
    last_login_at: "2026-12-30T19:00:00Z",
  },
  {
    user_id: "member-2",
    github_user_id: 102,
    login: "alex-sec",
    display_name: "Alex Rivera",
    avatar_url: "",
    role: "reviewer",
    disabled: false,
    created_at: "2026-12-12T00:00:00Z",
    last_login_at: "2026-12-29T14:00:00Z",
  },
];

export function WorkspaceConnectionsView() {
  const { demoMode } = useAuth();
  const [profile, setProfile] = useState<WorkspaceProfileRecord>(
    PREVIEW_OVERVIEW.profile,
  );
  const [githubApp, setGithubApp] = useState(PREVIEW_OVERVIEW.github_app);
  const [model, setModel] = useState<ModelProviderRecord>(PREVIEW_OVERVIEW.model);
  const [connectors, setConnectors] = useState<WorkspaceConnectorsRecord>(
    PREVIEW_OVERVIEW.connectors,
  );
  const [digests, setDigests] = useState<WorkspaceDigestsRecord>(
    PREVIEW_OVERVIEW.digests,
  );
  const [apiKeys, setApiKeys] = useState<ScopedApiKeyRecord[]>(PREVIEW_KEYS);
  const [members, setMembers] = useState<WorkspaceMemberRecord[]>(PREVIEW_MEMBERS);

  // Add Workspace MCP form
  const [wsMcpName, setWsMcpName] = useState("");
  const [wsMcpUrl, setWsMcpUrl] = useState("");
  const [wsMcpTools, setWsMcpTools] = useState("");

  // Mint Scoped API Key form
  const [newKeyName, setNewKeyName] = useState("");
  const [newKeyDays, setNewKeyDays] = useState("90");
  const [selectedScopes, setSelectedScopes] = useState<string[]>([
    "reviews:read",
    "analytics:read",
  ]);
  const [newlyMintedSecret, setNewlyMintedSecret] = useState<string | null>(null);
  const [copiedSecret, setCopiedSecret] = useState<boolean>(false);

  const [saving, setSaving] = useState<boolean>(false);
  const [banner, setBanner] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  const loadWorkspaceData = useCallback(async () => {
    if (demoMode) {
      return;
    }
    try {
      const [overview, keysData, usersData] = await Promise.all([
        apiRequest<WorkspaceOverviewResponse>("/api/v1/workspace/overview"),
        apiRequest<{ api_keys: ScopedApiKeyRecord[] }>("/api/v1/auth/api-keys"),
        apiRequest<{ users: WorkspaceMemberRecord[] }>("/api/v1/auth/users").catch(
          () => ({ users: [] }),
        ),
      ]);
      setProfile(overview.profile);
      setGithubApp(overview.github_app);
      setModel(overview.model);
      setConnectors(overview.connectors);
      setDigests(overview.digests);
      setApiKeys(keysData.api_keys);
      if (usersData.users.length > 0) {
        setMembers(usersData.users);
      }
    } catch {
      // keep preview defaults if offline
    }
  }, [demoMode]);

  useEffect(() => {
    void loadWorkspaceData();
  }, [loadWorkspaceData]);

  const handleSaveProfile = async () => {
    setSaving(true);
    setBanner(null);
    try {
      if (!demoMode) {
        const res = await apiRequest<{ profile: WorkspaceProfileRecord }>(
          "/api/v1/workspace/profile",
          {
            method: "PATCH",
            body: JSON.stringify(profile),
          },
        );
        setProfile(res.profile);
      }
      setBanner({ tone: "ok", text: "Saved workspace profile and reporting schedule." });
    } catch (err) {
      setBanner({
        tone: "err",
        text: err instanceof ApiHttpError ? err.detail : "Failed to save profile.",
      });
    } finally {
      setSaving(false);
    }
  };

  const handleSaveModel = async () => {
    setSaving(true);
    setBanner(null);
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(model.api_key_env.trim())) {
      setSaving(false);
      setBanner({
        tone: "err",
        text: "API key env must be an environment variable identifier, never a raw secret.",
      });
      return;
    }
    try {
      if (!demoMode) {
        await apiRequest("/api/v1/workspace/model-provider", {
          method: "PUT",
          body: JSON.stringify({
            provider: model.provider,
            model_name: model.model_name,
            base_model: model.base_model,
            base_url:
              model.provider === "ollama" || model.provider === "openai"
                ? null
                : model.base_url,
            api_key_env: model.api_key_env.trim(),
          }),
        });
        await loadWorkspaceData();
      }
      setBanner({
        tone: "ok",
        text: `Updated active model provider to '${model.provider}' (${model.model_name}).`,
      });
    } catch (err) {
      setBanner({
        tone: "err",
        text: err instanceof ApiHttpError ? err.detail : "Failed to save model provider.",
      });
    } finally {
      setSaving(false);
    }
  };

  const handleSaveConnectors = async () => {
    setSaving(true);
    setBanner(null);
    try {
      if (!demoMode) {
        await apiRequest("/api/v1/workspace/connectors", {
          method: "PUT",
          body: JSON.stringify({
            mcp_enabled: connectors.mcp.enabled,
            web_search_enabled: connectors.web_search.enabled,
            web_search_mcp_server: connectors.web_search.mcp_server,
            web_search_allow_private_code_queries:
              connectors.web_search.allow_private_code_queries,
            jira_enabled: connectors.jira.enabled,
            jira_base_url: connectors.jira.base_url,
            jira_token_env: connectors.jira.token_env,
            jira_write_enabled: connectors.jira.write_enabled,
            linear_enabled: connectors.linear.enabled,
            linear_token_env: connectors.linear.token_env,
            linear_write_enabled: connectors.linear.write_enabled,
          }),
        });
        await loadWorkspaceData();
      }
      setBanner({
        tone: "ok",
        text: "Updated shared workspace connectors configuration.",
      });
    } catch (err) {
      setBanner({
        tone: "err",
        text: err instanceof ApiHttpError ? err.detail : "Failed to save connectors.",
      });
    } finally {
      setSaving(false);
    }
  };

  const handleAddWorkspaceMcp = async (ev: FormEvent) => {
    ev.preventDefault();
    setBanner(null);
    const nameTrim = wsMcpName.trim();
    const urlTrim = wsMcpUrl.trim();
    if (!nameTrim || !urlTrim.startsWith("https://")) {
      setBanner({
        tone: "err",
        text: "Workspace MCP server requires a name and an https:// URL.",
      });
      return;
    }
    const tools = wsMcpTools
      .split(",")
      .map((t) => t.trim())
      .filter(Boolean);

    if (!demoMode) {
      try {
        await apiRequest<{ mcp_server: WorkspaceMcpServerRecord }>(
          "/api/v1/workspace/mcp-servers",
          {
            method: "POST",
            body: JSON.stringify({
              name: nameTrim,
              url: urlTrim,
              allowed_tools: tools,
            }),
          },
        );
        await loadWorkspaceData();
      } catch (err) {
        setBanner({
          tone: "err",
          text:
            err instanceof ApiHttpError
              ? err.detail
              : "Failed to add workspace MCP server.",
        });
        return;
      }
    } else {
      setConnectors((prev) => ({
        ...prev,
        mcp: {
          ...prev.mcp,
          enabled: true,
          servers: [
            ...prev.mcp.servers,
            {
              name: nameTrim,
              transport: "streamable-http",
              url: urlTrim,
              command: null,
              allowed_tools: tools,
              timeout_seconds: 10,
            },
          ],
        },
      }));
    }
    setWsMcpName("");
    setWsMcpUrl("");
    setWsMcpTools("");
    setBanner({ tone: "ok", text: `Added workspace MCP server '${nameTrim}'.` });
  };

  const handleRemoveWorkspaceMcp = async (name: string) => {
    if (!demoMode) {
      try {
        await apiRequest(`/api/v1/workspace/mcp-servers/${encodeURIComponent(name)}`, {
          method: "DELETE",
        });
        await loadWorkspaceData();
        return;
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to remove MCP server.",
        });
        return;
      }
    }
    setConnectors((prev) => ({
      ...prev,
      mcp: {
        ...prev.mcp,
        servers: prev.mcp.servers.filter((s) => s.name !== name),
      },
    }));
  };

  const handleSaveDigests = async () => {
    setSaving(true);
    setBanner(null);
    try {
      if (!demoMode) {
        await apiRequest("/api/v1/workspace/digests", {
          method: "PUT",
          body: JSON.stringify({
            enabled: digests.enabled,
            cadence: digests.cadence,
            day_of_week: digests.day_of_week,
            hour_utc: digests.hour_utc,
            slack_webhook_url_env: digests.slack_webhook_url_env,
            discord_webhook_url_env: digests.discord_webhook_url_env,
            include_dora: digests.include_dora,
            include_pr_velocity: digests.include_pr_velocity,
            include_executive_status: digests.include_executive_status,
          }),
        });
        await loadWorkspaceData();
      }
      setBanner({
        tone: "ok",
        text: "Saved scheduled DORA & Executive Status digest configuration.",
      });
    } catch (err) {
      setBanner({
        tone: "err",
        text: err instanceof ApiHttpError ? err.detail : "Failed to save digests.",
      });
    } finally {
      setSaving(false);
    }
  };

  const toggleScopeSelection = (scope: string) => {
    setSelectedScopes((prev) =>
      prev.includes(scope) ? prev.filter((s) => s !== scope) : [...prev, scope],
    );
  };

  const handleMintApiKey = async (ev: FormEvent) => {
    ev.preventDefault();
    setBanner(null);
    const trimmedName = newKeyName.trim();
    if (!trimmedName || selectedScopes.length === 0) {
      setBanner({
        tone: "err",
        text: "Provide a key name and select at least one permission scope.",
      });
      return;
    }
    const expiresDays = newKeyDays.trim() ? Number(newKeyDays.trim()) : null;
    if (!demoMode) {
      try {
        const res = await apiRequest<{
          api_key: ScopedApiKeyRecord;
          raw_key: string;
        }>("/api/v1/auth/api-keys", {
          method: "POST",
          body: JSON.stringify({
            name: trimmedName,
            scopes: selectedScopes,
            expires_in_days: expiresDays,
          }),
        });
        setApiKeys((prev) => [res.api_key, ...prev]);
        setNewlyMintedSecret(res.raw_key);
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to mint API key.",
        });
        return;
      }
    } else {
      const syntheticRaw = `or_live_${Date.now().toString(36)}_preview_secret_once`;
      const record: ScopedApiKeyRecord = {
        key_id: `key-${Date.now()}`,
        user_id: "local-preview-owner",
        name: trimmedName,
        key_prefix: syntheticRaw.slice(0, 16),
        scopes: [...selectedScopes],
        created_at: new Date().toISOString(),
        last_used_at: null,
        expires_at: null,
        revoked_at: null,
      };
      setApiKeys((prev) => [record, ...prev]);
      setNewlyMintedSecret(syntheticRaw);
    }
    setNewKeyName("");
    setBanner({
      tone: "ok",
      text: `Minted scoped API key '${trimmedName}'. Copy the secret now; it will not be shown again.`,
    });
  };

  const handleRevokeApiKey = async (keyId: string) => {
    if (!demoMode) {
      try {
        await apiRequest(`/api/v1/auth/api-keys/${encodeURIComponent(keyId)}`, {
          method: "DELETE",
        });
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to revoke API key.",
        });
        return;
      }
    }
    setApiKeys((prev) =>
      prev.map((k) =>
        k.key_id === keyId ? { ...k, revoked_at: new Date().toISOString() } : k,
      ),
    );
  };

  const handleUpdateMemberRole = async (userId: string, role: PlatformRole) => {
    if (!demoMode) {
      try {
        const res = await apiRequest<{ user: WorkspaceMemberRecord }>(
          `/api/v1/auth/users/${encodeURIComponent(userId)}/role`,
          {
            method: "PATCH",
            body: JSON.stringify({ role }),
          },
        );
        setMembers((prev) => prev.map((m) => (m.user_id === userId ? res.user : m)));
        return;
      } catch (err) {
        setBanner({
          tone: "err",
          text: err instanceof ApiHttpError ? err.detail : "Failed to update role.",
        });
        return;
      }
    }
    setMembers((prev) =>
      prev.map((m) => (m.user_id === userId ? { ...m, role } : m)),
    );
  };

  return (
    <div className="mx-auto max-w-6xl space-y-6">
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

      {/* Card 1: Workspace Profile & GitHub App Registration */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        <SurfaceCard className="lg:col-span-8 space-y-4">
          <div className="flex items-center justify-between gap-3">
            <div>
              <h2 className="text-base font-semibold m-0">Workspace Profile</h2>
              <p
                className="text-xs m-0 mt-1"
                style={{ color: "var(--or-text-secondary)" }}
              >
                Organization name, reporting boundary timezone, and custom global review
                instructions.
              </p>
            </div>
            <Button
              variant="primary"
              size="sm"
              disabled={saving}
              onClick={() => void handleSaveProfile()}
            >
              <Save size={13} />
              Save Profile
            </Button>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div>
              <label
                htmlFor="ws-profile-name"
                className="block text-xs font-medium mb-1"
              >
                Workspace Name
              </label>
              <input
                id="ws-profile-name"
                type="text"
                value={profile.workspace_name}
                onChange={(ev) =>
                  setProfile((prev) => ({ ...prev, workspace_name: ev.target.value }))
                }
                className="w-full px-3 py-1.5 text-xs or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>

            <div>
              <label htmlFor="ws-profile-tz" className="block text-xs font-medium mb-1">
                Reporting Timezone
              </label>
              <input
                id="ws-profile-tz"
                type="text"
                value={profile.timezone}
                onChange={(ev) =>
                  setProfile((prev) => ({ ...prev, timezone: ev.target.value }))
                }
                className="w-full px-3 py-1.5 text-xs or-mono or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>

            <div>
              <label
                htmlFor="ws-profile-weekday"
                className="block text-xs font-medium mb-1"
              >
                Sprint Cutoff Day
              </label>
              <select
                id="ws-profile-weekday"
                value={profile.reporting_boundary_weekday}
                onChange={(ev) =>
                  setProfile((prev) => ({
                    ...prev,
                    reporting_boundary_weekday: Number(ev.target.value),
                  }))
                }
                className="w-full px-3 py-1.5 text-xs or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                {WEEKDAYS.map((day, idx) => (
                  <option key={day} value={idx}>
                    {day}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div>
            <label
              htmlFor="ws-custom-instructions"
              className="block text-xs font-medium mb-1"
            >
              Global Custom Agent Instructions
            </label>
            <textarea
              id="ws-custom-instructions"
              rows={2}
              value={profile.custom_agent_instructions}
              onChange={(ev) =>
                setProfile((prev) => ({
                  ...prev,
                  custom_agent_instructions: ev.target.value,
                }))
              }
              className="w-full px-3 py-2 text-xs or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
          </div>
        </SurfaceCard>

        <SurfaceCard className="lg:col-span-4 flex flex-col justify-between space-y-4">
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Bot size={16} style={{ color: "var(--or-accent-hover)" }} />
                <h2 className="text-base font-semibold m-0">GitHub App</h2>
              </div>
              <Badge tone={githubApp.registered ? "success" : "warning"}>
                {githubApp.registered ? "Registered" : "Setup Required"}
              </Badge>
            </div>
            <p className="text-xs m-0" style={{ color: "var(--or-text-secondary)" }}>
              1-click GitHub App Manifest registration provisions RS256 Check Runs, PR
              webhooks, and scoped Installation Tokens locally.
            </p>
            {githubApp.registered ? (
              <div className="pt-1 text-xs or-mono space-y-0.5">
                <div>Slug: {githubApp.slug}</div>
                <div style={{ color: "var(--or-text-muted)" }}>
                  App ID: {githubApp.app_id}
                </div>
              </div>
            ) : null}
          </div>

          <a
            href={githubApp.setup_path}
            className="inline-flex items-center justify-center gap-2 px-3 py-2 text-xs font-medium no-underline or-transition"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-bg-elevated)",
              color: "var(--or-text-primary)",
              border: "1px solid var(--or-border-subtle)",
            }}
          >
            <ExternalLink size={13} />
            {githubApp.registered ? "Manage GitHub App Setup" : "Launch 1-Click Manifest"}
          </a>
        </SurfaceCard>
      </div>

      {/* Card 2: Model Providers */}
      <SurfaceCard className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <Cpu size={16} style={{ color: "var(--or-accent-hover)" }} />
              <h2 className="text-base font-semibold m-0">Model Providers</h2>
              <Badge tone={model.api_key_present ? "success" : "warning"}>
                {model.provider === "ollama"
                  ? "Local Default"
                  : model.api_key_present
                    ? `env:${model.api_key_env} ready`
                    : `env:${model.api_key_env} missing`}
              </Badge>
            </div>
            <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
              Local-first Ollama (<code>qwen2.5-coder:7b</code>) by default, or switch to
              Anthropic, Gemini, OpenAI, vLLM, or LiteLLM via environment variable keys.
            </p>
          </div>

          <Button
            variant="primary"
            size="sm"
            disabled={saving}
            onClick={() => void handleSaveModel()}
          >
            <Save size={13} />
            Save Model Provider
          </Button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <div>
            <label htmlFor="ws-model-provider" className="block text-xs font-medium mb-1">
              Provider
            </label>
            <select
              id="ws-model-provider"
              aria-label="Model Provider"
              value={model.provider}
              onChange={(ev) =>
                setModel((prev) => ({ ...prev, provider: ev.target.value }))
              }
              className="w-full px-3 py-1.5 text-xs font-medium or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <option value="ollama">Ollama (Local)</option>
              <option value="anthropic">Anthropic Claude</option>
              <option value="gemini">Google Gemini</option>
              <option value="openai">OpenAI</option>
              <option value="vllm">vLLM Server</option>
              <option value="litellm">LiteLLM Gateway</option>
              <option value="openai-compatible">Custom OpenAI-Compatible</option>
            </select>
          </div>

          <div>
            <label htmlFor="ws-model-name" className="block text-xs font-medium mb-1">
              Model Name
            </label>
            <input
              id="ws-model-name"
              type="text"
              value={model.model_name}
              onChange={(ev) =>
                setModel((prev) => ({ ...prev, model_name: ev.target.value }))
              }
              className="w-full px-3 py-1.5 text-xs or-mono or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
          </div>

          <div>
            <label htmlFor="ws-model-key-env" className="block text-xs font-medium mb-1">
              API Key Env Variable
            </label>
            <input
              id="ws-model-key-env"
              type="text"
              value={model.api_key_env}
              onChange={(ev) =>
                setModel((prev) => ({ ...prev, api_key_env: ev.target.value }))
              }
              className="w-full px-3 py-1.5 text-xs or-mono or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
          </div>

          <div>
            <label htmlFor="ws-model-base-url" className="block text-xs font-medium mb-1">
              Custom HTTPS Base URL
            </label>
            <input
              id="ws-model-base-url"
              type="text"
              value={model.base_url ?? ""}
              disabled={model.provider === "ollama" || model.provider === "openai"}
              placeholder="https://gateway.example.com/v1"
              onChange={(ev) =>
                setModel((prev) => ({
                  ...prev,
                  base_url: ev.target.value.trim() || null,
                }))
              }
              className="w-full px-3 py-1.5 text-xs or-mono disabled:opacity-50 or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
          </div>
        </div>
      </SurfaceCard>

      {/* Card 3: Shared Workspace Connections & Scheduled Digests */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
        <SurfaceCard className="space-y-4">
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Plug size={16} style={{ color: "var(--or-accent-hover)" }} />
              <h2 className="text-base font-semibold m-0">Workspace Connections</h2>
            </div>
            <Button
              variant="secondary"
              size="sm"
              disabled={saving}
              onClick={() => void handleSaveConnectors()}
            >
              <Save size={13} />
              Save Connectors
            </Button>
          </div>

          <div className="space-y-3">
            <div className="flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-medium">Linear Issue Context</div>
                <div className="text-xs or-mono" style={{ color: "var(--or-text-muted)" }}>
                  env:{connectors.linear.token_env}
                </div>
              </div>
              <ToggleSwitch
                checked={connectors.linear.enabled}
                onChange={(next) =>
                  setConnectors((prev) => ({
                    ...prev,
                    linear: { ...prev.linear, enabled: next },
                  }))
                }
                label="Enable Linear connector"
              />
            </div>

            <div className="flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-medium">Jira Issue Context</div>
                <div className="text-xs or-mono" style={{ color: "var(--or-text-muted)" }}>
                  env:{connectors.jira.token_env}
                </div>
              </div>
              <ToggleSwitch
                checked={connectors.jira.enabled}
                onChange={(next) =>
                  setConnectors((prev) => ({
                    ...prev,
                    jira: { ...prev.jira, enabled: next },
                  }))
                }
                label="Enable Jira connector"
              />
            </div>

            <div className="flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-medium">MCP-Backed Web Search</div>
                <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                  Blocks private code-like queries by default.
                </div>
              </div>
              <ToggleSwitch
                checked={connectors.web_search.enabled}
                onChange={(next) =>
                  setConnectors((prev) => ({
                    ...prev,
                    web_search: { ...prev.web_search, enabled: next },
                  }))
                }
                label="Enable Web Search connector"
              />
            </div>
          </div>

          {/* Shared Workspace MCP Servers */}
          <div
            className="pt-3 space-y-2.5"
            style={{ borderTop: "1px solid var(--or-border-subtle)" }}
          >
            <div className="text-xs font-semibold uppercase tracking-wider">
              Shared Workspace MCP Servers
            </div>
            <form
              onSubmit={(ev) => void handleAddWorkspaceMcp(ev)}
              className="flex flex-wrap gap-2"
            >
              <input
                type="text"
                value={wsMcpName}
                onChange={(ev) => setWsMcpName(ev.target.value)}
                placeholder="Server name"
                aria-label="Workspace MCP name"
                className="flex-1 min-w-[110px] px-2.5 py-1.5 text-xs or-mono or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
              <input
                type="url"
                value={wsMcpUrl}
                onChange={(ev) => setWsMcpUrl(ev.target.value)}
                placeholder="https://mcp.example.com/mcp"
                aria-label="Workspace MCP URL"
                className="flex-[2] min-w-[180px] px-2.5 py-1.5 text-xs or-mono or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
              <Button type="submit" variant="secondary" size="sm">
                <Plus size={13} />
                Add
              </Button>
            </form>

            {connectors.mcp.servers.map((srv) => (
              <div
                key={srv.name}
                className="flex items-center justify-between gap-2 px-3 py-2 text-xs"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <div className="min-w-0">
                  <div className="font-medium or-mono">{srv.name}</div>
                  <div
                    className="or-mono truncate"
                    style={{ color: "var(--or-text-muted)" }}
                  >
                    {srv.url ?? srv.command}
                  </div>
                </div>
                <Button
                  variant="danger"
                  size="sm"
                  aria-label={`Remove workspace MCP ${srv.name}`}
                  onClick={() => void handleRemoveWorkspaceMcp(srv.name)}
                >
                  <Trash2 size={12} />
                </Button>
              </div>
            ))}
          </div>
        </SurfaceCard>

        {/* Scheduled Slack & Discord Digests */}
        <SurfaceCard className="space-y-4">
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Bell size={16} style={{ color: "var(--or-accent-hover)" }} />
              <h2 className="text-base font-semibold m-0">Scheduled Digests</h2>
            </div>
            <Button
              variant="secondary"
              size="sm"
              disabled={saving}
              onClick={() => void handleSaveDigests()}
            >
              <Save size={13} />
              Save Digests
            </Button>
          </div>

          <div className="flex items-center justify-between gap-3">
            <div>
              <div className="text-sm font-medium">
                Enable Slack &amp; Discord Engineering Digests
              </div>
              <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                Publishes 4-key DORA scorecard, PR velocity, and Executive Status.
              </div>
            </div>
            <ToggleSwitch
              checked={digests.enabled}
              onChange={(next) => setDigests((prev) => ({ ...prev, enabled: next }))}
              label="Enable scheduled digests"
            />
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="ws-digest-cadence" className="block text-xs font-medium mb-1">
                Cadence
              </label>
              <select
                id="ws-digest-cadence"
                aria-label="Digest Cadence"
                value={digests.cadence}
                onChange={(ev) =>
                  setDigests((prev) => ({
                    ...prev,
                    cadence: ev.target.value as DigestCadence,
                  }))
                }
                className="w-full px-3 py-1.5 text-xs or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <option value="daily">Daily</option>
                <option value="weekly">Weekly</option>
                <option value="biweekly">Biweekly</option>
                <option value="monthly">Monthly</option>
              </select>
            </div>

            <div>
              <label htmlFor="ws-digest-hour" className="block text-xs font-medium mb-1">
                Delivery Hour (UTC)
              </label>
              <input
                id="ws-digest-hour"
                type="number"
                min={0}
                max={23}
                value={digests.hour_utc}
                onChange={(ev) =>
                  setDigests((prev) => ({
                    ...prev,
                    hour_utc: Math.min(23, Math.max(0, Number(ev.target.value))),
                  }))
                }
                className="w-full px-3 py-1.5 text-xs or-tabular or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>

            <div>
              <label htmlFor="ws-slack-env" className="block text-xs font-medium mb-1">
                Slack Webhook Env
              </label>
              <input
                id="ws-slack-env"
                type="text"
                value={digests.slack_webhook_url_env}
                onChange={(ev) =>
                  setDigests((prev) => ({
                    ...prev,
                    slack_webhook_url_env: ev.target.value,
                  }))
                }
                className="w-full px-2.5 py-1.5 text-xs or-mono or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>

            <div>
              <label htmlFor="ws-discord-env" className="block text-xs font-medium mb-1">
                Discord Webhook Env
              </label>
              <input
                id="ws-discord-env"
                type="text"
                value={digests.discord_webhook_url_env}
                onChange={(ev) =>
                  setDigests((prev) => ({
                    ...prev,
                    discord_webhook_url_env: ev.target.value,
                  }))
                }
                className="w-full px-2.5 py-1.5 text-xs or-mono or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>
          </div>
        </SurfaceCard>
      </div>

      {/* Card 4: Scoped API Keys */}
      <SurfaceCard className="space-y-4">
        <div>
          <div className="flex items-center gap-2">
            <KeyRound size={16} style={{ color: "var(--or-accent-hover)" }} />
            <h2 className="text-base font-semibold m-0">Scoped API Keys</h2>
          </div>
          <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
            Mint least-privilege <code>or_live_...</code> bearer tokens for CI/CD gates,
            CLI automation, and inbound MCP clients. Raw secrets are hashed with SHA-256
            and displayed only once.
          </p>
        </div>

        {newlyMintedSecret ? (
          <div
            className="flex flex-wrap items-center justify-between gap-3 p-3.5"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-status-ok-soft)",
              border: "1px solid rgba(16, 185, 129, 0.4)",
            }}
          >
            <div className="space-y-0.5 min-w-0">
              <div
                className="text-xs font-semibold"
                style={{ color: "var(--or-status-ok)" }}
              >
                One-time API Key Secret
              </div>
              <code className="text-xs or-mono break-all">{newlyMintedSecret}</code>
            </div>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                if (
                  navigator.clipboard &&
                  typeof navigator.clipboard.writeText === "function"
                ) {
                  void navigator.clipboard.writeText(newlyMintedSecret);
                }
                setCopiedSecret(true);
                window.setTimeout(() => setCopiedSecret(false), 2000);
              }}
            >
              {copiedSecret ? <Check size={13} /> : <Copy size={13} />}
              {copiedSecret ? "Copied" : "Copy Key"}
            </Button>
          </div>
        ) : null}

        <form onSubmit={(ev) => void handleMintApiKey(ev)} className="space-y-3">
          <div className="flex flex-wrap gap-2.5">
            <input
              type="text"
              value={newKeyName}
              onChange={(ev) => setNewKeyName(ev.target.value)}
              placeholder="Key name (e.g. Production Quality Gate CI)"
              aria-label="New API key name"
              className="flex-1 min-w-[220px] px-3 py-1.5 text-xs or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
            <input
              type="number"
              min={1}
              max={3650}
              value={newKeyDays}
              onChange={(ev) => setNewKeyDays(ev.target.value)}
              aria-label="API key expiration days"
              className="w-28 px-3 py-1.5 text-xs or-tabular or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
            <Button type="submit" variant="primary" size="sm">
              <Plus size={13} />
              Generate API Key
            </Button>
          </div>

          <div className="flex flex-wrap gap-2">
            {ALL_SCOPES.map((sc) => {
              const active = selectedScopes.includes(sc);
              return (
                <button
                  key={sc}
                  type="button"
                  role="checkbox"
                  aria-checked={active}
                  onClick={() => toggleScopeSelection(sc)}
                  className="px-2.5 py-1 text-xs or-mono cursor-pointer or-transition or-focus-ring"
                  style={{
                    borderRadius: "6px",
                    backgroundColor: active
                      ? "var(--or-accent-soft)"
                      : "var(--or-bg-canvas)",
                    color: active
                      ? "var(--or-accent-hover)"
                      : "var(--or-text-secondary)",
                    border: active
                      ? "1px solid rgba(99, 102, 241, 0.45)"
                      : "1px solid var(--or-border-subtle)",
                  }}
                >
                  {sc}
                </button>
              );
            })}
          </div>
        </form>

        <div className="space-y-2">
          {apiKeys.map((k) => (
            <div
              key={k.key_id}
              className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <div className="space-y-1 min-w-0">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-medium">{k.name}</span>
                  <code
                    className="text-xs or-mono"
                    style={{ color: "var(--or-text-muted)" }}
                  >
                    {k.key_prefix}...
                  </code>
                  <Badge tone={k.revoked_at ? "danger" : "success"}>
                    {k.revoked_at ? "Revoked" : "Active"}
                  </Badge>
                </div>
                <div className="flex flex-wrap gap-1">
                  {k.scopes.map((sc) => (
                    <Badge key={sc} tone="neutral">
                      {sc}
                    </Badge>
                  ))}
                </div>
              </div>

              {!k.revoked_at ? (
                <Button
                  variant="danger"
                  size="sm"
                  aria-label={`Revoke API key ${k.name}`}
                  onClick={() => void handleRevokeApiKey(k.key_id)}
                >
                  Revoke
                </Button>
              ) : null}
            </div>
          ))}
        </div>
      </SurfaceCard>

      {/* Card 5: Workspace RBAC Members */}
      <SurfaceCard className="space-y-4">
        <div>
          <div className="flex items-center gap-2">
            <Users size={16} style={{ color: "var(--or-accent-hover)" }} />
            <h2 className="text-base font-semibold m-0">Workspace Members &amp; RBAC</h2>
          </div>
          <p className="text-xs m-0 mt-1" style={{ color: "var(--or-text-secondary)" }}>
            Assign <code>owner</code>, <code>admin</code>, <code>reviewer</code>, or{" "}
            <code>viewer</code> roles. Role demotions clamp active API key scopes
            immediately.
          </p>
        </div>

        <div className="space-y-2">
          {members.map((m) => (
            <div
              key={m.user_id}
              className="flex flex-wrap items-center justify-between gap-3 px-3.5 py-2.5"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <div>
                <div className="text-sm font-medium">
                  {m.display_name || m.login}{" "}
                  <span
                    className="text-xs or-mono"
                    style={{ color: "var(--or-text-muted)" }}
                  >
                    (@{m.login})
                  </span>
                </div>
                <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                  Last login: {m.last_login_at}
                </div>
              </div>

              <select
                aria-label={`Role for ${m.login}`}
                value={m.role}
                onChange={(ev) =>
                  void handleUpdateMemberRole(m.user_id, ev.target.value as PlatformRole)
                }
                className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-surface)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <option value="owner">Owner</option>
                <option value="admin">Admin</option>
                <option value="reviewer">Reviewer</option>
                <option value="viewer">Viewer</option>
              </select>
            </div>
          ))}
        </div>
      </SurfaceCard>
    </div>
  );
}
