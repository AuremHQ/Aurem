// Founder request 2026-12-09: the "Your project is connected. ORA read N
// files" card (GraphReadyCard) and the "No messages yet / pick a starter
// prompt below" empty state are removed for ALL users. These tests pin
// that they never come back through the real render path.
import React from "react";
import { readFileSync, existsSync } from "node:fs";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import ChatComposer from "../chat/ChatComposer.jsx";

// ChatComposer relies on the app build's automatic JSX runtime; vitest here
// has no React plugin, so expose React for classic JSX.
globalThis.React = React;

const noop = () => {};
const baseProps = () => ({
  GH_DOT_COLOR: { green: "#22c55e", amber: "#f59e0b", red: "#ef4444" },
  activeProject: { project_id: "p1", name: "Aurem" },
  agent: "ora", agents: [], attachments: [], busy: false, chatMode: "casual",
  dragOver: false, execMode: "prompt", exhausted: false,
  fileInputRef: { current: null }, ghDisplay: { title: "AuremHQ/Aurem", label: "AuremHQ/Aurem", color: "green" },
  handleExecModeChange: noop, handleFiles: noop, handleVisualBugAnalyze: noop,
  imageFilesRef: { current: [] }, input: "", lastIntentTier: null,
  matchSlashCommandsForUser: () => [], messages: [{ role: "assistant", content: "hi" }],
  onKeyDown: noop, openFilePicker: noop, opsHistoryOpen: false,
  rateLimitInfo: null, runSlashCommand: noop, scopeChipDismissed: false,
  send: (e) => e && e.preventDefault && e.preventDefault(), sessionId: "s1",
  setAgent: noop, setAttachments: noop, setChatMode: noop, setDetectedMode: noop,
  setDragOver: noop, setInput: noop, setOpsHistoryOpen: noop,
  setRateLimitInfo: noop, setScopeChipDismissed: noop, setShowRepoHelp: noop,
  setSlashIdx: noop, setSlashOpen: noop, setVisualBugAnalysis: noop,
  setWorkbenchReportId: noop, slashIdx: 0, slashOpen: false, stop: noop,
  stopArmed: false, taRef: { current: null }, visualBugAnalysis: null,
  workbenchReportId: null,
});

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

  it("GraphReadyCard (Your project is connected) is deleted and not wired into ChatPanel", () => {
    expect(existsSync("src/components/GraphReadyCard.jsx")).toBe(false);
    const panel = readFileSync("src/components/ChatPanel.jsx", "utf-8");
    expect(panel).not.toContain("GraphReadyCard");
    expect(panel).not.toContain("graph-ready-card");
  });
});
