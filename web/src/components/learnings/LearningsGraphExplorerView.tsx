import {
  BookMarked,
  GitFork,
  Network,
  Plus,
  Search,
  ShieldAlert,
  Sparkles,
  ThumbsDown,
  ThumbsUp,
  Trash2,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiHttpError, apiRequest } from "../../lib/apiClient";
import { useAuth } from "../../stores/authStore";
import type {
  FeedbackSummaryResponse,
  GraphImportItem,
  GraphOverviewResponse,
  GraphSymbolItem,
  PatternFeedbackStatsItem,
  RepositoryLearningItem,
  SymbolRippleResponse,
} from "../../types/learnings";
import { Badge, Button, SurfaceCard, ToggleSwitch } from "../ui/Primitives";

type LearningsTab = "learnings" | "feedback" | "graph";

const SEED_LEARNINGS: RepositoryLearningItem[] = [
  {
    id: 1,
    repository: "Sohail-Shaikh-07/openrabbit",
    scope: "repository",
    instruction:
      "Always wrap sqlite3.connect calls in contextlib.closing and use parameterized ? placeholders.",
    source_pr_number: 383,
    source_comment_id: 8812,
    source_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/383",
    author: "sohail-shaikh-07",
    created_at: "2026-12-30T11:30:00Z",
    active: true,
  },
  {
    id: 2,
    repository: "Sohail-Shaikh-07/openrabbit",
    scope: "src/api/v1/**",
    instruction:
      "Do not use Depends(...) inside factory route parameter annotations when from __future__ import annotations is enabled.",
    source_pr_number: 385,
    source_comment_id: 8840,
    source_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/385",
    author: "alex-sec",
    created_at: "2026-12-30T14:20:00Z",
    active: true,
  },
  {
    id: 3,
    repository: "Sohail-Shaikh-07/openrabbit",
    scope: "repository",
    instruction: "Do not flag stylistic line-wrap preferences handled by Black.",
    source_pr_number: 389,
    source_comment_id: 8901,
    source_url: "https://github.com/Sohail-Shaikh-07/openrabbit/pull/389",
    author: "openrabbit[auto-learning]",
    created_at: "2026-12-30T19:10:00Z",
    active: true,
  },
];

const SEED_FEEDBACK: FeedbackSummaryResponse = {
  repository: "Sohail-Shaikh-07/openrabbit",
  total_patterns: 3,
  suppressed_count: 1,
  protected_count: 1,
  category_multipliers: {
    security: 1.18,
    bug: 1.09,
    architecture: 1.02,
    performance: 1.0,
    tests: 1.04,
    style: 0.78,
  },
  patterns: [
    {
      key: "rule:SEC001",
      category: "security",
      rule_id: "SEC001",
      upvotes: 6,
      downvotes: 1,
      distinct_downvoters: 1,
      net_score: 5,
      approval_ratio: 0.7273,
      confidence_multiplier: 1.1136,
      auto_suppressed: false,
      protected_security: true,
    },
    {
      key: "title:bug:missing contextlib closing around sqlite connection",
      category: "bug",
      rule_id: null,
      upvotes: 5,
      downvotes: 0,
      distinct_downvoters: 0,
      net_score: 5,
      approval_ratio: 0.7778,
      confidence_multiplier: 1.1389,
      auto_suppressed: false,
      protected_security: false,
    },
    {
      key: "title:style:optional trailing comma in multiline call",
      category: "style",
      rule_id: null,
      upvotes: 0,
      downvotes: 4,
      distinct_downvoters: 3,
      net_score: -4,
      approval_ratio: 0.25,
      confidence_multiplier: 0.825,
      auto_suppressed: true,
      protected_security: false,
    },
  ],
};

const SEED_GRAPH_SYMBOLS: GraphSymbolItem[] = [
  {
    symbol_id: "src/api/auth.py::verify_csrf_token",
    name: "verify_csrf_token",
    qualified_name: "PlatformAuthStore.verify_csrf_token",
    kind: "method",
    path: "src/api/auth.py",
    language: "python",
    start_line: 210,
    end_line: 228,
    signature: "def verify_csrf_token(self, session_id: str, provided: str) -> bool",
    calls: ["derive_csrf_token"],
    error_contracts: ["PlatformAuthError"],
  },
  {
    symbol_id: "src/api/auth.py::derive_csrf_token",
    name: "derive_csrf_token",
    qualified_name: "derive_csrf_token",
    kind: "function",
    path: "src/api/auth.py",
    language: "python",
    start_line: 185,
    end_line: 204,
    signature: "def derive_csrf_token(session_id: str, secret: str) -> str",
    calls: [],
    error_contracts: ["ValueError"],
  },
  {
    symbol_id: "src/api/v1/auth_routes.py::authenticate_request",
    name: "authenticate_request",
    qualified_name: "PlatformAuthRuntime.authenticate_request",
    kind: "method",
    path: "src/api/v1/auth_routes.py",
    language: "python",
    start_line: 92,
    end_line: 148,
    signature: "def authenticate_request(self, request: Request) -> AuthenticatedPrincipal",
    calls: ["verify_csrf_token"],
    error_contracts: ["HTTPException"],
  },
  {
    symbol_id: "src/api/server.py::create_app",
    name: "create_app",
    qualified_name: "create_app",
    kind: "function",
    path: "src/api/server.py",
    language: "python",
    start_line: 95,
    end_line: 210,
    signature: "def create_app(settings: Settings, **kwargs: Any) -> FastAPI",
    calls: ["authenticate_request", "evaluate_quality_gate"],
    error_contracts: [],
  },
  {
    symbol_id: "src/security_engine/quality_gates.py::evaluate_quality_gate",
    name: "evaluate_quality_gate",
    qualified_name: "evaluate_quality_gate",
    kind: "function",
    path: "src/security_engine/quality_gates.py",
    language: "python",
    start_line: 1185,
    end_line: 1315,
    signature: "def evaluate_quality_gate(findings: Sequence[Finding]) -> QualityGateEvaluation",
    calls: ["map_finding_compliance"],
    error_contracts: ["ValueError"],
  },
  {
    symbol_id: "web/src/lib/apiClient.ts::apiRequest",
    name: "apiRequest",
    qualified_name: "apiRequest",
    kind: "function",
    path: "web/src/lib/apiClient.ts",
    language: "typescript",
    start_line: 28,
    end_line: 68,
    signature: "export async function apiRequest<T>(path: string, init?: RequestInit): Promise<T>",
    calls: [],
    error_contracts: ["ApiHttpError"],
  },
];

const SEED_GRAPH_IMPORTS: GraphImportItem[] = [
  {
    source_path: "src/api/v1/auth_routes.py",
    specifier: "api.auth",
    imported_symbols: ["PlatformAuthStore", "verify_csrf_token"],
    resolved_path: "src/api/auth.py",
  },
  {
    source_path: "src/api/server.py",
    specifier: "api.v1.auth_routes",
    imported_symbols: ["PlatformAuthRuntime", "authenticate_request"],
    resolved_path: "src/api/v1/auth_routes.py",
  },
  {
    source_path: "src/api/v1/security_routes.py",
    specifier: "security_engine.quality_gates",
    imported_symbols: ["evaluate_quality_gate"],
    resolved_path: "src/security_engine/quality_gates.py",
  },
];

function computeDemoRipple(
  symbols: GraphSymbolItem[],
  imports: GraphImportItem[],
  query: string,
): SymbolRippleResponse {
  const q = query.trim().toLowerCase();
  const defs = symbols.filter(
    (s) =>
      s.name.toLowerCase() === q ||
      s.qualified_name.toLowerCase() === q ||
      s.name.toLowerCase().includes(q),
  );
  const upstream: SymbolRippleResponse["upstream_callers"] = [];
  const downstream: GraphSymbolItem[] = [];
  const modImporters: GraphImportItem[] = [];

  for (const def of defs) {
    for (const candidate of symbols) {
      if (candidate.calls.includes(def.name) && candidate.symbol_id !== def.symbol_id) {
        upstream.push({ hop: 1, callee_name: def.name, caller: candidate });
        // 2-hop callers
        for (const hop2 of symbols) {
          if (hop2.calls.includes(candidate.name) && hop2.symbol_id !== candidate.symbol_id) {
            upstream.push({ hop: 2, callee_name: candidate.name, caller: hop2 });
          }
        }
      }
    }
    for (const calleeName of def.calls) {
      const target = symbols.find((s) => s.name === calleeName);
      if (target && !downstream.some((d) => d.symbol_id === target.symbol_id)) {
        downstream.push(target);
      }
    }
    for (const imp of imports) {
      if (
        imp.resolved_path === def.path &&
        !modImporters.some((m) => m.source_path === imp.source_path)
      ) {
        modImporters.push(imp);
      }
    }
  }

  return {
    repository: "Sohail-Shaikh-07/openrabbit",
    query,
    max_hops: 2,
    definitions: defs,
    upstream_callers: upstream,
    downstream_callees: downstream,
    module_importers: modImporters,
  };
}

export function LearningsGraphExplorerView() {
  const { demoMode, principal } = useAuth();
  const [selectedRepo, setSelectedRepo] = useState<string>("Sohail-Shaikh-07/openrabbit");
  const [activeTab, setActiveTab] = useState<LearningsTab>("learnings");
  const [banner, setBanner] = useState<string | null>(null);

  // Learnings state
  const [learnings, setLearnings] = useState<RepositoryLearningItem[]>(SEED_LEARNINGS);
  const [newInstruction, setNewInstruction] = useState<string>("");
  const [newScope, setNewScope] = useState<string>("repository");
  const [activeOnlyFilter, setActiveOnlyFilter] = useState<boolean>(false);

  // Feedback state
  const [feedback, setFeedback] = useState<FeedbackSummaryResponse>(SEED_FEEDBACK);

  // CodeGraph Explorer state
  const [symbols, setSymbols] = useState<GraphSymbolItem[]>(SEED_GRAPH_SYMBOLS);
  const [imports, setImports] = useState<GraphImportItem[]>(SEED_GRAPH_IMPORTS);
  const [selectedSymbolName, setSelectedSymbolName] = useState<string>("verify_csrf_token");
  const [symbolSearch, setSymbolSearch] = useState<string>("");
  const [ripple, setRipple] = useState<SymbolRippleResponse>(() =>
    computeDemoRipple(SEED_GRAPH_SYMBOLS, SEED_GRAPH_IMPORTS, "verify_csrf_token"),
  );

  const loadFromApi = useCallback(async () => {
    if (demoMode) {
      return;
    }
    const [owner, repo] = selectedRepo.split("/");
    const repoSlug = `${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}`;
    try {
      const lRes = await apiRequest<{ learnings: RepositoryLearningItem[] }>(
        `/api/v1/learnings/repositories/${repoSlug}`,
      );
      if (lRes.learnings.length > 0) {
        setLearnings(lRes.learnings);
      }
    } catch {
      // keep demo learnings offline
    }
    try {
      const fRes = await apiRequest<FeedbackSummaryResponse>(
        `/api/v1/learnings/feedback/${repoSlug}`,
      );
      if (fRes.patterns.length > 0) {
        setFeedback(fRes);
      }
    } catch {
      // keep demo feedback offline
    }
    try {
      const gRes = await apiRequest<GraphOverviewResponse>(
        `/api/v1/learnings/graph/${repoSlug}`,
      );
      setSymbols(gRes.symbols);
      setImports(gRes.imports);
    } catch {
      // keep demo graph offline
    }
  }, [demoMode, selectedRepo]);

  useEffect(() => {
    void loadFromApi();
  }, [loadFromApi]);

  const inspectSymbolRipple = async (symName: string) => {
    setSelectedSymbolName(symName);
    if (!demoMode) {
      const [owner, repo] = selectedRepo.split("/");
      try {
        const res = await apiRequest<SymbolRippleResponse>(
          `/api/v1/learnings/graph/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}/ripple?symbol=${encodeURIComponent(symName)}&max_hops=2`,
        );
        setRipple(res);
        return;
      } catch {
        // fallback to client computation
      }
    }
    setRipple(computeDemoRipple(symbols, imports, symName));
  };

  const handleCreateLearning = async () => {
    setBanner(null);
    const trimmed = newInstruction.trim();
    if (trimmed.length < 4) {
      setBanner("Learning instruction must be at least 4 characters.");
      return;
    }
    if (!demoMode) {
      const [owner, repo] = selectedRepo.split("/");
      try {
        const res = await apiRequest<{ learning: RepositoryLearningItem }>(
          `/api/v1/learnings/repositories/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}`,
          {
            method: "POST",
            body: JSON.stringify({ instruction: trimmed, scope: newScope.trim() || "repository" }),
          },
        );
        setLearnings((prev) => [res.learning, ...prev]);
        setNewInstruction("");
        setBanner("Added repository review learning.");
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Failed to save learning.");
      }
      return;
    }
    const created: RepositoryLearningItem = {
      id: Math.max(0, ...learnings.map((l) => l.id)) + 1,
      repository: selectedRepo,
      scope: newScope.trim() || "repository",
      instruction: trimmed,
      source_pr_number: null,
      source_comment_id: null,
      source_url: "",
      author: principal?.user.login ?? "sohail-shaikh-07",
      created_at: new Date().toISOString(),
      active: true,
    };
    setLearnings((prev) => [created, ...prev]);
    setNewInstruction("");
    setBanner("Added repository review learning.");
  };

  const handleToggleLearning = async (item: RepositoryLearningItem, nextActive: boolean) => {
    if (!demoMode) {
      const [owner, repo] = selectedRepo.split("/");
      try {
        const res = await apiRequest<{ learning: RepositoryLearningItem }>(
          `/api/v1/learnings/repositories/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}/items/${item.id}`,
          { method: "PATCH", body: JSON.stringify({ active: nextActive }) },
        );
        setLearnings((prev) => prev.map((l) => (l.id === item.id ? res.learning : l)));
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Failed to update learning.");
      }
      return;
    }
    setLearnings((prev) =>
      prev.map((l) => (l.id === item.id ? { ...l, active: nextActive } : l)),
    );
  };

  const handleDeleteLearning = async (item: RepositoryLearningItem) => {
    if (!demoMode) {
      const [owner, repo] = selectedRepo.split("/");
      try {
        await apiRequest(
          `/api/v1/learnings/repositories/${encodeURIComponent(owner ?? "")}/${encodeURIComponent(repo ?? "")}/items/${item.id}`,
          { method: "DELETE" },
        );
        setLearnings((prev) => prev.filter((l) => l.id !== item.id));
        setBanner(`Removed learning #${item.id}.`);
      } catch (err) {
        setBanner(err instanceof ApiHttpError ? err.detail : "Failed to remove learning.");
      }
      return;
    }
    setLearnings((prev) => prev.filter((l) => l.id !== item.id));
    setBanner(`Removed learning #${item.id}.`);
  };

  const handlePromotePatternToLearning = async (pat: PatternFeedbackStatsItem) => {
    if (pat.protected_security) {
      return;
    }
    const label = pat.key.replace(/^title:[a-z]+:/, "");
    const instruction = `Do not flag ${label}`;
    setNewInstruction(instruction);
    if (demoMode) {
      const created: RepositoryLearningItem = {
        id: Math.max(0, ...learnings.map((l) => l.id)) + 1,
        repository: selectedRepo,
        scope: "repository",
        instruction,
        source_pr_number: null,
        source_comment_id: null,
        source_url: "",
        author: principal?.user.login ?? "sohail-shaikh-07",
        created_at: new Date().toISOString(),
        active: true,
      };
      setLearnings((prev) => [created, ...prev]);
      setNewInstruction("");
      setBanner(`Promoted '${label}' into active repository learnings.`);
    }
  };

  const visibleLearnings = useMemo(
    () => (activeOnlyFilter ? learnings.filter((l) => l.active) : learnings),
    [activeOnlyFilter, learnings],
  );

  const filteredSymbols = useMemo(() => {
    const q = symbolSearch.trim().toLowerCase();
    if (!q) {
      return symbols;
    }
    return symbols.filter(
      (s) =>
        s.name.toLowerCase().includes(q) ||
        s.qualified_name.toLowerCase().includes(q) ||
        s.path.toLowerCase().includes(q) ||
        s.language.toLowerCase().includes(q),
    );
  }, [symbolSearch, symbols]);

  const languages = useMemo(
    () => Array.from(new Set(symbols.map((s) => s.language))).sort(),
    [symbols],
  );

  return (
    <div className="mx-auto max-w-7xl space-y-5">
      {banner ? (
        <div
          role="status"
          className="px-4 py-2.5 text-xs font-medium"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-accent-soft)",
            color: "var(--or-accent-hover)",
            border: "1px solid var(--or-border-strong)",
          }}
        >
          {banner}
        </div>
      ) : null}

      {/* Header + Repository Selector */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Network size={18} style={{ color: "var(--or-accent-hover)" }} />
          <h2 className="text-base font-semibold">
            Memory, Reaction Learning & CodeGraph ({selectedRepo})
          </h2>
          <Badge tone="accent">{learnings.filter((l) => l.active).length} active learnings</Badge>
          <Badge tone="neutral">{symbols.length} indexed AST symbols</Badge>
        </div>

        <select
          aria-label="Learnings repository"
          value={selectedRepo}
          onChange={(ev) => setSelectedRepo(ev.target.value)}
          className="px-2.5 py-1.5 text-xs font-medium or-focus-ring"
          style={{
            borderRadius: "8px",
            backgroundColor: "var(--or-bg-surface)",
            color: "var(--or-text-primary)",
            border: "1px solid var(--or-border-subtle)",
          }}
        >
          <option value="Sohail-Shaikh-07/openrabbit">Sohail-Shaikh-07/openrabbit</option>
          <option value="Sohail-Shaikh-07/ml-copilot">Sohail-Shaikh-07/ml-copilot</option>
        </select>
      </div>

      {/* Tabs */}
      <div role="tablist" aria-label="Learnings and Graph sections" className="flex flex-wrap gap-1.5">
        {(
          [
            { id: "learnings", label: `Repository Learnings (${learnings.length})`, icon: BookMarked },
            { id: "feedback", label: `Reaction Feedback Triage (${feedback.patterns.length})`, icon: Sparkles },
            { id: "graph", label: `Codebase Graph Explorer (${symbols.length})`, icon: GitFork },
          ] as const
        ).map((t) => {
          const Icon = t.icon;
          const active = activeTab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setActiveTab(t.id)}
              className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-medium cursor-pointer or-tabular or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: active ? "var(--or-bg-elevated)" : "var(--or-bg-surface)",
                color: active ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                border: active
                  ? "1px solid var(--or-border-strong)"
                  : "1px solid var(--or-border-subtle)",
              }}
            >
              <Icon size={13} />
              <span>{t.label}</span>
            </button>
          );
        })}
      </div>

      {/* Tab 1: Repository Learnings CRUD */}
      {activeTab === "learnings" ? (
        <div className="space-y-4">
          <SurfaceCard className="space-y-3">
            <h3 className="text-sm font-semibold">Add Explicit Repository Learning</h3>
            <div className="grid gap-2.5 md:grid-cols-[1fr_220px_auto]">
              <input
                type="text"
                aria-label="New learning instruction"
                value={newInstruction}
                onChange={(ev) => setNewInstruction(ev.target.value)}
                placeholder="e.g., Prefer httpx.AsyncClient context managers over module-global clients..."
                className="px-3 py-1.5 text-xs or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
              <input
                type="text"
                aria-label="Learning path scope"
                value={newScope}
                onChange={(ev) => setNewScope(ev.target.value)}
                placeholder="repository or glob"
                className="px-3 py-1.5 text-xs or-mono or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
              <Button variant="primary" size="sm" onClick={() => void handleCreateLearning()}>
                <Plus size={13} />
                Add Learning
              </Button>
            </div>
            <div className="flex items-center gap-2 text-xs">
              <ToggleSwitch
                label="Show active learnings only"
                checked={activeOnlyFilter}
                onChange={(next) => setActiveOnlyFilter(next)}
              />
              <span style={{ color: "var(--or-text-secondary)" }}>Active learnings only</span>
            </div>
          </SurfaceCard>

          <div className="space-y-2.5">
            {visibleLearnings.map((item) => (
              <SurfaceCard
                key={item.id}
                className={`flex flex-col md:flex-row md:items-center justify-between gap-3 ${item.active ? "" : "opacity-60"}`}
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone={item.active ? "success" : "neutral"}>
                      {item.active ? "Active" : "Paused"}
                    </Badge>
                    <Badge tone="accent">{item.scope}</Badge>
                    {item.source_pr_number ? (
                      <span className="text-xs or-mono" style={{ color: "var(--or-text-muted)" }}>
                        from PR #{item.source_pr_number}
                      </span>
                    ) : null}
                    <span className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      by @{item.author}
                    </span>
                  </div>
                  <div className="text-sm font-medium">{item.instruction}</div>
                </div>

                <div className="flex items-center gap-2 shrink-0">
                  <ToggleSwitch
                    label={`Active state for learning ${item.id}`}
                    checked={item.active}
                    onChange={(next) => void handleToggleLearning(item, next)}
                  />
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label={`Delete learning ${item.id}`}
                    onClick={() => void handleDeleteLearning(item)}
                  >
                    <Trash2 size={13} />
                  </Button>
                </div>
              </SurfaceCard>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 2: Reaction Feedback Triage */}
      {activeTab === "feedback" ? (
        <div className="space-y-4">
          <SurfaceCard className="space-y-2">
            <h3 className="text-sm font-semibold">
              Laplace-Smoothed Category Confidence Multipliers
            </h3>
            <div className="flex flex-wrap gap-2">
              {Object.entries(feedback.category_multipliers).map(([cat, mult]) => (
                <Badge
                  key={cat}
                  tone={mult > 1.02 ? "success" : mult < 0.95 ? "warning" : "neutral"}
                >
                  {cat}: {mult.toFixed(2)}x
                </Badge>
              ))}
            </div>
          </SurfaceCard>

          <div className="space-y-2.5">
            {feedback.patterns.map((pat) => (
              <SurfaceCard
                key={pat.key}
                className="flex flex-col md:flex-row md:items-center justify-between gap-3"
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-semibold or-mono">{pat.key}</span>
                    <Badge tone="neutral">{pat.category}</Badge>
                    {pat.protected_security ? (
                      <Badge tone="danger">
                        <ShieldAlert size={11} />
                        Protected Security (Non-Suppressible)
                      </Badge>
                    ) : null}
                    {pat.auto_suppressed ? (
                      <Badge tone="warning">Auto-Suppressed</Badge>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap items-center gap-3 text-xs" style={{ color: "var(--or-text-secondary)" }}>
                    <span className="inline-flex items-center gap-1 or-tabular">
                      <ThumbsUp size={12} />
                      {pat.upvotes}
                    </span>
                    <span className="inline-flex items-center gap-1 or-tabular">
                      <ThumbsDown size={12} />
                      {pat.downvotes} ({pat.distinct_downvoters} distinct)
                    </span>
                    <span className="or-tabular">
                      Approval {(pat.approval_ratio * 100).toFixed(0)}%
                    </span>
                    <span className="or-mono">
                      Multiplier {pat.confidence_multiplier.toFixed(2)}x
                    </span>
                  </div>
                </div>

                {!pat.protected_security ? (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => void handlePromotePatternToLearning(pat)}
                  >
                    Promote Suppression to Learnings
                  </Button>
                ) : null}
              </SurfaceCard>
            ))}
          </div>
        </div>
      ) : null}

      {/* Tab 3: Codebase Graph Explorer */}
      {activeTab === "graph" ? (
        <div className="grid gap-4 lg:grid-cols-[1fr_1.4fr]">
          <SurfaceCard className="space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold">Indexed AST Symbols</h3>
              <div className="flex gap-1">
                {languages.map((lang) => (
                  <Badge key={lang} tone="neutral">
                    {lang}
                  </Badge>
                ))}
              </div>
            </div>

            <div className="relative">
              <Search
                size={14}
                className="absolute left-3 top-1/2 -translate-y-1/2"
                style={{ color: "var(--or-text-muted)" }}
              />
              <input
                type="text"
                aria-label="Search CodeGraph symbols"
                value={symbolSearch}
                onChange={(ev) => setSymbolSearch(ev.target.value)}
                placeholder="Filter by symbol, file path, or language..."
                className="w-full pl-8 pr-3 py-1.5 text-xs or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  color: "var(--or-text-primary)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              />
            </div>

            <div className="space-y-1.5">
              {filteredSymbols.map((sym) => {
                const selected = sym.name === selectedSymbolName;
                return (
                  <button
                    key={sym.symbol_id}
                    type="button"
                    onClick={() => void inspectSymbolRipple(sym.name)}
                    className="w-full text-left px-3 py-2 text-xs cursor-pointer or-transition or-focus-ring"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: selected ? "var(--or-bg-elevated)" : "var(--or-bg-canvas)",
                      border: selected
                        ? "1px solid var(--or-border-strong)"
                        : "1px solid var(--or-border-subtle)",
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold or-mono">{sym.qualified_name}</span>
                      <Badge tone={selected ? "accent" : "neutral"}>{sym.kind}</Badge>
                    </div>
                    <div className="or-mono mt-0.5" style={{ color: "var(--or-text-muted)" }}>
                      {sym.path}:{sym.start_line}-{sym.end_line}
                    </div>
                  </button>
                );
              })}
            </div>
          </SurfaceCard>

          <SurfaceCard className="space-y-4">
            <div>
              <h3 className="text-sm font-semibold">
                Cross-File Ripple-Effect Graph: <code className="or-mono">{ripple.query}</code>
              </h3>
              <p className="text-xs" style={{ color: "var(--or-text-secondary)" }}>
                Multi-hop upstream callers, downstream callees, and dependent module importers used by the Bug & Architecture review agents.
              </p>
            </div>

            {ripple.definitions.map((def) => (
              <div
                key={def.symbol_id}
                className="p-3 space-y-1 text-xs"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-bg-canvas)",
                  border: "1px solid var(--or-border-subtle)",
                }}
              >
                <div className="font-semibold or-mono">{def.signature}</div>
                <div style={{ color: "var(--or-text-muted)" }}>
                  Defined in <code className="or-mono">{def.path}:{def.start_line}</code>
                  {def.error_contracts.length > 0
                    ? ` | Raises: ${def.error_contracts.join(", ")}`
                    : ""}
                </div>
              </div>
            ))}

            <div className="space-y-1.5 text-xs">
              <div className="font-semibold">
                Upstream Callers ({ripple.upstream_callers.length})
              </div>
              {ripple.upstream_callers.length === 0 ? (
                <div style={{ color: "var(--or-text-muted)" }}>
                  No upstream callers indexed.
                </div>
              ) : (
                ripple.upstream_callers.map((edge) => (
                  <div
                    key={`${edge.caller.symbol_id}-${edge.hop}`}
                    className="flex items-center justify-between px-3 py-2"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    <span className="or-mono">
                      {edge.caller.qualified_name} ({edge.caller.path}:{edge.caller.start_line})
                    </span>
                    <Badge tone="accent">Hop {edge.hop}</Badge>
                  </div>
                ))
              )}
            </div>

            <div className="space-y-1.5 text-xs">
              <div className="font-semibold">
                Downstream Callees ({ripple.downstream_callees.length})
              </div>
              {ripple.downstream_callees.length === 0 ? (
                <div style={{ color: "var(--or-text-muted)" }}>
                  No downstream intra-repo callees.
                </div>
              ) : (
                ripple.downstream_callees.map((callee) => (
                  <div
                    key={callee.symbol_id}
                    className="flex items-center justify-between px-3 py-2 or-mono"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    <span>
                      {callee.qualified_name} ({callee.path}:{callee.start_line})
                    </span>
                    <Badge tone="neutral">{callee.language}</Badge>
                  </div>
                ))
              )}
            </div>

            <div className="space-y-1.5 text-xs">
              <div className="font-semibold">
                Dependent Module Importers ({ripple.module_importers.length})
              </div>
              {ripple.module_importers.length === 0 ? (
                <div style={{ color: "var(--or-text-muted)" }}>
                  No module importers indexed.
                </div>
              ) : (
                ripple.module_importers.map((imp) => (
                  <div
                    key={`${imp.source_path}-${imp.specifier}`}
                    className="flex items-center justify-between px-3 py-2 or-mono"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: "var(--or-bg-canvas)",
                      border: "1px solid var(--or-border-subtle)",
                    }}
                  >
                    <span>{imp.source_path}</span>
                    <Badge tone="neutral">imports {imp.specifier}</Badge>
                  </div>
                ))
              )}
            </div>
          </SurfaceCard>
        </div>
      ) : null}
    </div>
  );
}
