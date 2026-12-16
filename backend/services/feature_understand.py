"""
services/feature_understand.py — feature-understand workflow (2026-12-13).

Understand a feature from evidence, then build OUR OWN version.
Deterministic, 0 LLM tokens: the caller supplies sources (docs,
changelog, page text, notes — each with a URL or path), and this
module extracts what the feature does, how it works, and the proof
(numbers / limits stated in the evidence). Every claim carries a
short capped quote + its source, so a reader can verify it. With no
usable evidence it returns ``insufficient_evidence`` and names the
unknowns — it never invents a claim.

Clean-room rule: quotes are capped at 25 words (evidence, not
copying), proprietary / all-rights-reserved sources are flagged
do-not-copy, and the own-version plan is written from observed
behaviour, not from the source's code or wording.
"""
from __future__ import annotations

import re

_MAX_QUOTE_WORDS = 25
_MAX_CLAIMS = 8

_WHAT_CUES = (
    "lets", "allows", "enables", "helps", "you can", "users can",
    "download", "export", "create", "generate", "send", "schedule",
    "added", "introduces", "provides", "supports",
)
_HOW_CUES = (
    "click", "server", "api", "requires", "returns", "expires",
    "collects", "compresses", "emails", "step", "then", "after",
    "before", "role", "http", "upload", "webhook", "queue",
)
_PROPRIETARY_CUES = (
    "proprietary", "all rights reserved", "do not copy",
    "no part of", "confidential",
)
_NUMBER_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:seconds?|minutes?|hours?|days?|mb|gb|%|"
    r"users?|files?|requests?)?\b", re.I)


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if len(p.strip().split()) >= 4]


def _cap_quote(sentence: str) -> str:
    words = sentence.split()
    if len(words) <= _MAX_QUOTE_WORDS:
        return sentence
    return " ".join(words[:_MAX_QUOTE_WORDS - 1]) + " …"


def _claim(sentence: str, source: dict) -> dict:
    return {
        "claim": _cap_quote(sentence),
        "evidence": {
            "quote": _cap_quote(sentence),
            "source_title": source.get("title") or "",
            "source_url": source.get("url") or source.get("path") or "",
            "source_kind": source.get("kind") or "text",
        },
    }


def analyze_feature(name: str, sources: list[dict]) -> dict:
    """Evidence-backed feature brief + clean-room own-version plan."""
    name = (name or "").strip() or "Unnamed feature"
    usable = [s for s in (sources or [])
              if isinstance(s, dict) and (s.get("content") or "").strip()]

    what: list[dict] = []
    how: list[dict] = []
    proof: list[dict] = []
    do_not_copy: list[str] = []
    seen: set[str] = set()

    for source in usable:
        for sentence in _sentences(source["content"]):
            low = sentence.lower()
            if any(cue in low for cue in _PROPRIETARY_CUES):
                note = (
                    f"Source '{source.get('title') or source.get('url') or 'unnamed'}' "
                    "is proprietary / all rights reserved — do not copy "
                    "its code, wording, or assets; build from behaviour only.")
                if note not in do_not_copy:
                    do_not_copy.append(note)
                continue
            key = low[:120]
            if key in seen:
                continue
            seen.add(key)
            is_how = any(cue in low for cue in _HOW_CUES)
            is_what = any(cue in low for cue in _WHAT_CUES)
            # Mechanism sentences explain HOW even when they also
            # name the action; pure benefit sentences are WHAT.
            if is_how and len(how) < _MAX_CLAIMS:
                how.append(_claim(sentence, source))
            elif is_what and len(what) < _MAX_CLAIMS:
                what.append(_claim(sentence, source))
            if _NUMBER_RE.search(sentence) and len(proof) < _MAX_CLAIMS:
                proof.append({
                    "quote": _cap_quote(sentence),
                    "source_url": source.get("url") or source.get("path") or "",
                    "numbers": _NUMBER_RE.findall(sentence)[:5],
                })

    unknowns: list[str] = []
    if not what:
        unknowns.append("What the feature does for the user — no evidence supplied.")
    if not how:
        unknowns.append("How it works (inputs, steps, limits) — no evidence supplied.")
    if not proof:
        unknowns.append("Proof points (numbers, limits, timings) — none stated in evidence.")
    if not usable:
        unknowns.append("No sources supplied — add docs, changelog, or page text with URLs.")

    status = "ok" if (what or how) else "insufficient_evidence"
    own_version_plan = [
        f"Write our own spec for '{name}' from the observed behaviour "
        "above — user goal, inputs, outputs, limits — in our words.",
        "Design our own implementation (own code, own wording, own UI); "
        "do not copy source code, text, or assets.",
        "Build the smallest usable version first, wired into the "
        "existing product surface it fits.",
        "Add tests that prove each behaviour claim (happy path, "
        "permission/limit failures, expiry/edge cases from evidence).",
        "Verify live after deploy and record exact numbers; label "
        "anything unverified instead of claiming it.",
    ]
    if unknowns:
        own_version_plan.insert(
            0, "Close the unknowns first (gather evidence) — do not "
               "build on guessed behaviour.")

    brief = _render_brief(name, status, what, how, proof, unknowns,
                          do_not_copy, own_version_plan)
    return {
        "feature": name,
        "status": status,
        "sources_used": len(usable),
        "what_it_does": what,
        "how_it_works": how,
        "proof": proof,
        "unknowns": unknowns,
        "do_not_copy": do_not_copy,
        "own_version_plan": own_version_plan,
        "brief_markdown": brief,
    }


def _render_brief(name, status, what, how, proof, unknowns,
                  do_not_copy, plan) -> str:
    lines = [f"# Feature brief: {name}", "", f"Status: {status}", "",
             "## What it does"]
    lines += [f"- {c['claim']} (source: {c['evidence']['source_url']})"
              for c in what] or ["- No evidence supplied."]
    lines += ["", "## How it works"]
    lines += [f"- {c['claim']} (source: {c['evidence']['source_url']})"
              for c in how] or ["- No evidence supplied."]
    lines += ["", "## Proof (numbers in evidence)"]
    lines += [f"- {p['quote']} (source: {p['source_url']})"
              for p in proof] or ["- None stated."]
    lines += ["", "## Unknowns — do not guess"]
    lines += [f"- {u}" for u in unknowns] or ["- None."]
    if do_not_copy:
        lines += ["", "## Do not copy"]
        lines += [f"- {d}" for d in do_not_copy]
    lines += ["", "## Build our own version (clean-room)"]
    lines += [f"{i}. {step}" for i, step in enumerate(plan, 1)]
    return "\n".join(lines) + "\n"
