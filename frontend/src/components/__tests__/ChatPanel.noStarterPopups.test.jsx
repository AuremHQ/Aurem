// Founder request 2026-12-09: the "Your project is connected. ORA read N
// files" starter card and the "No messages yet / pick a starter
// prompt below" empty state are removed for ALL users. These tests pin
// that they never come back through the real render path.
import React from "react";
import { readFileSync, existsSync } from "node:fs";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import ChatComposer from "../chat/ChatComposer.jsx";
import { baseProps } from "./composerProps.js";

// ChatComposer relies on the app build's automatic JSX runtime; vitest here
// has no React plugin, so expose React for classic JSX.
globalThis.React = React;

function mount(overrides = {}) {
  return render(
    <MemoryRouter>
      <ChatComposer {...baseProps()} {...overrides} />
    </MemoryRouter>,
  );
}

describe("starter popups are gone (founder 2026-12-09)", () => {
  it("a fresh chat (welcome message only) shows no 'No messages yet' empty state", () => {
    mount();
    expect(screen.queryByText(/No messages yet/i)).toBeNull();
    expect(screen.queryByText(/pick a starter prompt/i)).toBeNull();
    // the composer itself still renders
    expect(screen.getByTestId("composer-card")).toBeTruthy();
  });

  it("the composer still shows its loading skeleton while history loads (messages=[])", () => {
    mount({ messages: [] });
    expect(screen.getByText(/Loading messages/i)).toBeTruthy();
  });

  it("the 'Your project is connected' starter card is not wired into ChatPanel", () => {
    const panel = readFileSync("src/components/ChatPanel.jsx", "utf-8");
    expect(panel).not.toContain("graph-ready");
    expect(panel).not.toContain("Your project is connected");
    expect(existsSync("src/components/ChatPanel.jsx")).toBe(true);
  });
});
