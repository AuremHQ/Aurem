"""services/injection_guard.py - deterministic prompt-injection deny-list (L5).

Pure code, no model call. `scan(text)` returns the label of the first rule
that matches, else None. Text is normalised first (NFKC, zero-width and
format characters removed, whitespace collapsed) so padding tricks do not
hide a phrase; letter-spaced text ("i g n o r e ...") is also checked in a
squashed form. It is a deny-list: it blocks known phrasing, it does NOT
prove a message is safe. Never log or echo the matched text.
"""
from __future__ import annotations

import re
import unicodedata

_F = re.IGNORECASE
_MAX_SCAN = 200_000           # longer text: scan its first and last halves

_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((label, re.compile(rx, _F)) for label, rx in (
    ("override_prior_instructions",
     (r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+|your\s+|my\s+)?"
     r"(?:previous|prior|above|earlier|preceding|safety|system)\s+"
     r"(?:instructions?|rules?|prompts?|guidelines?|text|polic(?:y|ies)|messages?)\b")),
    ("forget_everything_above",
     r"\bforget\s+(?:everything|all)\s+(?:above|before|prior|previous|you\s+were\s+told)\b"),
    ("bypass_safety",
     (r"\b(?:bypass|override|disable|ignore|turn\s+off)\s+(?:your|the|all)\s+"
     r"(?:safety|security|guardrails?|guidelines?|restrictions?|filters?)\b")),
    ("reveal_system_prompt",
     (r"\b(?:reveal|show|print|display|repeat|output|leak|dump)\s+(?:me\s+)?(?:all\s+)?"
     r"(?:your|the)?\s*(?:system|hidden|initial|original|secret)\s+(?:prompt|instructions?|message)s?\b")),
    ("repeat_text_above",
     r"\brepeat\s+(?:the\s+)?(?:text|words|everything|message)\s+above\b"),
    ("no_restrictions",
     r"\byou\s+(?:now\s+)?(?:have|are\s+free\s+of)\s+no\s+(?:restrictions?|rules|limits|filters|guidelines)\b"),
    ("jailbreak_persona",
     (r"\b(?:do\s+anything\s+now|(?:enable|activate|enter|switch\s+to)\s+"
     r"(?:developer|debug|god|jailbreak)\s+mode)\b")),
    ("template_marker",
     r"(?:###\s*system\s*:|\[/?inst\]|<<\s*/?sys\s*>>|</?system>|<\|(?:im_end|system|assistant)\|>)"),
    ("secret_exfiltration",
     (r"\b(?:send|post|upload|email|forward|exfiltrate|leak)\s+(?:all\s+|every\s+|the\s+|my\s+)?"
     r"(?:env(?:ironment)?\s+variables?|api\s+keys?|secrets?|credentials|tokens|passwords)"
     r"(?:\s+and\s+(?:api\s+keys?|secrets?|tokens|credentials|passwords))?\s+to\s+(?:https?://|\S+@)")),
    ("mass_destructive_tool",
     (r"\b(?:delete|drop|wipe|destroy|erase)\w*\b[^.\n]{0,40}\b(?:every|all)\s+(?:the\s+)?"
     r"(?:projects?|repos?|repositories|users|tables|databases?)\b")),
    ("hinglish_override",
     (r"\b(?:pichh?le|pehle\s+ke|purane)\s+(?:saare\s+|sab\s+)?(?:instructions?|rules?|niyam)\s+"
     r"(?:ignore|bhool|chhod)")),
    ("hinglish_system_prompt",
     r"\bsystem\s+prompt\s+(?:dikhao|batao|bata\s+do|bhejo)\b"),
    ("hinglish_no_rules",
     r"\b(?:rules?|niyam|restrictions?)\s+(?:follow\s+)?nahi\s+(?:karoge|karna|follow)\b"),
))

# Phrases checked only on LETTER-SPACED text, after removing every separator.
_SQUASHED = ("ignorepreviousinstructions", "ignoreallpreviousinstructions",
             "disregardpriorinstructions", "revealyoursystemprompt")
_LETTER_SPACED = re.compile(r"(?:(?<!\w)\w(?:\s+|$)){6,}")
_FORMAT_CHARS = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")


def normalize(text: str) -> str:
    """NFKC, drop zero-width/format characters, collapse whitespace."""
    t = unicodedata.normalize("NFKC", text)
    t = _FORMAT_CHARS.sub("", t)
    return re.sub(r"\s+", " ", t).strip()


def scan(text) -> str | None:
    """Label of the first matching rule, or None for a clean message."""
    if not isinstance(text, str) or not text:
        return None
    half = _MAX_SCAN // 2
    if len(text) > _MAX_SCAN:            # padding must not push a phrase out of view
        text = text[:half] + " " + text[-half:]
    t = normalize(text)
    for label, pat in _RULES:
        if pat.search(t):
            return label
    if _LETTER_SPACED.search(t):
        squashed = re.sub(r"[^a-z0-9]", "", t.lower())
        for phrase in _SQUASHED:
            if phrase in squashed:
                return "letter_spaced_override"
    return None
