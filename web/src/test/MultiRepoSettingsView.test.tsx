import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";

describe("MultiRepoSettingsView (OP-209)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "#code-review";
  });

  it("displays Mixed state across differing repos and preserves untouched Mixed fields on bulk apply", () => {
    render(<App initialDemoMode />);

    expect(screen.getByText("3 of 3 selected")).toBeInTheDocument();
    expect(screen.getByText("Edit settings for 3 repos")).toBeInTheDocument();

    const correctnessSelect = screen.getByLabelText("Correctness mode") as HTMLSelectElement;
    const detectionSelect = screen.getByLabelText("Detection mode") as HTMLSelectElement;
    expect(correctnessSelect.value).toBe("__mixed__");
    expect(detectionSelect.value).toBe("__mixed__");

    // Stage ONLY Detection mode -> Ultra, leaving Correctness untouched in Mixed state
    fireEvent.change(detectionSelect, { target: { value: "ultra" } });
    expect(screen.getByText(/Staged 1 modified field/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Apply to 3 Repos" }));

    expect(
      screen.getByText("Applied 1 setting(s) across 3 repository(ies)."),
    ).toBeInTheDocument();
    // Detection mode is now uniformly "ultra", while Correctness remained Mixed!
    expect((screen.getByLabelText("Detection mode") as HTMLSelectElement).value).toBe(
      "ultra",
    );
    expect((screen.getByLabelText("Correctness mode") as HTMLSelectElement).value).toBe(
      "__mixed__",
    );
  });

  it("filters repositories, selects a single repo to resolve uniform values, and clears policy inheritance", () => {
    render(<App initialDemoMode />);

    // Deselect testing-openrabbit and ml-copilot so only openrabbit is selected
    fireEvent.click(screen.getByRole("checkbox", { name: /testing-openrabbit/i }));
    fireEvent.click(screen.getByRole("checkbox", { name: /ml-copilot/i }));

    expect(screen.getByText("1 of 3 selected")).toBeInTheDocument();
    expect(screen.getByText("Edit settings for 1 repo")).toBeInTheDocument();

    const correctnessSelect = screen.getByLabelText("Correctness mode") as HTMLSelectElement;
    expect(correctnessSelect.value).toBe("automatic");

    // Clear Policy Inheritance explicitly
    fireEvent.click(screen.getByRole("button", { name: "Clear Inheritance (None)" }));
    fireEvent.click(screen.getByRole("button", { name: "Apply to 1 Repo" }));

    expect(
      screen.getByText("Applied 1 setting(s) across 1 repository(ies)."),
    ).toBeInTheDocument();
  });

  it("registers a new repository and switches into Workspace Defaults editor", () => {
    render(<App initialDemoMode />);

    fireEvent.click(screen.getByRole("button", { name: /Add Repos/i }));
    const addInput = screen.getByLabelText("New repository owner/repo");
    fireEvent.change(addInput, { target: { value: "Sohail-Shaikh-07/new-service" } });
    fireEvent.click(screen.getByRole("button", { name: "Register" }));

    expect(screen.getByText("4 of 4 selected")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Defaults/i }));
    expect(screen.getByText("Workspace Defaults")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save Defaults" }));
    expect(
      screen.getByText("Updated workspace-wide governance defaults."),
    ).toBeInTheDocument();
  });
});
