"""Regression: streaming cursor must not flicker (user video 2026-12-30).

Root cause: MessageBubble rendered TWO cursors while streaming --
`streaming-cursor` blinking at 1.05s and `chat-cursor` blinking at
0.9s, both hard steps(1) on/off. Out of phase, one/two orange bars
appeared and disappeared -- "line aati hai jati hai" for every user.

Fix: one cursor only, steady (no blink animation).
"""
from pathlib import Path

SRC = (
    Path(__file__).resolve().parents[2]
    / "frontend" / "src" / "components" / "MessageBubble.jsx"
)


def _src() -> str:
    return SRC.read_text(encoding="utf-8")


def test_only_one_streaming_cursor_rendered():
    s = _src()
    assert s.count('data-testid="streaming-cursor"') == 1
    assert 'data-testid="chat-cursor"' not in s


def test_cursor_does_not_hard_blink():
    s = _src()
    assert "ora-cursor-blink" not in s
    assert 'animation: "blink' not in s
