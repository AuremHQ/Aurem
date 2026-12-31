"""Large-file targeted patching (2026-12-30, all users).

Files above the single-pass rewrite ceiling used to be skipped outright
("too large for single-pass edit"), so any plan touching a large existing
file could never land — helper files got created but the wiring edit in
the large file never happened. Instead, the model now returns small
SEARCH/REPLACE blocks and the server applies them to the real content.
Output stays tiny no matter how large the file is; every SEARCH must
match exactly once or the patch is rejected (never a blind overwrite).
"""
from __future__ import annotations

import re

HUGE_FILE_BYTES = 96_000
MAX_PATCH_BLOCKS = 20
MAX_PATCH_BYTES = 64_000

_BLOCK = re.compile(
    r"<<<SEARCH>>>\n(.*?)\n<<<REPLACE>>>\n(.*?)\n<<<END>>>",
    re.DOTALL,
)


def normalize_plan_files(plan: dict) -> list:
    """Paths from any planner schema: files_to_change / files, strings
    or {path|file|filepath} objects, deduped in order. The approve card
    must never show "Files unknown" when the planner named files in a
    schema the UI did not read."""
    out: list = []
    for key in ("files_to_change", "files"):
        raw = (plan or {}).get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str):
                path = item.strip()
            elif isinstance(item, dict):
                path = str(item.get("path") or item.get("file")
                           or item.get("filepath") or "").strip()
            else:
                path = ""
            if path and path not in out:
                out.append(path)
    return out


def apply_patch_blocks(current: str, patch_text: str) -> str:
    blocks = _BLOCK.findall(patch_text or "")
    if not blocks:
        raise ValueError("no SEARCH/REPLACE patch blocks found")
    if len(blocks) > MAX_PATCH_BLOCKS:
        raise ValueError(f"too many patch blocks ({len(blocks)})")
    if sum(len(s) + len(r) for s, r in blocks) > MAX_PATCH_BYTES:
        raise ValueError("patch too large")
    out = current or ""
    for search, replace in blocks:
        if not search.strip():
            raise ValueError("empty SEARCH block")
        if out.count(search) != 1:
            raise ValueError(
                "SEARCH block must match exactly once "
                f"(matched {out.count(search)}): {search[:80]!r}")
        out = out.replace(search, replace, 1)
    return out


def relevant_excerpts(current: str, query: str, cap: int = 60_000) -> str:
    """Windows around query keywords so the model sees the wiring site
    without the whole huge file. Falls back to head+tail."""
    text = current or ""
    if len(text) <= cap:
        return text
    words = [w for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", query or "")]
    windows: list = []
    low = text.lower()
    for w in dict.fromkeys(words):
        start = 0
        for _ in range(3):
            i = low.find(w.lower(), start)
            if i == -1:
                break
            windows.append((max(0, i - 1500), min(len(text), i + 1500)))
            start = i + len(w)
    if not windows:
        half = cap // 2
        return text[:half] + "\n[... middle omitted ...]\n" + text[-half:]
    windows.sort()
    merged: list = []
    for s, e in windows:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    parts, total = [], 0
    for s, e in merged:
        chunk = text[s:e]
        if total + len(chunk) > cap:
            chunk = chunk[: cap - total]
        parts.append(chunk)
        total += len(chunk)
        if total >= cap:
            break
    return "\n[... excerpt ...]\n".join(parts)


def build_patch_task(*, path: str, current: str, user_message: str,
                     plan_title: str, plan_bullets: str) -> str:
    excerpts = relevant_excerpts(
        current, f"{user_message}\n{plan_title}\n{plan_bullets}")
    return (
        f"USER REQUEST:\n{user_message}\n\n"
        f"APPROVED PLAN:\n{plan_title}\n{plan_bullets}\n\n"
        f"FILE PATH: {path} ({len(current or '')} bytes — large file, "
        "targeted patch mode)\n\n"
        "--- RELEVANT EXCERPTS OF CURRENT CONTENT ---\n"
        f"{excerpts}\n--- END EXCERPTS ---\n\n"
        "Return ONLY one or more patch blocks in exactly this format:\n"
        "<<<SEARCH>>>\n<exact existing lines, copied verbatim>\n"
        "<<<REPLACE>>>\n<new lines>\n<<<END>>>\n"
        "Each SEARCH must appear exactly once in the file and be copied "
        "verbatim from the excerpts. Keep every block small. No fences, "
        "no commentary, do not return the whole file."
    )
