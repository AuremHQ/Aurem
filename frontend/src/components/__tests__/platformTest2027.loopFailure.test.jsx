/**
 * Platform test 2027-01-01 · bug 2 — a failed plan must say plainly that
 * nothing changed, and must never warn about paying twice.
 */
import React from "react";
import fs from "fs";
import path from "path";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import LoopFailureCard, { LoopStoppedNotice } from "../LoopFailureCard";

describe("test_regression_iter2027_01a loop failure wording", () => {
  it("plan failure says nothing changed, without 'read the errors above'", () => {
    render(<LoopFailureCard phase="plan"
      reason="I couldn't make a clear plan. Nothing was changed. Try again." />);
    const card = screen.getByTestId("loop-failure-card");
    expect(card).toHaveTextContent(/nothing was changed/i);
    expect(card).not.toHaveTextContent(/JSON|pay|charged|errors above/i);
  });

  it("a stopped run with no detail points at change history, not at payments", () => {
    render(<LoopStoppedNotice onDismiss={() => {}} />);
    const note = screen.getByTestId("loop-stopped-notice");
    expect(note).toHaveTextContent(/change history/i);
    expect(note).not.toHaveTextContent(/pay|charged|timed out|nothing was changed/i);
  });

  it("ChatPanel shows that notice for failed runs instead of the payment timeout card", () => {
    const src = fs.readFileSync(path.resolve(__dirname, "../ChatPanel.jsx"), "utf-8");
    expect(src).not.toContain("TimeoutState");
    expect(src).toMatch(/loopPhase === "failed" && !loopFailure && \(/);
  });
});
