/**
 * Deploy page: the Aurem Deploy panel appears only when an admin has made it available, and the
 * existing hosted-deploy widget is unaffected either way.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, cleanup, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), post: vi.fn() } }));
vi.mock("../../components/Shell", () => ({
  default: ({ children }) => <div>{children}</div>,
  PageHeader: ({ title }) => <h1>{title}</h1>,
}));
vi.mock("../../components/nav/RailShell", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../components/HostedDeployWidget", () => ({ default: () => <div data-testid="hosted-widget" /> }));
vi.mock("../../components/AuremDeployPanel", () => ({ default: ({ project }) => <div data-testid="aurem-panel">{project.project_id}</div> }));

import { api } from "../../lib/api";
import Deploy from "../Deploy";

function route(available) {
  api.get.mockImplementation((url) => {
    if (url === "/cto/projects/list") return Promise.resolve({ data: { projects: [{ project_id: "p_one", name: "One" }] } });
    if (url === "/aurem-deploy/availability") return available instanceof Error ? Promise.reject(available) : Promise.resolve({ data: { available } });
    return Promise.resolve({ data: {} });
  });
}

beforeEach(() => api.get.mockReset());
afterEach(() => cleanup());

async function mount() {
  render(<MemoryRouter><Deploy /></MemoryRouter>);
  await screen.findByTestId("hosted-widget");
}

describe("Deploy page — Aurem Deploy gate", () => {
  it("shows the Aurem Deploy panel for the selected project when it is available", async () => {
    route(true);
    await mount();
    expect(await screen.findByTestId("aurem-panel")).toHaveTextContent("p_one");
  });

  it("hides it when an admin has not enabled it", async () => {
    route(false);
    await mount();
    await waitFor(() => expect(api.get).toHaveBeenCalledWith("/aurem-deploy/availability"));
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("aurem-panel")).not.toBeInTheDocument();
    expect(screen.getByTestId("hosted-widget")).toBeInTheDocument();
  });

  it("hides it when the availability check fails", async () => {
    route(new Error("boom"));
    await mount();
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("aurem-panel")).not.toBeInTheDocument();
  });
});
