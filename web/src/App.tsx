import { AppShell } from "./components/shell/AppShell";
import { LoginGate } from "./components/shell/LoginGate";
import { AuthProvider, useAuth } from "./stores/authStore";
import { LiveEventsProvider } from "./stores/liveStore";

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
      <AppShell />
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
