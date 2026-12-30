import {
  Activity,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  GitPullRequest,
  KeyRound,
  LogOut,
  Moon,
  Network,
  Pause,
  Play,
  Radio,
  Search,
  Settings2,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
  Sun,
  UserCog,
} from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { PLATFORM_NAV_ITEMS, parseNavHash } from "../../lib/navigation";
import { useAuth } from "../../stores/authStore";
import { useLiveEvents } from "../../stores/liveStore";
import type { NavSectionId, ThemeMode } from "../../types/platform";
import {
  Badge,
  Button,
  KbdShortcut,
  StatusDot,
  SurfaceCard,
  ToggleSwitch,
} from "../ui/Primitives";
import { CommandPalette } from "./CommandPalette";

const NAV_ICONS: Record<NavSectionId, ReactNode> = {
  inbox: <GitPullRequest size={16} />,
  "code-review": <SlidersHorizontal size={16} />,
  approvability: <CheckCircle2 size={15} />,
  security: <ShieldAlert size={16} />,
  status: <Sparkles size={16} />,
  learnings: <Network size={16} />,
  workspace: <Settings2 size={16} />,
  personal: <UserCog size={16} />,
};

export function AppShell({
  customSectionRenderer,
}: {
  customSectionRenderer?: (section: NavSectionId) => ReactNode | null;
}) {
  const { principal, demoMode, logout } = useAuth();
  const {
    connectionState,
    events,
    paused,
    togglePaused,
    repositoryFilter,
    setRepositoryFilter,
  } = useLiveEvents();

  const [activeSection, setActiveSection] = useState<NavSectionId>(() =>
    parseNavHash(window.location.hash),
  );
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(false);
  const [paletteOpen, setPaletteOpen] = useState<boolean>(false);
  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [theme, setTheme] = useState<ThemeMode>(() => {
    const saved = window.localStorage.getItem("openrabbit-theme");
    return saved === "light" ? "light" : "dark";
  });

  // Preview control demo state inside the shell overview
  const [mixedToggleState, setMixedToggleState] = useState<boolean | "mixed">("mixed");

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    window.localStorage.setItem("openrabbit-theme", theme);
  }, [theme]);

  useEffect(() => {
    const onHashChange = () => {
      setActiveSection(parseNavHash(window.location.hash));
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        setPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const navigateTo = (section: NavSectionId) => {
    setActiveSection(section);
    window.history.replaceState(null, "", `#${section}`);
  };

  const toggleTheme = () => {
    setTheme((prev) => (prev === "dark" ? "light" : "dark"));
  };

  const currentNavMeta = useMemo(
    () =>
      PLATFORM_NAV_ITEMS.find((item) => item.id === activeSection) ?? PLATFORM_NAV_ITEMS[1]!,
    [activeSection],
  );

  const primaryItems = useMemo(
    () => PLATFORM_NAV_ITEMS.filter((item) => item.group === "primary"),
    [],
  );
  const governanceItems = useMemo(
    () => PLATFORM_NAV_ITEMS.filter((item) => item.group === "governance"),
    [],
  );

  const sseTone: "live" | "warning" | "offline" =
    connectionState === "live"
      ? "live"
      : connectionState === "connecting" || connectionState === "reconnecting"
        ? "warning"
        : "offline";

  const customView = customSectionRenderer ? customSectionRenderer(activeSection) : null;

  return (
    <div
      className="flex h-screen w-full overflow-hidden"
      style={{ backgroundColor: "var(--or-bg-canvas)", color: "var(--or-text-primary)" }}
    >
      {/* Left Navigation Rail */}
      <aside
        aria-label="Primary navigation"
        className={`flex h-full flex-col justify-between shrink-0 or-transition ${
          sidebarCollapsed ? "w-16" : "w-64"
        }`}
        style={{
          backgroundColor: "var(--or-bg-rail)",
          borderRight: "1px solid var(--or-border-subtle)",
        }}
      >
        <div className="flex flex-col gap-4 p-3">
          {/* Brand Header */}
          <div className="flex items-center justify-between px-1 py-1">
            <div className="flex items-center gap-2.5 min-w-0">
              <div
                className="flex h-7 w-7 shrink-0 items-center justify-center font-bold text-xs"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-accent)",
                  color: "#ffffff",
                }}
              >
                OR
              </div>
              {!sidebarCollapsed ? (
                <div className="min-w-0">
                  <div className="text-sm font-semibold tracking-tight truncate">
                    OpenRabbit
                  </div>
                  <div
                    className="text-[11px] truncate or-mono"
                    style={{ color: "var(--or-text-muted)" }}
                  >
                    v2.4 Platform
                  </div>
                </div>
              ) : null}
            </div>
            <button
              type="button"
              aria-label={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
              onClick={() => setSidebarCollapsed((prev) => !prev)}
              className="p-1 cursor-pointer or-focus-ring"
              style={{
                borderRadius: "6px",
                color: "var(--or-text-muted)",
                backgroundColor: "transparent",
                border: "none",
              }}
            >
              {sidebarCollapsed ? <ChevronRight size={15} /> : <ChevronLeft size={15} />}
            </button>
          </div>

          {/* Primary Platform Views */}
          <nav aria-label="Platform sections" className="space-y-1">
            {primaryItems.map((item) => {
              const selected = item.id === activeSection;
              const indented = Boolean(item.parentId) && !sidebarCollapsed;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => navigateTo(item.id)}
                  aria-current={selected ? "page" : undefined}
                  title={sidebarCollapsed ? item.label : undefined}
                  className={`flex w-full items-center justify-between gap-2 py-2 text-sm cursor-pointer or-transition or-focus-ring ${
                    indented ? "pl-7 pr-2.5" : "px-2.5"
                  }`}
                  style={{
                    borderRadius: "8px",
                    backgroundColor: selected ? "var(--or-bg-elevated)" : "transparent",
                    color: selected ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                    border: selected
                      ? "1px solid var(--or-border-strong)"
                      : "1px solid transparent",
                  }}
                >
                  <span className="flex items-center gap-2.5 min-w-0">
                    <span
                      style={{
                        color: selected ? "var(--or-accent-hover)" : "var(--or-text-muted)",
                      }}
                    >
                      {NAV_ICONS[item.id]}
                    </span>
                    {!sidebarCollapsed ? (
                      <span className="truncate font-medium">{item.label}</span>
                    ) : null}
                  </span>
                  {!sidebarCollapsed && item.badgeText ? (
                    <Badge tone={item.badgeTone ?? "neutral"}>{item.badgeText}</Badge>
                  ) : null}
                </button>
              );
            })}
          </nav>
        </div>

        {/* Bottom Governance & Appearance Rail */}
        <div
          className="flex flex-col gap-1.5 p-3"
          style={{ borderTop: "1px solid var(--or-border-subtle)" }}
        >
          {governanceItems.map((item) => {
            const selected = item.id === activeSection;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => navigateTo(item.id)}
                aria-current={selected ? "page" : undefined}
                title={sidebarCollapsed ? item.label : undefined}
                className="flex w-full items-center gap-2.5 px-2.5 py-2 text-sm cursor-pointer or-transition or-focus-ring"
                style={{
                  borderRadius: "8px",
                  backgroundColor: selected ? "var(--or-bg-elevated)" : "transparent",
                  color: selected ? "var(--or-text-primary)" : "var(--or-text-secondary)",
                  border: selected
                    ? "1px solid var(--or-border-strong)"
                    : "1px solid transparent",
                }}
              >
                <span style={{ color: "var(--or-text-muted)" }}>{NAV_ICONS[item.id]}</span>
                {!sidebarCollapsed ? (
                  <span className="truncate font-medium">{item.label}</span>
                ) : null}
              </button>
            );
          })}

          <button
            type="button"
            onClick={toggleTheme}
            aria-label="Toggle appearance theme"
            className="flex w-full items-center justify-between px-2.5 py-2 text-sm cursor-pointer or-transition or-focus-ring"
            style={{
              borderRadius: "8px",
              backgroundColor: "transparent",
              color: "var(--or-text-secondary)",
              border: "1px solid transparent",
            }}
          >
            <span className="flex items-center gap-2.5">
              {theme === "dark" ? <Moon size={16} /> : <Sun size={16} />}
              {!sidebarCollapsed ? <span className="font-medium">Appearance</span> : null}
            </span>
            {!sidebarCollapsed ? (
              <span className="text-xs capitalize" style={{ color: "var(--or-text-muted)" }}>
                {theme}
              </span>
            ) : null}
          </button>

          {/* Signed-in Principal Card */}
          {principal ? (
            <div
              className="mt-1 flex items-center justify-between gap-2 px-2.5 py-2"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-surface)",
                border: "1px solid var(--or-border-subtle)",
              }}
            >
              <div className="min-w-0">
                <div className="text-xs font-semibold truncate">
                  @{principal.user.login}
                </div>
                {!sidebarCollapsed ? (
                  <div className="flex items-center gap-1.5 mt-0.5">
                    <Badge tone="accent">{principal.user.role}</Badge>
                    {demoMode ? <Badge tone="warning">preview</Badge> : null}
                  </div>
                ) : null}
              </div>
              {!sidebarCollapsed ? (
                <button
                  type="button"
                  aria-label="Sign out"
                  onClick={() => void logout()}
                  className="p-1.5 cursor-pointer or-focus-ring"
                  style={{
                    borderRadius: "6px",
                    backgroundColor: "transparent",
                    color: "var(--or-text-muted)",
                    border: "none",
                  }}
                >
                  <LogOut size={14} />
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
      </aside>

      {/* Main Content Workspace */}
      <div className="flex flex-1 flex-col min-w-0 overflow-hidden">
        {/* Top Header Bar */}
        <header
          className="flex h-14 shrink-0 items-center justify-between gap-4 px-6"
          style={{
            backgroundColor: "var(--or-bg-rail)",
            borderBottom: "1px solid var(--or-border-subtle)",
          }}
        >
          <div className="flex items-center gap-3 min-w-0">
            <h1 className="text-base font-semibold tracking-tight m-0 truncate">
              {currentNavMeta.label}
            </h1>
            <span
              className="hidden md:inline text-xs truncate"
              style={{ color: "var(--or-text-muted)" }}
            >
              {currentNavMeta.shortDescription}
            </span>
          </div>

          <div className="flex items-center gap-2.5 shrink-0">
            {/* Command Palette Trigger */}
            <Button
              variant="secondary"
              size="sm"
              onClick={() => setPaletteOpen(true)}
              aria-label="Open command palette"
            >
              <Search size={13} />
              <span className="hidden sm:inline">Jump to...</span>
              <KbdShortcut keys="Ctrl+K" />
            </Button>

            {/* Live SSE Stream Pill */}
            <button
              type="button"
              onClick={() => setDrawerOpen((prev) => !prev)}
              aria-expanded={drawerOpen}
              aria-label="Toggle live SSE activity feed"
              className="inline-flex items-center gap-2 px-2.5 py-1.5 text-xs font-medium cursor-pointer or-tabular or-transition or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-surface)",
                border: "1px solid var(--or-border-subtle)",
                color: "var(--or-text-secondary)",
              }}
            >
              <StatusDot tone={sseTone} pulse={connectionState === "live"} />
              <span className="capitalize">{connectionState}</span>
              <Badge tone="neutral">{events.length}</Badge>
            </button>
          </div>
        </header>

        {/* Active View + Optional Live SSE Drawer */}
        <div className="flex flex-1 min-h-0 overflow-hidden">
          <main className="flex-1 overflow-y-auto p-6">
            {customView ?? (
              <div className="mx-auto max-w-6xl space-y-6">
                {/* Workspace Section Summary Banner */}
                <SurfaceCard className="flex flex-col md:flex-row md:items-center md:justify-between gap-4">
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-semibold">{currentNavMeta.label}</span>
                      {currentNavMeta.badgeText ? (
                        <Badge tone={currentNavMeta.badgeTone ?? "accent"}>
                          {currentNavMeta.badgeText}
                        </Badge>
                      ) : null}
                    </div>
                    <p className="text-sm m-0" style={{ color: "var(--or-text-secondary)" }}>
                      {currentNavMeta.shortDescription}
                    </p>
                  </div>
                  <div className="flex items-center gap-3 shrink-0">
                    <span className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Multi-Repo Mixed Toggle
                    </span>
                    <ToggleSwitch
                      checked={mixedToggleState}
                      onChange={(next) => setMixedToggleState(next)}
                      label="Preview multi-repo governance state"
                    />
                    <Badge tone={mixedToggleState === "mixed" ? "mixed" : "accent"}>
                      {mixedToggleState === "mixed"
                        ? "Mixed (24 repos)"
                        : mixedToggleState
                          ? "Enabled"
                          : "Disabled"}
                    </Badge>
                  </div>
                </SurfaceCard>

                {/* Platform Architecture Metrics Grid */}
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
                  <SurfaceCard className="space-y-1.5">
                    <div
                      className="text-xs font-medium"
                      style={{ color: "var(--or-text-secondary)" }}
                    >
                      Connected Stream
                    </div>
                    <div className="text-2xl font-semibold or-tabular flex items-center gap-2">
                      <Radio size={18} style={{ color: "var(--or-status-ok)" }} />
                      <span className="capitalize">{connectionState}</span>
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      `/api/v1/events/stream` SSE bus
                    </div>
                  </SurfaceCard>

                  <SurfaceCard className="space-y-1.5">
                    <div
                      className="text-xs font-medium"
                      style={{ color: "var(--or-text-secondary)" }}
                    >
                      Quality Gate Standard
                    </div>
                    <div className="text-2xl font-semibold or-tabular">Grade A</div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      OWASP Top 10 / CWE / SOC2 mapped
                    </div>
                  </SurfaceCard>

                  <SurfaceCard className="space-y-1.5">
                    <div
                      className="text-xs font-medium"
                      style={{ color: "var(--or-text-secondary)" }}
                    >
                      DORA Delivery Tier
                    </div>
                    <div className="text-2xl font-semibold or-tabular">ELITE</div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      Lead time &lt; 24h, CFR 0.0%
                    </div>
                  </SurfaceCard>

                  <SurfaceCard className="space-y-1.5">
                    <div
                      className="text-xs font-medium"
                      style={{ color: "var(--or-text-secondary)" }}
                    >
                      RBAC &amp; Session Scope
                    </div>
                    <div className="text-2xl font-semibold uppercase or-tabular flex items-center gap-2">
                      <KeyRound size={18} style={{ color: "var(--or-accent-hover)" }} />
                      {principal?.user.role ?? "guest"}
                    </div>
                    <div className="text-xs" style={{ color: "var(--or-text-muted)" }}>
                      {principal?.scopes.length ?? 0} active permission scopes
                    </div>
                  </SurfaceCard>
                </div>

                {/* Live Real-Time Event Feed Table */}
                <SurfaceCard className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center gap-2">
                      <Activity size={16} style={{ color: "var(--or-accent-hover)" }} />
                      <h2 className="text-sm font-semibold m-0">
                        Live Platform Telemetry Stream
                      </h2>
                    </div>
                    <div className="flex items-center gap-2">
                      <input
                        type="text"
                        value={repositoryFilter ?? ""}
                        onChange={(ev) =>
                          setRepositoryFilter(ev.target.value.trim() || null)
                        }
                        placeholder="Filter owner/repo..."
                        aria-label="Filter live events by repository"
                        className="px-2.5 py-1 text-xs or-mono or-focus-ring"
                        style={{
                          borderRadius: "8px",
                          backgroundColor: "var(--or-bg-canvas)",
                          color: "var(--or-text-primary)",
                          border: "1px solid var(--or-border-subtle)",
                        }}
                      />
                      <Button variant="secondary" size="sm" onClick={togglePaused}>
                        {paused ? <Play size={13} /> : <Pause size={13} />}
                        {paused ? "Resume" : "Pause"}
                      </Button>
                    </div>
                  </div>

                  <div className="divide-y" style={{ borderColor: "var(--or-border-subtle)" }}>
                    {events.length === 0 ? (
                      <div
                        className="py-8 text-center text-sm"
                        style={{ color: "var(--or-text-muted)" }}
                      >
                        Listening for real-time webhook, review, and Check Run events...
                      </div>
                    ) : (
                      events.slice(0, 12).map((evt) => (
                        <div
                          key={evt.event_id}
                          className="flex flex-wrap items-center justify-between gap-3 py-2.5 text-xs"
                        >
                          <div className="flex items-center gap-2.5 min-w-0">
                            <Badge tone="accent">{evt.event_type}</Badge>
                            {evt.repository ? (
                              <span className="or-mono font-medium truncate">
                                {evt.repository}
                              </span>
                            ) : null}
                            <span
                              className="or-mono truncate"
                              style={{ color: "var(--or-text-secondary)" }}
                            >
                              {JSON.stringify(evt.payload)}
                            </span>
                          </div>
                          <span
                            className="or-mono shrink-0"
                            style={{ color: "var(--or-text-muted)" }}
                          >
                            {evt.timestamp}
                          </span>
                        </div>
                      ))
                    )}
                  </div>
                </SurfaceCard>
              </div>
            )}
          </main>

          {/* Collapsible Right Live Drawer */}
          {drawerOpen ? (
            <aside
              aria-label="Live SSE event drawer"
              className="w-80 shrink-0 overflow-y-auto p-4 space-y-3"
              style={{
                backgroundColor: "var(--or-bg-rail)",
                borderLeft: "1px solid var(--or-border-subtle)",
              }}
            >
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold uppercase tracking-wider">
                  Live SSE Stream
                </span>
                <Button variant="ghost" size="sm" onClick={togglePaused}>
                  {paused ? "Resume" : "Pause"}
                </Button>
              </div>
              {events.map((evt) => (
                <div
                  key={evt.event_id}
                  className="p-3 space-y-1 text-xs"
                  style={{
                    borderRadius: "8px",
                    backgroundColor: "var(--or-bg-surface)",
                    border: "1px solid var(--or-border-subtle)",
                  }}
                >
                  <div className="flex items-center justify-between gap-2">
                    <Badge tone="accent">{evt.event_type}</Badge>
                    <span className="or-mono" style={{ color: "var(--or-text-muted)" }}>
                      #{evt.sequence}
                    </span>
                  </div>
                  {evt.repository ? (
                    <div className="or-mono font-medium">{evt.repository}</div>
                  ) : null}
                  <div
                    className="or-mono break-all"
                    style={{ color: "var(--or-text-secondary)" }}
                  >
                    {JSON.stringify(evt.payload)}
                  </div>
                </div>
              ))}
            </aside>
          ) : null}
        </div>
      </div>

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onNavigate={navigateTo}
        theme={theme}
        onToggleTheme={toggleTheme}
        streamPaused={paused}
        onToggleStreamPaused={togglePaused}
      />
    </div>
  );
}
