// ChatComposer.rightCluster.test.jsx — 2027-01-01 founder request:
// on phones the caption spacer is hidden, so the Pro/mode pill and the
// Send button sat next to the attach button instead of the right corner.
// The pill wrapper owns `margin-left:auto` so the whole right cluster
// (mode pill -> send/stop) is pushed to the edge without the caption.
import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import ChatComposer from "../chat/ChatComposer.jsx";
import { baseProps } from "./composerProps.js";

globalThis.React = React;

function mount(overrides = {}) {
  return render(
    <MemoryRouter>
      <ChatComposer {...baseProps()} {...overrides} />
    </MemoryRouter>,
  );
}

describe("composer right cluster sits in the right corner", () => {
  it("mode pill wrapper pushes itself right with margin-left:auto", () => {
    mount();
    const wrap = screen.getByTestId("composer-right-cluster");
    expect(wrap.style.marginLeft).toBe("auto");
    expect(wrap.querySelector('[data-testid="ds2-mode-pill"]')).not.toBeNull();
  });

  it("send button is the next sibling after the mode pill wrapper", () => {
    mount();
    const wrap = screen.getByTestId("composer-right-cluster");
    expect(wrap.nextElementSibling).toBe(screen.getByTestId("chat-send"));
  });

  it("keeps the caption spacer and attach button unchanged", () => {
    mount();
    expect(screen.getByTestId("composer-footer-caption")).toBeInTheDocument();
    expect(screen.getByTestId("chat-attach-btn")).toBeInTheDocument();
  });
});
