import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("WorkspaceConnectionsView (OP-211)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#workspace";
  });

  it("updates model provider, adds a shared workspace MCP server, and configures scheduled digests", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByRole("heading", { name: "Workspace Profile" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Slug: openrabbit-reviewer")).toBeInTheDocument();

    // Switch Model Provider from Ollama -> Anthropic Claude
    const providerSelect = screen.getByLabelText("Model Provider") as HTMLSelectElement;
    expect(providerSelect.value).toBe("ollama");
    fireEvent.change(providerSelect, { target: { value: "anthropic" } });
    fireEvent.click(screen.getByRole("button", { name: /Save Model Provider/i }));
    expect(
      screen.getByText(/Updated active model provider to 'anthropic'/i),
    ).toBeInTheDocument();

    // Add Shared Workspace MCP server
    fireEvent.change(screen.getByLabelText("Workspace MCP name"), {
      target: { value: "sentry-workspace" },
    });
    fireEvent.change(screen.getByLabelText("Workspace MCP URL"), {
      target: { value: "https://mcp.sentry.example/mcp" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Add$/i }));
    expect(screen.getByText("sentry-workspace")).toBeInTheDocument();

    // Save Digest cadence
    fireEvent.change(screen.getByLabelText("Digest Cadence"), {
      target: { value: "daily" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Save Digests/i }));
    expect(
      screen.getByText("Saved scheduled DORA & Executive Status digest configuration."),
    ).toBeInTheDocument();
  });

  it("mints a one-time scoped or_live_... API key, revokes a key, and updates member RBAC role", () => {
    render(<App initialDemoMode />);

    fireEvent.change(screen.getByLabelText("New API key name"), {
      target: { value: "Nightly DORA Exporter" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "security:read" }));
    fireEvent.click(screen.getByRole("button", { name: /Generate API Key/i }));

    expect(screen.getByText("One-time API Key Secret")).toBeInTheDocument();
    expect(screen.getByText("Nightly DORA Exporter")).toBeInTheDocument();

    // Revoke existing seeded key
    fireEvent.click(
      screen.getByRole("button", {
        name: "Revoke API key GitHub Actions Quality Gate Runner",
      }),
    );
    expect(screen.getByText("Revoked")).toBeInTheDocument();

    // Update member RBAC role
    const roleSelect = screen.getByLabelText("Role for alex-sec") as HTMLSelectElement;
    expect(roleSelect.value).toBe("reviewer");
    fireEvent.change(roleSelect, { target: { value: "admin" } });
    expect(roleSelect.value).toBe("admin");
  });
});
