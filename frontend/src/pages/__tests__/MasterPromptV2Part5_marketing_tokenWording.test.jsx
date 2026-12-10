/**
 * MasterPromptV2Part5_marketing_tokenWording.test.jsx
 *
 * Master Prompt v2 PART 5.1/5.2 — one consolidated source-inspection
 * test (same convention as Settings.track_switcher_hidden.test.js)
 * for every marketing/auth page touched this turn: each must import
 * the shared billingCopy module and gate its "free tasks"/CTA copy
 * behind TOKEN_WORDING_ACTIVE rather than hardcoding the legacy
 * string unconditionally.
 */
import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import fs from "node:fs";
import path from "node:path";

vi.mock("../../lib/api", () => ({
  api: { get: vi.fn(() => Promise.reject(new Error("no robot-guide in test"))), post: vi.fn() },
  setToken: vi.fn(),
  setUser: vi.fn(),
}));

import Login from "../Login";
import Signup from "../Signup";
import {
  freeOfferShortLine,
  loginFreeOfferCta,
  signupFreeOfferTitle,
} from "../../lib/billingCopy";

// Signup/Login rely on the app build's automatic JSX runtime; vitest here
// has no React plugin, so expose React for classic JSX.
globalThis.React = React;

function renderAt(path, Page) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/login" element={<Page />} />
        <Route path="/signup" element={<Page />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  // jsdom doesn't implement matchMedia — AuthShell's background-image
  // picker (useResponsiveBg) calls it on mount.
  window.matchMedia = window.matchMedia || function matchMedia(query) {
    return { matches: false, media: query, addListener: () => {}, removeListener: () => {} };
  };
});

function src(...parts) {
  return fs.readFileSync(path.resolve(__dirname, "..", ...parts), "utf-8");
}

describe("Marketing/auth pages import the shared billingCopy module", () => {
  it("Signup.jsx", () => {
    const s = src("Signup.jsx");
    expect(s).toMatch(/from "\.\.\/lib\/billingCopy"/);
    // 2026-11-11 — Signup re-brands itself "Aurem Loop" for ?next=/harness
    // arrivals, so the title/description are ternaries now, not a bare
    // `title: signupFreeOfferTitle()` call. The non-harness branch must
    // still come from the shared billingCopy helpers, never a hardcoded
    // legacy string — hence `.*` between the key and the call.
    expect(s).toMatch(/title:.*signupFreeOfferTitle\(\)/);
    // description spans a 3-line harness ternary — `.*` can't cross
    // the newlines, so [\s\S]* is needed here (title is single-line).
    expect(s).toMatch(/description:[\s\S]*?signupFreeOfferDescription\(\)/);
    // 2026-11-11 — same harness ternary: freeOfferShortLine() is now
    // the non-harness branch (`: freeOfferShortLine()}`), not a bare
    // `{freeOfferShortLine()}` expression. Still the shared helper,
    // never a hardcoded string.
    expect(s).toMatch(/freeOfferShortLine\(\)/);
  });

  it("Login.jsx", () => {
    const s = src("Login.jsx");
    expect(s).toMatch(/from "\.\.\/lib\/billingCopy"/);
    expect(s).toMatch(/\{loginFreeOfferCta\(\)\}/);
  });

  it("WhyOra.jsx", () => {
    const s = src("WhyOra.jsx");
    expect(s).toMatch(/TOKEN_WORDING_ACTIVE.*lib\/billingCopy/);
    expect(s).toMatch(/TOKEN_WORDING_ACTIVE \? "A free full scan\. No credit card\." : "10 free tasks\. No credit card\."/);
  });

  it("VsPage.jsx", () => {
    const s = src("VsPage.jsx");
    expect(s).toMatch(/TOKEN_WORDING_ACTIVE.*lib\/billingCopy/);
    expect(s).toMatch(/TOKEN_WORDING_ACTIVE \? "A free full scan\. No credit card\." : "10 free tasks every month\. No credit card\."/);
  });

  it("CompareHub.jsx", () => {
    const s = src("CompareHub.jsx");
    expect(s).toMatch(/from "\.\.\/lib\/billingCopy"/);
    expect(s).toMatch(/\{heroFreeOfferCta\(\)\}/);
  });

  it("Demo.jsx", () => {
    const s = src("Demo.jsx");
    expect(s).toMatch(/from "\.\.\/lib\/billingCopy"/);
    expect(s).toMatch(/TOKEN_WORDING_ACTIVE \? heroFreeOfferCta\(\)\.toUpperCase\(\) : "START FREE — 10 TASKS"/);
  });
});

describe("demoSteps.jsx imports the shared billingCopy module", () => {
  it("gates the free-offer caption/line behind TOKEN_WORDING_ACTIVE", () => {
    const s = fs.readFileSync(
      path.resolve(__dirname, "..", "..", "components", "demo", "demoSteps.jsx"), "utf-8",
    );
    expect(s).toMatch(/from "\.\.\/\.\.\/lib\/billingCopy"/);
    expect(s).toMatch(/\{freeOfferShortLine\(\)\}/);
    expect(s).toMatch(/TOKEN_WORDING_ACTIVE \? "Sign up in seconds/);
  });
});

describe("usePageMeta.js default description comes from billingCopy, not a hardcoded literal", () => {
  it("imports defaultPageMetaDescription", () => {
    const s = fs.readFileSync(path.resolve(__dirname, "..", "..", "lib", "usePageMeta.js"), "utf-8");
    expect(s).toMatch(/import \{ defaultPageMetaDescription \} from "\.\/billingCopy"/);
    expect(s).toMatch(/const DEFAULT_DESC = defaultPageMetaDescription\(\);/);
    expect(s).not.toMatch(/"AUREM is an autonomous AI engineer.*10 free tasks/);
  });
});

// Behavioural anchor (2026-12-10, PR #414 fix) — the source checks
// above pin the wiring, but only a render proves the pages actually
// SHOW the shared helpers' output. These two tests render Login and
// Signup and assert the visible copy equals the billingCopy helpers'
// return values. (In vitest VITE_TOKEN_BILLING_MODE is unset, so the
// legacy wording is active — the token-mode literals must NOT appear.)
describe("rendered copy comes from the shared billingCopy helpers", () => {
  it("Signup renders the shared title + short line, never a hardcoded string", () => {
    renderAt("/signup", Signup);
    expect(document.title).toBe(signupFreeOfferTitle());
    expect(screen.getByText(freeOfferShortLine())).toBeTruthy();
    expect(screen.queryByText("Free scan. No credit card.")).toBeNull();
    expect(document.title).not.toContain("Claim your free scan");
  });

  it("Login renders the shared CTA, never a hardcoded string", () => {
    renderAt("/login", Login);
    const cta = screen.getByTestId("login-to-signup");
    expect(cta).toHaveTextContent(loginFreeOfferCta());
    expect(cta).not.toHaveTextContent("Claim your free scan");
  });
});
