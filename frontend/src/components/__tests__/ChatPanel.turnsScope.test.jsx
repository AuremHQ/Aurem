// ChatPanel.turnsScope.test.jsx - regression test for the Dashboard
// crash "ReferenceError: turns is not defined" (Fri 2026-11-20).
// The render referenced turns, which only exists as a local inside
// the history loader; the component state is messages. The crash
// took down the whole Dashboard (RouteErrorBoundary) on every load.
// Mostly behavioural (renders ChatComposer); two history-loader checks stay source-contract.
import { readFileSync } from "node:fs";
import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import ChatComposer from "../chat/ChatComposer.jsx";
import { baseProps } from "./composerProps.js";

// ChatComposer relies on the app build's JSX runtime; expose React for vitest.
globalThis.React = React;

// Phase 1 mobile view (2026-11-24): the composer (textarea + Send/Stop +
// attach button) was extracted from ChatPanel.jsx into
// components/chat/ChatComposer.jsx, so the contract now spans both files.
// The assertions below are unchanged -- they still guard the same behaviour.
const SRC =
  readFileSync("src/components/ChatPanel.jsx", "utf-8") +
  readFileSync("src/components/chat/ChatComposer.jsx", "utf-8");

function mount(overrides = {}) {
  return render(
    <MemoryRouter>
      <ChatComposer {...baseProps()} {...overrides} />
    </MemoryRouter>,
  );
}

describe("ChatPanel render scope (turns crash regression)", () => {
  it("renders the composer from the messages state without an out-of-scope turns reference", () => {
    // The original crash was a ReferenceError thrown during render.
    expect(() => mount({ messages: [{ role: "assistant", content: "hi" }] })).not.toThrow();
    expect(SRC).not.toContain("{turns.length");
  });

  it("drives the loading state from the messages state; a single welcome message shows no empty state", () => {
    const { unmount } = mount({ messages: [] });
    expect(screen.getByText(/Loading messages/i)).toBeTruthy();
    unmount();
    mount({ messages: [{ role: "assistant", content: "hi" }] });
    expect(screen.queryByText(/Loading messages/i)).toBeNull();
    // "No messages yet" empty state removed for all users on 2026-12-09.
    expect(screen.queryByText(/No messages yet/i)).toBeNull();
    expect(SRC).toContain("const [messages, setMessages] = useState([WELCOME]);");
  });

  it("keeps the loader-local turns for history hydration only", () => {
    expect(SRC).toContain("const turns = (r.data?.messages || []).filter(");
    expect(SRC).toContain("if (turns.length === 0) {");
  });
});
