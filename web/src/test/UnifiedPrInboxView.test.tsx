import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("UnifiedPrInboxView (OP-212)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#inbox";
  });

  it("renders Stacked PR Trees with slice positions and toggles to Flat Queue", () => {
    render(<App initialDemoMode />);

    expect(
      screen.getByText("Stack Root #401 (Sohail-Shaikh-07/openrabbit)"),
    ).toBeInTheDocument();
    expect(screen.getByText("3-PR chain")).toBeInTheDocument();
    expect(screen.getByText("Slice 1/3")).toBeInTheDocument();
    expect(screen.getByText("Slice 2/3")).toBeInTheDocument();
    expect(screen.getByText("Slice 3/3")).toBeInTheDocument();
    expect(screen.getByText("Blocked by #401")).toBeInTheDocument();
    expect(screen.getByText("Blocked by #402")).toBeInTheDocument();

    // Switch to Flat Queue mode hides the Stack Root group header while keeping PR rows
    fireEvent.click(screen.getByRole("button", { name: /Flat Queue/i }));
    expect(
      screen.queryByText("Stack Root #401 (Sohail-Shaikh-07/openrabbit)"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("feat(auth): add session-bound HMAC CSRF token derivation"),
    ).toBeInTheDocument();
  });

  it("filters by triage buckets, repository, Stacked Only toggle, search, and queues re-runs", () => {
    render(<App initialDemoMode />);

    // Filter to Blocked / Failing Gate bucket -> only ml-copilot#88 appears
    fireEvent.click(
      screen.getByRole("tab", { name: /Blocked \/ Failing Gate/i }),
    );
    expect(
      screen.getByText("chore(docker): update inference container runtime image"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "feat(auth): add session-bound HMAC CSRF token derivation",
      ),
    ).not.toBeInTheDocument();

    // Return to All PRs and toggle Stacked Only -> only the 3-PR stack remains
    fireEvent.click(screen.getByRole("tab", { name: /All PRs/i }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Stacked Only" }));
    expect(
      screen.queryByText(
        "refactor(rag): batch Qdrant symbol embeddings by file digest",
      ),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Slice 1/3")).toBeInTheDocument();

    // Search within stacked PRs for #403
    fireEvent.change(screen.getByLabelText("Search pull requests"), {
      target: { value: "#403" },
    });
    expect(
      screen.getByText("feat(web): wire Multi-Repo Mixed toggle UI slice"),
    ).toBeInTheDocument();

    // Trigger AI review re-run and open quick preview on #403
    fireEvent.click(
      screen.getByRole("button", { name: "Re-run review on #403" }),
    );
    expect(screen.getByText("Review Queued")).toBeInTheDocument();
    expect(
      screen.getByText(
        /Queued AI review for Sohail-Shaikh-07\/openrabbit#403/i,
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Inspect PR #403" }));
    expect(screen.getByRole("button", { name: /Back to inbox/i })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", {
        name: "feat(web): wire Multi-Repo Mixed toggle UI slice",
      }),
    ).toBeInTheDocument();
  });
});
