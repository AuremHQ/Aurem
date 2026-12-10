// ChatComposer.formPadding.test.jsx — Iter 212m-135 / 212m-140 regression.
//
// The composer form's horizontal gutter MUST come from index.css
// (`[data-testid="chat-form"].glass-composer { padding: 14px
// var(--chat-rail-x) }`) — never from an inline `padding` shorthand.
// Mixing the two hit a real browser CSSOM quirk where the
// `padding-right` longhand inside the inline shorthand wasn't
// reliably overridable by the container query's `!important` rule.
//
// Ported from backend/tests/test_iter212m134_chat_messages_padding.py
// (test_composer_form_uses_17_25_percent_horizontal_padding): the
// Python source-grep version is removed — this rendered-DOM version
// is the behavioural home for the assertion. The remaining
// ChatPanel/container assertions stay in the Python file (they pin
// ChatPanel.jsx + index.css, which cannot render in jsdom — see the
// `# static-grep-ok` note there).
import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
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

describe("composer form padding lives in CSS, not inline style", () => {
  it("the glass-composer form carries no inline `padding` shorthand", () => {
    mount();
    const form = screen.getByTestId("chat-form");
    expect(form).toHaveClass("glass-composer");
    // paddingBottom is structural and stays inline (safe-area inset);
    // the `padding` shorthand itself must be absent so the CSS rule
    // (padding: 14px var(--chat-rail-x)) owns the horizontal gutter.
    expect(form.style.padding).toBe("");
    expect(form.style.paddingLeft).toBe("");
    expect(form.style.paddingRight).toBe("");
  });
});
