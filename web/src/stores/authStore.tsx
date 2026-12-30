import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { ApiHttpError, apiRequest, setActiveCsrfToken } from "../lib/apiClient";
import type { AuthPrincipal, AuthStatus } from "../types/platform";

export interface AuthContextValue {
  loading: boolean;
  status: AuthStatus;
  principal: AuthPrincipal | null;
  demoMode: boolean;
  error: string | null;
  loginWithBootstrapToken: (token: string, login?: string) => Promise<boolean>;
  startGitHubOAuth: (redirectTo?: string) => Promise<void>;
  enterLocalPreviewMode: () => void;
  logout: () => Promise<void>;
  refreshPrincipal: () => Promise<void>;
}

const DEFAULT_STATUS: AuthStatus = {
  enabled: false,
  oauth_configured: false,
  bootstrap_token_configured: false,
};

const DEMO_PRINCIPAL: AuthPrincipal = {
  user: {
    user_id: "local-preview-owner",
    github_user_id: 77,
    login: "sohail-shaikh-07",
    display_name: "Sohail Shaikh",
    avatar_url: "",
    role: "owner",
    disabled: false,
    created_at: "2026-12-30T00:00:00Z",
    last_login_at: "2026-12-30T00:00:00Z",
  },
  auth_method: "cookie",
  scopes: [
    "reviews:read",
    "reviews:write",
    "settings:read",
    "settings:write",
    "analytics:read",
    "approvability:write",
    "security:read",
    "admin:manage",
  ],
};

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({
  children,
  initialDemoMode = false,
}: {
  children: ReactNode;
  initialDemoMode?: boolean;
}) {
  const [loading, setLoading] = useState<boolean>(!initialDemoMode);
  const [status, setStatus] = useState<AuthStatus>(DEFAULT_STATUS);
  const [principal, setPrincipal] = useState<AuthPrincipal | null>(
    initialDemoMode ? DEMO_PRINCIPAL : null,
  );
  const [demoMode, setDemoMode] = useState<boolean>(initialDemoMode);
  const [error, setError] = useState<string | null>(null);

  const refreshPrincipal = useCallback(async () => {
    setError(null);
    try {
      const authStatus = await apiRequest<AuthStatus>("/api/v1/auth/status");
      setStatus(authStatus);
      if (!authStatus.enabled) {
        setPrincipal(DEMO_PRINCIPAL);
        setDemoMode(true);
        setLoading(false);
        return;
      }
      const me = await apiRequest<AuthPrincipal>("/api/v1/auth/me");
      setActiveCsrfToken(me.csrf_token ?? null);
      setPrincipal(me);
      setDemoMode(false);
    } catch (err) {
      if (err instanceof ApiHttpError && err.status === 401) {
        setActiveCsrfToken(null);
        setPrincipal(null);
        setDemoMode(false);
      } else {
        // Offline standalone UI preview fallback
        setPrincipal(DEMO_PRINCIPAL);
        setDemoMode(true);
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!initialDemoMode) {
      void refreshPrincipal();
    }
  }, [initialDemoMode, refreshPrincipal]);

  const loginWithBootstrapToken = useCallback(
    async (token: string, login = "operator"): Promise<boolean> => {
      setError(null);
      try {
        const res = await apiRequest<{
          user: AuthPrincipal["user"];
          csrf_token: string;
        }>("/api/v1/auth/token-login", {
          method: "POST",
          body: JSON.stringify({ token, login }),
        });
        setActiveCsrfToken(res.csrf_token);
        await refreshPrincipal();
        return true;
      } catch (err) {
        setError(err instanceof ApiHttpError ? err.detail : "Operator sign-in failed.");
        return false;
      }
    },
    [refreshPrincipal],
  );

  const startGitHubOAuth = useCallback(async (redirectTo = "/") => {
    setError(null);
    try {
      const data = await apiRequest<{ authorization_url: string }>(
        `/api/v1/auth/github/login?redirect_to=${encodeURIComponent(redirectTo)}`,
      );
      window.location.assign(data.authorization_url);
    } catch (err) {
      setError(
        err instanceof ApiHttpError ? err.detail : "Unable to start GitHub OAuth sign-in.",
      );
    }
  }, []);

  const enterLocalPreviewMode = useCallback(() => {
    setError(null);
    setPrincipal(DEMO_PRINCIPAL);
    setDemoMode(true);
  }, []);

  const logout = useCallback(async () => {
    setError(null);
    if (!demoMode) {
      try {
        await apiRequest("/api/v1/auth/logout", { method: "POST" });
      } catch {
        // clear local state regardless
      }
    }
    setActiveCsrfToken(null);
    setPrincipal(null);
    setDemoMode(false);
  }, [demoMode]);

  const value = useMemo<AuthContextValue>(
    () => ({
      loading,
      status,
      principal,
      demoMode,
      error,
      loginWithBootstrapToken,
      startGitHubOAuth,
      enterLocalPreviewMode,
      logout,
      refreshPrincipal,
    }),
    [
      loading,
      status,
      principal,
      demoMode,
      error,
      loginWithBootstrapToken,
      startGitHubOAuth,
      enterLocalPreviewMode,
      logout,
      refreshPrincipal,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}
