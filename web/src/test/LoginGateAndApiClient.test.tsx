import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import {
  ApiHttpError,
  apiRequest,
  getActiveCsrfToken,
  setActiveCsrfToken,
} from "../lib/apiClient";
import { parseNavHash } from "../lib/navigation";

describe("LoginGate, apiClient, and navigation coverage (OP-218)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "";
    setActiveCsrfToken(null);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    setActiveCsrfToken(null);
  });

  it("parses valid and fallback navigation hashes deterministically", () => {
    expect(parseNavHash("#inbox")).toBe("inbox");
    expect(parseNavHash("#/approvability")).toBe("approvability");
    expect(parseNavHash("#SECURITY")).toBe("security");
    expect(parseNavHash("#unknown-route")).toBe("code-review");
    expect(parseNavHash("")).toBe("code-review");
  });

  it("attaches X-OpenRabbit-CSRF on mutating calls and parses ApiHttpError details", async () => {
    setActiveCsrfToken("csrf-unit-789");
    expect(getActiveCsrfToken()).toBe("csrf-unit-789");

    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    const res = await apiRequest<{ ok: boolean }>("/api/v1/test", {
      method: "POST",
      body: JSON.stringify({ hello: "world" }),
    });
    expect(res.ok).toBe(true);
    const [, calledInit] = fetchMock.mock.calls[0]!;
    const headers = calledInit?.headers as Headers;
    expect(headers.get("X-OpenRabbit-CSRF")).toBe("csrf-unit-789");
    expect(headers.get("Content-Type")).toBe("application/json");

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Invalid operator token." }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      }),
    );

    await expect(apiRequest("/api/v1/auth/me")).rejects.toMatchObject({
      status: 401,
      detail: "Invalid operator token.",
    } satisfies Partial<ApiHttpError>);
  });

  it("renders LoginGate on 401, displays token error, and enters Read-Only Preview", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/auth/status")) {
        return new Response(
          JSON.stringify({
            enabled: true,
            oauth_configured: true,
            bootstrap_token_configured: true,
          }),
          { status: 200 },
        );
      }
      if (url.endsWith("/api/v1/auth/me")) {
        return new Response(
          JSON.stringify({ detail: "Session required." }),
          { status: 401 },
        );
      }
      if (url.endsWith("/api/v1/auth/token-login")) {
        return new Response(
          JSON.stringify({ detail: "Bootstrap token mismatch." }),
          { status: 403 },
        );
      }
      return new Response(JSON.stringify({ events: [] }), { status: 200 });
    });

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("OpenRabbit Platform")).toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: /Continue with GitHub/i }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Bootstrap operator token"), {
      target: { value: "wrong-token" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: /Sign in with Operator Token/i }),
    );

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("Bootstrap token mismatch.");
    });

    fireEvent.click(
      screen.getByRole("button", { name: /Explore Read-Only Preview/i }),
    );
    expect(
      screen.getByRole("navigation", { name: "Platform sections" }),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalled();
  });
});
