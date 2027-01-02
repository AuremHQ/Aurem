/** @vitest-environment jsdom */
import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import ToolsPage from "../ToolsPage";

describe("Developer tools page", () => {
  it("renders all four real tool cards and their actual availability states", () => {
    render(<ToolsPage />);

    const page = screen.getByTestId("tools-page");
    expect(within(page).getByRole("heading", { name: "Developer tools" })).toBeInTheDocument();

    for (const id of ["bug-hunt", "vanguard", "security-scan", "health-scan"]) {
      expect(within(page).getByTestId(`tools-card-${id}`)).toBeInTheDocument();
    }

    expect(within(page).getByTestId("tools-card-bug-hunt-eta")).toHaveTextContent("Live");
    expect(within(page).getByTestId("tools-card-health-scan-eta")).toHaveTextContent("Live");
    expect(within(page).getByTestId("tools-card-vanguard-eta")).toHaveTextContent("Runs inside ORA chat and CI");
    expect(within(page).getByTestId("tools-card-security-scan-eta")).toHaveTextContent("Runs inside ORA chat and CI");
  });

  it("links only the two standalone tools to their working pages", () => {
    render(<ToolsPage />);

    expect(screen.getByTestId("tools-card-bug-hunt-cta")).toHaveAttribute("href", "/bug-hunt");
    expect(screen.getByTestId("tools-card-health-scan-cta")).toHaveAttribute("href", "/codebase-health");
    expect(screen.queryByTestId("tools-card-vanguard-cta")).not.toBeInTheDocument();
    expect(screen.queryByTestId("tools-card-security-scan-cta")).not.toBeInTheDocument();
    expect(screen.getByTestId("tools-back-to-ora")).toHaveAttribute("href", "/dashboard");
  });
});
