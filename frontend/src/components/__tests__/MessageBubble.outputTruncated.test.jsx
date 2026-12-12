/**
 * Iter 427 — a reply cut off at the output cap must say so.
 *
 * Live repro 2026-12-10: a read-only question closed on a canned summary and
 * the bubble said "Response delivered". The server now reports such a turn as
 * partial + failure_mode "output_truncated"; the bubble must show that, with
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

describe("output-truncated turn", () => {
  const trunc = {
    failureMode: "output_truncated",
    interaction: { version: 1, turn_state: "partial", continue_available: true,
      failure_mode: "output_truncated" },
  };

  it("is labelled cut off, not 'Response delivered'", () => {
    bubble(trunc);
    expect(screen.getByTestId("interaction-status-0").textContent)
      .toBe("Incomplete — reply was cut off");
    expect(screen.queryByText("Response delivered")).toBeNull();
  });

  it("says the reply was cut off and Continue works", () => {
    const onContinue = bubble(trunc);
    const banner = screen.getByTestId("turn-partial-banner");
    expect(banner.textContent).toMatch(/cut off/i);
    expect(banner.textContent).not.toMatch(/next planned step/i);
    fireEvent.click(screen.getByTestId("turn-continue-btn"));
    expect(onContinue).toHaveBeenCalledTimes(1);
  });

  it("an unknown failure mode falls back to the ordinary partial wording", () => {
    bubble({ failureMode: "<script>x</script>" });
    expect(screen.getByTestId("turn-partial-banner").textContent)
      .toMatch(/next planned step/i);
  });
});
