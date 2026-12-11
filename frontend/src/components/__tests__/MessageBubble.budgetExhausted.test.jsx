/**
 * Iter 424 — a turn that ran out of steps must say so.
 *
 * Live repro 2026-12-10: a read-only question closed on a canned summary and
 * the bubble said "Response delivered". The server now reports such a turn as
 * partial + failure_mode "budget_exhausted"; the bubble must show that, with
 * the Continue button, and must not call it a "planned step".
 */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import MessageBubble from "../MessageBubble.jsx";

vi.mock("../../lib/api", () => ({
  api: {
    get: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
  },
  getToken: () => null,
}));
vi.mock("../Toast", () => ({ toast: vi.fn() }));

function bubble(overrides, onContinueTurn = vi.fn()) {
  const m = {
    role: "assistant",
    content: "I started digging into this but couldn't produce a concrete answer in one turn.",
    streaming: false,
    turnState: "partial",
    continueAvailable: true,
    failureMode: null,
    interaction: { version: 1, turn_state: "partial", continue_available: true, failure_mode: null },
    ...overrides,
  };
  render(
    <MemoryRouter>
      <MessageBubble idx={0} m={m} sessionId="s1" activeProject={null}
        exhausted={false} onContinueTurn={onContinueTurn} />
    </MemoryRouter>,
  );
  return onContinueTurn;
}

describe("budget-exhausted turn", () => {
  it("is labelled incomplete, never 'Response delivered'", () => {
    bubble({
      failureMode: "budget_exhausted",
      interaction: { version: 1, turn_state: "partial", continue_available: true,
        failure_mode: "budget_exhausted" },
    });
    const status = screen.getByTestId("interaction-status-0");
    expect(status.textContent).toBe("Incomplete — ran out of steps");
    expect(screen.queryByText("Response delivered")).toBeNull();
  });

  it("explains the stop honestly and still offers Continue", () => {
    const onContinue = bubble({
      failureMode: "budget_exhausted",
      interaction: { version: 1, turn_state: "partial", continue_available: true,
        failure_mode: "budget_exhausted" },
    });
    const banner = screen.getByTestId("turn-partial-banner");
    expect(banner.textContent).toMatch(/ran out of steps/i);
    expect(banner.textContent).not.toMatch(/next planned step/i);
    fireEvent.click(screen.getByTestId("turn-continue-btn"));
    expect(onContinue).toHaveBeenCalledTimes(1);
  });

  it("keeps the existing wording for an ordinary partial turn", () => {
    bubble({});
    expect(screen.getByTestId("interaction-status-0").textContent).toBe("Incomplete");
    expect(screen.getByTestId("turn-partial-banner").textContent)
      .toMatch(/next planned step/i);
  });

  it("a successful turn still reads 'Response delivered'", () => {
    bubble({
      turnState: "success", continueAvailable: false,
      interaction: { version: 1, turn_state: "success", continue_available: false,
        failure_mode: null },
    });
    expect(screen.getByTestId("interaction-status-0").textContent).toBe("Response delivered");
    expect(screen.queryByTestId("turn-partial-banner")).toBeNull();
  });
});
