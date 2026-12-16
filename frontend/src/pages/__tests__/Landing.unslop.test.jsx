/**
 * Landing.unslop.test.jsx — unslop pass (2026-12-14): emoji-as-icon
 * replaced with the lucide set already used across the app, mode tabs
 * carry plain labels, and section tags render in sentence case.
 * Render-based: heavy children are mocked, the page itself is real.
 */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

vi.mock("../../lib/api", () => ({
  api: { get: () => Promise.reject(new Error("offline")) },
  healthApi: { get: () => Promise.reject(new Error("offline")) },
  getToken: () => null,
  getUser: () => null,
  isAdminOrFounder: () => false,
}));
vi.mock("../../lib/siteConfig", () => ({ pageTitle: () => "ORA by Aurem" }));
vi.mock("../../lib/billingCopy", () => ({
  heroFreeOfferCta: () => "Start free",
  TOKEN_WORDING_ACTIVE: false,
  heroTokenMetersClaim: () => "",
  landingPricingSectionSub: () => "Flat pricing",
  heroStatTokenBilling: () => null,
  comparisonSectionSub: () => "Comparison",
  comparisonFlatPricingRowLabel: () => "Flat pricing",
  pricingFeatureCardDesc: () => "Flat $9/month",
  howMuchFaqAnswer: () => "$9/month",
}));
vi.mock("../../components/PricingCards", () => ({ default: () => <div /> }));
vi.mock("../../components/LazyVideo", () => ({ default: () => <div /> }));
vi.mock("../../components/marketing/MarketingNav", () => ({ default: () => <nav /> }));
vi.mock("../../components/demo/WalkthroughPlayer", () => ({ default: () => <div /> }));
vi.mock("../../components/demo/demoSteps", () => ({ FULL_STEPS: [] }));

import Landing from "../Landing";

describe("Landing — unslop icons and copy", () => {
  it("renders team cards with lucide icons, not emoji", async () => {
    const { container } = render(
      <MemoryRouter>
        <Landing />
      </MemoryRouter>
    );
    expect(await screen.findByText("Security-First by Default")).toBeTruthy();
    expect(screen.getByText("Unique — no competitor")).toBeTruthy();
    expect(screen.getByText("$9/month, no surprises")).toBeTruthy();
    const teamIcons = container.querySelectorAll(".team-icon svg");
    expect(teamIcons.length).toBe(6);
    expect(container.textContent).not.toMatch(/🛡️|🔄|🏥|🧠|💎/);
  });

  it("mode tabs carry plain labels without emoji prefixes", async () => {
    render(
      <MemoryRouter>
        <Landing />
      </MemoryRouter>
    );
    expect((await screen.findByTestId("mode-tab-0")).textContent).toBe("Swift");
    expect(screen.getByTestId("mode-tab-1").textContent).toBe("Pro");
    expect(screen.getByTestId("mode-tab-2").textContent).toBe("Max");
  });

  it("section tags render in sentence case", async () => {
    render(
      <MemoryRouter>
        <Landing />
      </MemoryRouter>
    );
    expect(await screen.findByText("Citation guard")).toBeTruthy();
    expect(screen.getByText("Open full walkthrough →")).toBeTruthy();
    expect(screen.queryByText("Welcome back")).toBeNull();
  });
});
