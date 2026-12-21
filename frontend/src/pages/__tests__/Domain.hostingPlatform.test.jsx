/**
 * Custom domains are managed in ONE place only: the hosting enterprise
 * platform (Aurem Deploy), project -> Domains tab. Ora's Domain page must
 * send the user there and must not offer its own domain form any more.
 */
import React from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../components/Shell", () => ({
  default: ({ children }) => <div>{children}</div>,
  PageHeader: ({ title }) => <h1>{title}</h1>,
}));
vi.mock("../../components/nav/RailShell", () => ({ default: ({ children }) => <div>{children}</div> }));

import Domain from "../Domain";

afterEach(() => cleanup());

describe("Domain page — hosting platform only", () => {
  it("links to the hosting platform projects page", () => {
    render(<MemoryRouter><Domain /></MemoryRouter>);
    const link = screen.getByTestId("domain-open-hosting-platform");
    expect(link).toHaveAttribute(
      "href",
      "https://www.deploy.auremcto.com/app/projects.html",
    );
    expect(screen.getByTestId("domain-hosting-platform")).toHaveTextContent(/Domains/);
  });

  it("does not offer Ora's own domain form", () => {
    render(<MemoryRouter><Domain /></MemoryRouter>);
    expect(screen.queryByTestId("domain-form")).not.toBeInTheDocument();
    expect(screen.queryByTestId("domain-input")).not.toBeInTheDocument();
    expect(screen.queryByTestId("domain-save")).not.toBeInTheDocument();
  });
});
