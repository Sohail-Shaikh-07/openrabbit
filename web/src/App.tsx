import { StatusDoraAnalyticsView } from "./components/analytics/StatusDoraAnalyticsView";
import { ApprovabilityCenterView } from "./components/approvability/ApprovabilityCenterView";
import { InboxWorkspace } from "./components/inbox/InboxWorkspace";
import { LearningsGraphExplorerView } from "./components/learnings/LearningsGraphExplorerView";
import { SecurityQualityDashboardView } from "./components/security/SecurityQualityDashboardView";
import { MultiRepoSettingsView } from "./components/settings/MultiRepoSettingsView";
import { PersonalSettingsView } from "./components/settings/PersonalSettingsView";
import { WorkspaceConnectionsView } from "./components/settings/WorkspaceConnectionsView";
import { AppShell } from "./components/shell/AppShell";
import { LoginGate } from "./components/shell/LoginGate";
import { AuthProvider, useAuth } from "./stores/authStore";
import { LiveEventsProvider } from "./stores/liveStore";
import type { NavSectionId } from "./types/platform";

function renderPlatformSection(section: NavSectionId) {
  if (section === "inbox") {
    return <InboxWorkspace />;
  }
  if (section === "code-review") {
    return <MultiRepoSettingsView />;
  }
  if (section === "approvability") {
    return <ApprovabilityCenterView />;
  }
  if (section === "security") {
    return <SecurityQualityDashboardView />;
  }
  if (section === "status") {
    return <StatusDoraAnalyticsView />;
  }
  if (section === "learnings") {
    return <LearningsGraphExplorerView />;
  }
  if (section === "personal") {
    return <PersonalSettingsView />;
  }
  if (section === "workspace") {
    return <WorkspaceConnectionsView />;
  }
  return null;
}

function PlatformRoot() {
  const { loading, principal, demoMode } = useAuth();

  if (loading) {
    return (
      <div
        className="flex h-screen items-center justify-center text-sm"
        style={{ backgroundColor: "var(--or-bg-canvas)", color: "var(--or-text-secondary)" }}
      >
        Initializing OpenRabbit workspace...
      </div>
    );
  }

  if (!principal) {
    return <LoginGate />;
  }

  return (
    <LiveEventsProvider enabled={Boolean(principal)} demoMode={demoMode}>
      <AppShell customSectionRenderer={renderPlatformSection} />
    </LiveEventsProvider>
  );
}

export function App({ initialDemoMode = false }: { initialDemoMode?: boolean }) {
  return (
    <AuthProvider initialDemoMode={initialDemoMode}>
      <PlatformRoot />
    </AuthProvider>
  );
}
