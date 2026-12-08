"""
Iter 212m-134/135 — Claude-style centered chat layout.

Founder asked: in `ChatPanel.jsx`, both the messages scroll container AND
the composer (chat input) should have `padding-left: 17.25%` and
`padding-right: 17.25%` so the chat content sits in a centered column
like Claude.

These tests pin the source so a future edit can't silently revert.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

CHATPANEL = Path(__file__).resolve().parents[2] / "frontend" / "src" / "components" / "ChatPanel.jsx"
CHATCOMPOSER = CHATPANEL.parent / "chat" / "ChatComposer.jsx"
INDEX_CSS = CHATPANEL.parents[1] / "index.css"


@pytest.fixture(scope="module")
def src() -> str:
    return CHATPANEL.read_text(encoding="utf-8")


def test_chat_messages_container_uses_17_25_percent_padding(src: str) -> None:
    """The chat-messages container's horizontal gutter must come from
    CSS (index.css line ~957) — `padding: 24px clamp(16px, 17.25%, 240px)`
    — and NOT from inline JSX style (Iter 212m-140: mixing the two hit
    a real browser CSSOM quirk where the `padding-right` longhand
    inside the inline shorthand wasn't reliably overridable by the
    container query's `!important` rule). Inline style on the messages
    container must NOT redeclare `padding`."""
    anchor = src.index('data-testid="chat-messages"')
    style_window = src[anchor:anchor + 4000]
    # Inline style must NOT set the `padding` shorthand anymore.
    assert "padding:" not in style_window[:1500].replace("// ", "").replace(
        "transition: padding-right", ""
    ).split("display:")[0], (
        "Inline JSX style on chat-messages must NOT contain `padding:` "
        "anymore — padding lives in index.css so container queries can "
        "override cleanly."
    )
    # CSS must own the rule.
    css = INDEX_CSS.read_text(encoding="utf-8")
    # The 17.25% clamp is now a single shared rail variable that the
    # messages container and the composer both consume.
    assert "--chat-rail-x: clamp(16px, 17.25%, 240px)" in css
    assert (
        '[data-testid="chat-messages"] {' in css
        and "padding: 24px var(--chat-rail-x)" in css
    ), (
        "index.css must declare "
        '`[data-testid="chat-messages"] { padding: 24px var(--chat-rail-x); }` '
        "as the single source of truth for messages padding."
    )


def test_chat_messages_right_padding_has_no_stale_popup_reservation(src: str) -> None:
    """2026-08-23 — the live-task popup now renders bottom-left, so the old
    `paddingRight: 392` reservation was removed from the messages
    container (it would leave a wide empty gap on the right while a task
    runs). Lock that in: no conditional 392px spread, and no inline
    `padding:` shorthand either (CSS owns the gutter)."""
    anchor = src.index('data-testid="chat-messages"')
    style_window = src[anchor:anchor + 4000]
    assert "paddingRight: 392" not in style_window.replace("// ", "").split("display:")[0] \
        or "removed the `paddingRight: 392` reservation" in style_window
    assert "...(livePopupTaskId ? { paddingRight: 392 } : {})" not in style_window


def test_composer_lives_outside_chat_messages_container(src: str) -> None:
    """Sanity: the composer (`glass-composer`) must NOT be inside the
    chat-messages container — otherwise the padding would also indent
    the composer twice. The composer is its own component now
    (chat/ChatComposer.jsx), so: ChatPanel must no longer declare the
    wrapper itself, and must render <ChatComposer /> AFTER the messages
    container closes."""
    assert 'className="glass-composer"' not in src, (
        "glass-composer must live in ChatComposer.jsx, not inside ChatPanel"
    )
    chat_msgs_idx = src.index('data-testid="chat-messages"')
    composer_idx = src.index("<ChatComposer {")
    assert composer_idx > chat_msgs_idx, (
        "Sanity check: <ChatComposer /> should be rendered AFTER chat-messages."
    )
    slice_ = src[chat_msgs_idx:composer_idx]
    assert "</div>" in slice_, (
        "Expected the chat-messages container to close before the composer."
    )
    composer_src = CHATCOMPOSER.read_text(encoding="utf-8")
    assert 'className="glass-composer"' in composer_src


def test_composer_form_uses_17_25_percent_horizontal_padding(src: str) -> None:
    """Iter 212m-135 / 212m-140 — composer padding lives in CSS (same
    reason as messages: browser CSSOM quirk with shorthand vs
    container-query longhand !important). CSS owns
    `padding: 14px var(--chat-rail-x)` on
    `[data-testid="chat-form"].glass-composer`, and the composer form in
    ChatComposer.jsx must not set inline padding."""
    composer = CHATCOMPOSER.read_text(encoding="utf-8")
    m = re.search(
        r'className="glass-composer"(?P<form>.+?)style=\{\{(?P<style>.+?)\}\}',
        composer,
        re.DOTALL,
    )
    if m:  # an inline style block is allowed, but it must not carry padding
        assert "padding:" not in m.group("style"), (
            "Inline JSX style on glass-composer must NOT contain `padding:`"
        )
    css = INDEX_CSS.read_text(encoding="utf-8")
    assert (
        '[data-testid="chat-form"].glass-composer {' in css
        and "padding: 14px var(--chat-rail-x)" in css
    ), "index.css must own the composer padding rule."


def test_chat_panel_opts_into_container_queries() -> None:
    """Iter 212m-140 — `index.css` must mark the chat-panel as a
    container so the @container queries can adapt the padding when
    Preview or Ask Advisor opens and the chat shrinks."""
    css = INDEX_CSS.read_text(encoding="utf-8")
    assert "container-type: inline-size" in css, (
        "Chat panel needs container-type: inline-size to enable adaptive "
        "padding via @container queries."
    )
    assert "@container chat-panel (max-width: 900px)" in css
    assert "@container chat-panel (max-width: 600px)" in css
