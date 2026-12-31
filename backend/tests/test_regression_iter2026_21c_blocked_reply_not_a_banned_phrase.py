"""Regression: the confidence-gate BLOCKED_REPLY must not trip the banned-fallback ban.

test_response_confidence_mismatch_gate (x2) failed on main because BLOCKED_REPLY said
"Please clarify the intended outcome ...", and a short reply containing "please clarify"
is a banned vague non-answer (services.bail_reason). The meaning is kept: nothing was
confirmed, and the user is asked for the outcome they intended.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from services.bail_reason import contains_banned_fallback_phrase
from services.interaction_rendering import BLOCKED_REPLY


def test_blocked_reply_is_not_a_banned_fallback_phrase():
    assert not contains_banned_fallback_phrase(BLOCKED_REPLY)


def test_blocked_reply_keeps_its_meaning():
    low = BLOCKED_REPLY.lower()
    assert "no completion is confirmed" in low          # nothing was done
    assert "couldn't validate" in low                   # why
    assert "intended" in low and "before i proceed" in low  # asks for the outcome first
