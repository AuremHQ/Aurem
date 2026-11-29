"""2026-11-27 — CodeQL ReDoS fix (PR #396) regression tests.

The bug: `pending_action.py` ran a regex over the assistant reply
(user-controlled text) to pull the body out of a ```aurem-handoff
fence — `re.search(r"```aurem-handoff\\s*\\n(.*?)```", ...)` — and
CodeQL flagged it as a ReDoS risk (High): a slow polynomial match on
a crafted fence line.

The fix: `_extract_handoff_fence()` does the same extraction with
literal `str.find` only — no regex at all. The fence line must hold
nothing but whitespace after the marker (mirroring the old
```aurem-handoff\\s*\\n shape); blank lines right under the marker
are skipped, as the old pattern did; the body runs to the first
closing fence.

These tests pin the helper's behaviour on the cases the old regex
and the new helper were compared on (21 edge cases, 0 differences):
a normal fence, extra whitespace / blank lines after the marker,
no closing fence, CRLF endings, a second fence later in the text,
junk after the marker, and an empty reply.

Pure unit tests — no DB, no network, no LLM.
"""
from __future__ import annotations

from services.actions.pending_action import _extract_handoff_fence


def test_normal_fence_returns_body():
    reply = (
        "Here is the change:\n"
        "```aurem-handoff\n"
        '{"action": "edit", "file": "readme.md"}\n'
        "```\n"
    )
    assert _extract_handoff_fence(reply) == '{"action": "edit", "file": "readme.md"}\n'


def test_extra_whitespace_and_blank_lines_after_marker_skipped():
    # Old regex: \s* is greedy, so blank lines under the marker are
    # swallowed and the body starts after the last newline of the run.
    reply = "```aurem-handoff   \n\n\n{\"action\": \"edit\"}\n```"
    assert _extract_handoff_fence(reply) == '{"action": "edit"}\n'


def test_trailing_spaces_after_marker_only():
    reply = "```aurem-handoff   \nbody line\n```"
    assert _extract_handoff_fence(reply) == "body line\n"


def test_no_closing_fence_returns_none():
    reply = "```aurem-handoff\n{\"action\": \"edit\"}\n"
    assert _extract_handoff_fence(reply) is None


def test_crlf_line_endings():
    reply = "```aurem-handoff\r\n{\"action\": \"edit\"}\r\n```"
    assert _extract_handoff_fence(reply) == '{"action": "edit"}\r\n'


def test_first_valid_fence_wins_when_two_present():
    reply = (
        "```aurem-handoff\nfirst body\n```\n"
        "some prose\n"
        "```aurem-handoff\nsecond body\n```\n"
    )
    assert _extract_handoff_fence(reply) == "first body\n"


def test_junk_after_marker_skips_to_next_fence():
    # Junk on the marker line breaks the fence shape, so the first
    # marker is skipped and the later valid fence is used.
    reply = (
        "```aurem-handoff junk\nnot a fence body\n```\n"
        "```aurem-handoff\nreal body\n```\n"
    )
    assert _extract_handoff_fence(reply) == "real body\n"


def test_junk_after_marker_only_returns_none():
    reply = "```aurem-handoff junk\nbody\n```"
    assert _extract_handoff_fence(reply) is None


def test_empty_reply_returns_none():
    assert _extract_handoff_fence("") is None


def test_no_marker_returns_none():
    assert _extract_handoff_fence("just a normal reply, no fence") is None


def test_marker_with_no_newline_returns_none():
    assert _extract_handoff_fence("```aurem-handoff") is None
    assert _extract_handoff_fence("prose ```aurem-handoff") is None


def test_empty_body_returns_empty_string():
    # Fence opens and closes at once: the body is empty, not missing.
    assert _extract_handoff_fence("```aurem-handoff\n```") == ""


def test_body_stops_at_first_closing_fence():
    reply = "```aurem-handoff\nfirst\n```\nsecond\n```\n"
    assert _extract_handoff_fence(reply) == "first\n"
