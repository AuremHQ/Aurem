/**
 * Chat-window cleanup (2026-12-31): one-line suggestion chips, a scope chip
 * that is not stretched across the pane, and no idle labels in the toolbar.
 */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import ChatComposer from "../chat/ChatComposer.jsx";
import SuggestionChips from "../chat/SuggestionChips.jsx";
import { baseProps } from "./composerProps.js";

globalThis.React = React;

const mount = (overrides = {}) => render(
  <MemoryRouter><ChatComposer {...baseProps()} {...overrides} /></MemoryRouter>,
);
const PHRASES = ["fix the login", "run a scan", "ship it", "explain this"];

describe("composer stays quiet until it has something to say", () => {
  it("scope chip hugs its text instead of stretching", () => {
    mount({ activeProject: { project_id: "p1", name: "Aurem", github_owner: "o", github_repo: "r", branch: "main" } });
    expect(screen.getByTestId("active-project-chip").style.alignSelf).toBe("flex-start");
  });

  it("hides the character counter for a short message", () => {
    mount({ input: "hi" });
    expect(screen.queryByTestId("chat-char-counter")).toBeNull();
  });

  it("shows the counter from 80% of the limit", () => {
    mount({ input: "a".repeat(15999) });
    expect(screen.queryByTestId("chat-char-counter")).toBeNull();
  });

  it("shows the counter at exactly 80%", () => {
    mount({ input: "a".repeat(16000) });
    expect(screen.getByTestId("chat-char-counter")).toHaveTextContent("16,000 / 20,000");
  });

  it("hides the CASUAL label but shows any other tier", () => {
    const { unmount } = mount();
    expect(screen.getByTestId("intent-tier-indicator").style.display).toBe("none");
    unmount();
    mount({ lastIntentTier: "agentic" });
    expect(screen.getByTestId("intent-tier-indicator").style.display).not.toBe("none");
  });
});

describe("suggestion chips fit one line", () => {
  const chips = () => screen.queryAllByTestId(/^chat-suggestion-chip-/);

  it("shows two and hides the rest behind More", () => {
    render(<SuggestionChips phrases={PHRASES} onPick={() => {}} />);
    expect(chips()).toHaveLength(2);
    expect(screen.getByTestId("chat-suggestions-more")).toHaveTextContent("+2 more");
    expect(screen.getByTestId("chat-suggestion-chips").style.flexWrap).toBe("nowrap");
  });

  it("More reveals every chip and each still sends its own phrase", () => {
    const onPick = vi.fn();
    render(<SuggestionChips phrases={PHRASES} onPick={onPick} />);
    fireEvent.click(screen.getByTestId("chat-suggestions-more"));
    expect(chips()).toHaveLength(4);
    fireEvent.click(chips()[3]);
    expect(onPick).toHaveBeenCalledWith("explain this");
  });

  it("no More button when everything already fits; nothing for an empty list", () => {
    const { rerender } = render(<SuggestionChips phrases={["a", "b"]} onPick={() => {}} />);
    expect(screen.queryByTestId("chat-suggestions-more")).toBeNull();
    rerender(<SuggestionChips phrases={[]} onPick={() => {}} />);
    expect(screen.queryByTestId("chat-suggestion-chips")).toBeNull();
  });

  it("a new set of suggestions starts collapsed again", () => {
    const { rerender } = render(<SuggestionChips phrases={PHRASES} onPick={() => {}} />);
    fireEvent.click(screen.getByTestId("chat-suggestions-more"));
    rerender(<SuggestionChips phrases={["x", "y", "z"]} onPick={() => {}} />);
    expect(chips()).toHaveLength(2);
  });

  it("disabled chips do not send", () => {
    const onPick = vi.fn();
    render(<SuggestionChips phrases={PHRASES} onPick={onPick} disabled />);
    fireEvent.click(chips()[0]);
    expect(onPick).not.toHaveBeenCalled();
  });
});
