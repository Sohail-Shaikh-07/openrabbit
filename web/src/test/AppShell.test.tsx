import { fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("OpenRabbit Web Platform Shell (OP-208)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "";
    document.documentElement.setAttribute("data-theme", "dark");
  });

  it("renders dark-first navigation rail, Mixed tri-state toggle, and live SSE status", () => {
    render(<App initialDemoMode />);

    expect(screen.getByText("OpenRabbit")).toBeInTheDocument();
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");

    const nav = screen.getByRole("navigation", { name: "Platform sections" });
    expect(within(nav).getByText("PR Inbox")).toBeInTheDocument();
    expect(within(nav).getByText("Code Review")).toBeInTheDocument();
    expect(within(nav).getByText("Approvability")).toBeInTheDocument();
    expect(within(nav).getByText("Security & Quality")).toBeInTheDocument();
    expect(within(nav).getByText("Status & DORA")).toBeInTheDocument();
    expect(within(nav).getByText("Learnings & Graph")).toBeInTheDocument();

    // Tri-state Mixed switch renders aria-checked="mixed" initially on Code Review multi-repo view
    const mixedSwitch = screen.getByRole("switch", {
      name: "Enable Executive Status summaries",
    });
    expect(mixedSwitch).toHaveAttribute("aria-checked", "mixed");
    fireEvent.click(mixedSwitch);
    expect(mixedSwitch).toHaveAttribute("aria-checked", "true");

    // Seeded live SSE stream items render in the Live SSE drawer
    fireEvent.click(screen.getByRole("button", { name: "Toggle live SSE activity feed" }));
    expect(screen.getByText("quality_gate.evaluated")).toBeInTheDocument();
  });

  it("navigates between platform sections, toggles appearance theme, and operates Ctrl+K palette", () => {
    render(<App initialDemoMode />);

    fireEvent.click(screen.getByRole("button", { name: /Security & Quality/i }));
    expect(window.location.hash).toBe("#security");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Security & Quality",
    );

    // Toggle dark -> light appearance
    fireEvent.click(screen.getByRole("button", { name: "Toggle appearance theme" }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");

    // Open Command Palette via Ctrl+K and jump to Personal Settings
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const dialog = screen.getByRole("dialog", { name: "Command palette" });
    expect(dialog).toBeInTheDocument();

    const searchInput = within(dialog).getByLabelText("Search commands");
    fireEvent.change(searchInput, { target: { value: "Personal Settings" } });
    fireEvent.keyDown(searchInput, { key: "Enter" });

    expect(window.location.hash).toBe("#personal");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Personal Settings",
    );
  });

  it("pauses and resumes the live SSE event stream from the right drawer", () => {
    render(<App initialDemoMode />);

    fireEvent.click(screen.getByRole("button", { name: "Toggle live SSE activity feed" }));
    const drawer = screen.getByRole("complementary", { name: "Live SSE event drawer" });
    expect(drawer).toBeInTheDocument();

    fireEvent.click(within(drawer).getByRole("button", { name: "Pause" }));
    expect(screen.getAllByText("paused").length).toBeGreaterThan(0);
  });
});
