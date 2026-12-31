import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("LearningsGraphExplorerView (OP-217)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#learnings";
  });

  it("creates, pauses, filters, and deletes repository review learnings", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByRole("heading", {
        name: "Memory, Reaction Learning & CodeGraph (Sohail-Shaikh-07/openrabbit)",
      }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("New learning instruction"), {
      target: { value: "Prefer async with httpx.AsyncClient over sync requests." },
    });
    fireEvent.change(screen.getByLabelText("Learning path scope"), {
      target: { value: "src/github_/**" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Add Learning/i }));

    expect(
      screen.getByText("Prefer async with httpx.AsyncClient over sync requests."),
    ).toBeInTheDocument();
    expect(screen.getByText("src/github_/**")).toBeInTheDocument();

    // Pause learning #1 and filter to Active learnings only
    fireEvent.click(
      screen.getByRole("switch", { name: "Active state for learning 1" }),
    );
    fireEvent.click(
      screen.getByRole("switch", { name: "Show active learnings only" }),
    );
    expect(
      screen.queryByText(/Always wrap sqlite3\.connect calls/i),
    ).not.toBeInTheDocument();

    // Delete learning #2
    fireEvent.click(screen.getByRole("button", { name: "Delete learning 2" }));
    expect(screen.getByText("Removed learning #2.")).toBeInTheDocument();
  });

  it("triages reaction feedback multipliers and explores CodeGraph multi-hop callers and callees", () => {
    render(<App initialDemoMode />);

    // Reaction Feedback Triage tab -> SEC001 is Protected Security, style rule can be promoted
    fireEvent.click(screen.getByRole("tab", { name: /Reaction Feedback Triage/i }));
    expect(
      screen.getByText("Protected Security (Non-Suppressible)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Auto-Suppressed")).toBeInTheDocument();

    fireEvent.click(
      screen.getAllByRole("button", {
        name: "Promote Suppression to Learnings",
      })[0]!,
    );
    expect(
      screen.getByText(/Promoted .* into active repository learnings/i),
    ).toBeInTheDocument();

    // Codebase Graph Explorer tab -> shows 2-hop upstream callers and downstream callees
    fireEvent.click(screen.getByRole("tab", { name: /Codebase Graph Explorer/i }));
    expect(
      screen.getByText(/PlatformAuthRuntime\.authenticate_request \(src\/api\/v1\/auth_routes\.py:92\)/),
    ).toBeInTheDocument();
    expect(screen.getByText("Hop 2")).toBeInTheDocument();
    expect(
      screen.getByText(/derive_csrf_token \(src\/api\/auth\.py:185\)/),
    ).toBeInTheDocument();

    // Click evaluate_quality_gate in symbol list -> updates ripple view
    fireEvent.click(screen.getByRole("button", { name: /evaluate_quality_gate/i }));
    expect(screen.getByText("src/api/v1/security_routes.py")).toBeInTheDocument();
  });
});
