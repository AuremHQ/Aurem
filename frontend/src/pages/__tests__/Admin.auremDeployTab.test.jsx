/**
 * Admin page wiring for the Aurem Deploy tab: Admin.jsx must load (its NAV_ICONS map references the
 * Rocket icon at import time) and render the tab's component for the "aurem_deploy" id, with the
 * entry present in the sidebar data.
 */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../lib/api", async (importOriginal) => {
  const real = await importOriginal();
  const get = vi.fn((url) => Promise.resolve({
    data: url === "/admin/me" ? { user_id: "adm", email: "adm@x.test", is_admin: true, is_owner: true } : {},
  }));
  return {
    ...real,
    api: { get, post: vi.fn().mockResolvedValue({ data: {} }), put: vi.fn(), delete: vi.fn(),
           defaults: { baseURL: "" }, interceptors: real.api?.interceptors },
    getCachedAdminAccess: vi.fn(() => ({ is_owner: true, screens: {}, all: true })),
    fetchMyAdminAccess: vi.fn().mockResolvedValue({ is_owner: true, screens: {}, all: true }),
    isAdminOrFounder: vi.fn(() => true),
  };
});
vi.mock("../../components/AdminAuremDeploy", () => ({ default: () => <div data-testid="stub-aurem-deploy-admin" /> }));

import { ADMIN_NAV } from "../../lib/adminNav.js";

describe("Admin → Aurem Deploy tab", () => {
  it("is listed in the admin navigation under CONFIG", () => {
    const item = ADMIN_NAV.find((n) => n.id === "aurem_deploy");
    expect(item).toMatchObject({ route: "/admin/aurem-deploy", group: "CONFIG" });
  });

  // Importing Admin.jsx (2793 lines + its graph) takes ~4.3s of
  // transform even unloaded — over the 5s default timeout on a loaded
  // machine. The assertion (loads without a missing-icon error) is
  // unchanged; only the budget is raised so the import itself can't
  // flake the test.
  it("Admin.jsx loads without a missing-icon reference error", async () => {
    const mod = await import("../Admin.jsx");
    expect(typeof mod.default).toBe("function");
  }, 30000);

  it("opening the tab renders the Aurem Deploy settings component", async () => {
    // jsdom has no matchMedia; the admin shell asks for it
    window.matchMedia = window.matchMedia || ((q) => ({
      matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
    }));
    localStorage.setItem("aurem_token", "test-token");
    const Admin = (await import("../Admin.jsx")).default;
    render(
      <MemoryRouter initialEntries={["/admin/aurem-deploy"]}>
        <Admin initialTab="aurem_deploy" />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId("stub-aurem-deploy-admin")).toBeInTheDocument();
  }, 30000);
});
