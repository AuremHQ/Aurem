"""
Uploading Fix loop card must sit on the chat rail, not full width.

Bug (Teji screenshot 2026-12-31): the "Uploading Fix loop" card
(ProgressState in ChatPanel.jsx) stretched far wider than the main
chat column — past the reply/input chips on both sides.

Root cause: every other inline card in ChatPanel is wrapped in
`<div className="chat-inline-card">`, whose left/right padding is
`var(--chat-rail-x)` — the same rail the composer and messages use,
with container-query overrides at <900px and <600px. The loop-state
cards (ProgressState, QueueState, CancelledState, TimeoutState)
were rendered bare, so `.ora-ui-card` filled the whole panel width.

Fix: wrap all four loop-state cards in `.chat-inline-card`, same
pattern as PlanApprovalCard / LoopLiveFeed. Colours untouched.
"""
from __future__ import annotations
import os
import re

ROOT = os.environ.get("ORA_REPO_ROOT", "/app")


def _chat_panel() -> str:
    return open(os.path.join(ROOT, "frontend/src/components/ChatPanel.jsx")).read()


def _index_css() -> str:
    return open(os.path.join(ROOT, "frontend/src/index.css")).read()


def test_upload_progress_card_wrapped_in_chat_rail():
    src = _chat_panel()
    idx = src.find('<ProgressState fileName="Fix loop"')
    assert idx > -1, "ProgressState Fix loop card must exist in ChatPanel.jsx"
    prefix = src[max(0, idx - 300):idx]
    assert re.search(r'<div className="chat-inline-card">\s*$', prefix), (
        "Uploading Fix loop card must be wrapped in a chat-inline-card "
        "div so its width matches the main chat column"
    )


def test_loop_state_cards_all_on_chat_rail():
    """Same fault class: Queue/Cancelled/run-stopped state cards."""
    src = _chat_panel()
    for tag in ("<QueueState", "<CancelledState", "<LoopStoppedNotice"):
        idx = src.find(tag)
        assert idx > -1, f"{tag} must exist in ChatPanel.jsx"
        prefix = src[max(0, idx - 300):idx]
        assert re.search(r'<div className="chat-inline-card">\s*$', prefix), (
            f"{tag} must be wrapped in a chat-inline-card div"
        )


def test_chat_rail_matches_composer_rail():
    """The rail the card now uses must be the composer's own rail."""
    css = _index_css()
    assert "--chat-rail-x: clamp(16px, 17.25%, 240px)" in css
    m = re.search(r"\.chat-inline-card\s*\{([^}]*)\}", css)
    assert m, ".chat-inline-card rule must exist"
    assert "padding-left: var(--chat-rail-x)" in m.group(1)
    assert "padding-right: var(--chat-rail-x)" in m.group(1)
    m2 = re.search(r'\[data-testid="chat-form"\]\.glass-composer\s*\{([^}]*)\}', css)
    assert m2, "composer rule must exist"
    assert "var(--chat-rail-x)" in m2.group(1), (
        "composer must use the same --chat-rail-x rail as the card"
    )
    # Responsive: rail shrinks with the panel, card follows.
    assert "--chat-rail-x: 24px" in css
    assert "--chat-rail-x: 12px" in css
