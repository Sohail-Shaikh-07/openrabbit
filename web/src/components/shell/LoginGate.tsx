import { KeyRound, ShieldCheck } from "lucide-react";
import { useState, type FormEvent } from "react";
import { useAuth } from "../../stores/authStore";
import { Badge, Button, SurfaceCard } from "../ui/Primitives";

export function LoginGate() {
  const {
    status,
    error,
    loginWithBootstrapToken,
    startGitHubOAuth,
    enterLocalPreviewMode,
  } = useAuth();
  const [login, setLogin] = useState("operator");
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const handleBootstrapSubmit = async (ev: FormEvent) => {
    ev.preventDefault();
    if (!token.trim()) {
      return;
    }
    setSubmitting(true);
    try {
      await loginWithBootstrapToken(token.trim(), login.trim() || "operator");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="min-h-screen flex items-center justify-center p-6"
      style={{ backgroundColor: "var(--or-bg-canvas)" }}
    >
      <SurfaceCard className="w-full max-w-md space-y-6">
        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2.5">
              <div
                className="flex h-8 w-8 items-center justify-center font-bold text-sm"
                style={{
                  borderRadius: "8px",
                  backgroundColor: "var(--or-accent)",
                  color: "#ffffff",
                }}
              >
                OR
              </div>
              <span className="text-base font-semibold tracking-tight">
                OpenRabbit Platform
              </span>
            </div>
            <Badge tone="accent">Self-Hosted v2.4</Badge>
          </div>
          <p className="text-sm m-0" style={{ color: "var(--or-text-secondary)" }}>
            Sign in with GitHub OAuth (PKCE S256) or your local self-hosted bootstrap
            operator token.
          </p>
        </div>

        {error ? (
          <div
            role="alert"
            className="px-3 py-2.5 text-xs"
            style={{
              borderRadius: "8px",
              backgroundColor: "var(--or-status-danger-soft)",
              color: "var(--or-status-danger)",
              border: "1px solid rgba(239, 68, 68, 0.35)",
            }}
          >
            {error}
          </div>
        ) : null}

        {status.oauth_configured ? (
          <Button
            variant="primary"
            className="w-full"
            onClick={() => void startGitHubOAuth(window.location.pathname + window.location.hash)}
          >
            <ShieldCheck size={16} />
            Continue with GitHub
          </Button>
        ) : null}

        <form onSubmit={(ev) => void handleBootstrapSubmit(ev)} className="space-y-3">
          <div>
            <label
              htmlFor="or-operator-login"
              className="block text-xs font-medium mb-1"
              style={{ color: "var(--or-text-secondary)" }}
            >
              Operator handle
            </label>
            <input
              id="or-operator-login"
              type="text"
              value={login}
              onChange={(ev) => setLogin(ev.target.value)}
              className="w-full px-3 py-2 text-sm or-focus-ring"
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
              htmlFor="or-bootstrap-token"
              className="block text-xs font-medium mb-1"
              style={{ color: "var(--or-text-secondary)" }}
            >
              Bootstrap operator token
            </label>
            <input
              id="or-bootstrap-token"
              type="password"
              value={token}
              onChange={(ev) => setToken(ev.target.value)}
              placeholder="OPENRABBIT_PLATFORM_BOOTSTRAP_TOKEN"
              className="w-full px-3 py-2 text-sm or-mono or-focus-ring"
              style={{
                borderRadius: "8px",
                backgroundColor: "var(--or-bg-canvas)",
                color: "var(--or-text-primary)",
                border: "1px solid var(--or-border-subtle)",
              }}
            />
          </div>
          <Button
            type="submit"
            variant={status.oauth_configured ? "secondary" : "primary"}
            className="w-full"
            disabled={submitting || !token.trim()}
          >
            <KeyRound size={15} />
            {submitting ? "Verifying..." : "Sign in with Operator Token"}
          </Button>
        </form>

        <div
          className="pt-3 flex items-center justify-between text-xs"
          style={{ borderTop: "1px solid var(--or-border-subtle)" }}
        >
          <span style={{ color: "var(--or-text-muted)" }}>Local UI preview</span>
          <Button variant="ghost" size="sm" onClick={enterLocalPreviewMode}>
            Explore Read-Only Preview
          </Button>
        </div>
      </SurfaceCard>
    </div>
  );
}
