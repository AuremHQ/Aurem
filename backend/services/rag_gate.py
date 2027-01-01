"""services/rag_gate.py - L2 retrieval gate (2026-12-31).

Rank the APPROVED knowledge sections against a question and decide, in
the service, whether the answer is grounded. Below the bar the verdict is
UNVERIFIED and the caller says so instead of guessing.

Scorer: lexical (share of the question's rare-word weight that a section
covers, 0..1). It is NOT an embedding. A semantic scorer plugs in by
returning the same `[{"id", "text", "score"}]` shape from `rank`; none is
built here because it needs a provider and a cost GO. Pure apart from
`load_corpus`, which reads the approved files only.
"""
from __future__ import annotations

import math
import re

DEFAULT_MIN_SCORE = 0.5
_MAX_QUERY_TERMS = 64
_TOKEN = re.compile(r"\w+", re.UNICODE)
_STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for",
    "from", "how", "i", "if", "in", "is", "it", "its", "me", "my", "of", "on",
    "or", "our", "so", "that", "the", "their", "them", "then", "there", "these",
    "this", "to", "us", "was", "we", "what", "when", "where", "which", "who",
    "whom", "why", "will", "with", "you", "your"})


def _terms(text) -> list[str]:
    if not isinstance(text, str):
        return []
    out = [t for t in _TOKEN.findall(text.lower()) if t not in _STOP and len(t) > 1]
    return out


def _usable(docs) -> list[dict]:
    return [d for d in (docs or []) if isinstance(d, dict)
            and isinstance(d.get("id"), str) and isinstance(d.get("text"), str)]


def _idf(q: list[str], sets: list[set]) -> dict[str, float]:
    n = len(sets)
    out = {}
    for t in q:
        df = sum(1 for s in sets if t in s)
        out[t] = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
    return out


def rank(query, docs) -> list[dict]:
    """Score each doc `{"id", "text"}` by the share of the query's rare-word
    weight it covers. Unusable docs are skipped; an empty query or corpus
    gives []. Best first."""
    q = list(dict.fromkeys(_terms(query)))[:_MAX_QUERY_TERMS]
    good = _usable(docs)
    if not q or not good:
        return []
    sets = [set(_terms(d["text"])) for d in good]
    idf = _idf(q, sets)
    total = sum(idf.values()) or 1.0
    out = [{"id": d["id"], "text": d["text"],
            "score": round(sum(idf[t] for t in q if t in s) / total, 4),
            "_len": len(s)} for d, s in zip(good, sets)]
    # equal coverage: the shorter (more specific) section wins
    out.sort(key=lambda h: (-h["score"], h["_len"]))
    for h in out:
        h.pop("_len")
    return out


def _valid_score(v) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v >= 0)


def _bar(min_score) -> float:
    if (isinstance(min_score, (int, float)) and not isinstance(min_score, bool)
            and math.isfinite(min_score) and min_score > 0):
        return float(min_score)
    return DEFAULT_MIN_SCORE


def judge(query, hits, min_score=None) -> dict:
    """GROUNDED only when at least one hit has a valid score >= the bar.
    Never echoes the query."""
    bar = _bar(min_score)
    ok = sorted((h for h in (hits or []) if isinstance(h, dict) and _valid_score(h.get("score"))),
                key=lambda h: h["score"], reverse=True)
    top = float(ok[0]["score"]) if ok else 0.0
    kept = [h for h in ok if h["score"] >= bar]
    return {"verdict": "GROUNDED" if kept else "UNVERIFIED",
            "top_score": top, "min_score": bar, "hits": kept}


def _sections(filename: str, body: str) -> list[dict]:
    """Split one file body on its '#' headings into `{"id", "text"}` sections."""
    docs: list[dict] = []
    head, buf = None, []
    for line in body.splitlines() + ["# \u0000end"]:
        m = re.match(r"^#{1,3}\s+(.*\S)\s*$", line)
        if not m:
            buf.append(line)
            continue
        text = "\n".join(buf).strip()
        if head and text:
            docs.append({"id": f"{filename}::{head}", "text": f"{head}\n{text}"})
        head, buf = m.group(1), []
    return docs


def load_corpus() -> list[dict]:
    """Sections of the APPROVED knowledge files, id = '<file>::<heading>'."""
    from services import knowledge_injector as ki
    docs: list[dict] = []
    for filename in ki._CANDIDATE_FILES:
        meta, body = ki._load_file(filename)
        if meta.get("status") == "approved":
            docs.extend(_sections(filename, body))
    return docs
