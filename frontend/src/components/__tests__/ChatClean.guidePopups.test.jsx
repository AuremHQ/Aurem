/**
 * Chat-window cleanup (2026-12-31): the ORA Guide card covered the composer
 * by opening itself. Suggestions now wait behind the mascot and its badge;
 * only the onboarding stage tip may still open on its own.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, act, cleanup } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const get = vi.fn();
vi.mock("../../lib/api", () => ({ api: { get: (...a) => get(...a), post: vi.fn() } }));
vi.mock("../TabBar", () => ({ useActiveProject: () => ({ project_id: "p1" }), setActiveProjectId: vi.fn() }));
vi.mock("../GlobalHelpFAB", () => ({ shouldHide: () => false }));
vi.mock("../Toast", () => ({ toast: vi.fn() }));
vi.mock("../../hooks/useGuideSpotlight.jsx", () => ({
  useGuideSpotlight: () => {}, GuideSpotlightStyle: () => null,
}));
vi.mock("../../hooks/useOverlaySlot", () => ({ useCanShowOverlay: () => true }));

import OraGuideMascot from "../OraGuideMascot";

let stage = null;
let firstScan = "done";
const item = { finding_id: "f1", severity: "high", title: "Open issue", file: "a.py" };

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  localStorage.setItem("aurem_token", "tok");
  stage = null;
  firstScan = "done";
  get.mockImplementation((url) => {
    if (url === "/findings/fix-list") return Promise.resolve({ data: { items: firstScan === "skipped" ? [] : [item], files: [], total_open: firstScan === "skipped" ? 0 : 1 } });
    if (url === "/auth/me/funnel-stage") return Promise.resolve({ data: { stage } });
    if (url === "/onboarding/first-scan/status") return Promise.resolve({ data: { status: firstScan } });
    return Promise.resolve({ data: {} });
  });
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

const mount = async () => {
  render(<MemoryRouter initialEntries={["/dashboard"]}><OraGuideMascot /></MemoryRouter>);
  // Two steps: React flushes the fetched list (and arms any auto-open timer) between them.
  await act(async () => { await vi.advanceTimersByTimeAsync(100); });
  await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
};
const nudge = () => act(async () => {
  window.dispatchEvent(new CustomEvent("aurem:external-nudge", {
    detail: { variant: "post_scan", message: "Try: fix the top issue", actionLabel: "Try it" },
  }));
});

describe("ORA Guide no longer opens itself for suggestions", () => {
  it("open findings show only as the badge, no card", async () => {
    await mount();
    expect(screen.getByTestId("ora-guide-fixlist-badge")).toHaveTextContent("1");
    expect(screen.queryByTestId("ora-guide-bubble")).toBeNull();
  });

  it("an external nudge does not open a card", async () => {
    await mount();
    await nudge();
    expect(screen.queryByTestId("ora-guide-bubble")).toBeNull();
  });

  it("the first-scan nudge does not open a card, but a click reaches it", async () => {
    firstScan = "skipped";
    await mount();
    expect(screen.queryByTestId("ora-guide-bubble")).toBeNull();
    fireEvent.click(screen.getByTestId("ora-guide-mascot-avatar"));
    expect(screen.getByTestId("ora-guide-secondary-action")).toHaveTextContent("Scan my site");
  });

  it("clicking the badge shows the issues it counts, even with a nudge waiting", async () => {
    await mount();
    await nudge();
    fireEvent.click(screen.getByTestId("ora-guide-mascot-avatar"));
    expect(screen.getByTestId("ora-guide-fixlist-title")).toHaveTextContent("Open issue");
  });

  it("the onboarding stage tip still opens on its own", async () => {
    stage = "stage3_no_chat";
    await mount();
    expect(screen.getByTestId("ora-guide-bubble")).toBeInTheDocument();
  });
});

describe("ORA Guide mascot never sits on the composer", () => {
  const withComposer = async (rect) => {
    const card = document.createElement("div");
    card.setAttribute("data-testid", "composer-card");
    card.getBoundingClientRect = () => rect;
    document.body.appendChild(card);
    await mount();
    const bottom = screen.getByTestId("ora-guide-mascot-root").style.bottom;
    card.remove();
    return bottom;
  };

  it("moves above a composer that reaches its corner (phone width)", async () => {
    window.innerWidth = 390; window.innerHeight = 844;
    expect(await withComposer({ top: 600, right: 378 })).toBe("256px");
  });

  it("stays put when the composer ends before its corner (desktop)", async () => {
    window.innerWidth = 1440; window.innerHeight = 810;
    expect(await withComposer({ top: 600, right: 1100 })).toBe("92px");
  });
});
