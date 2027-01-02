"""Route small tasks to fast prompt mode; big tasks to loop mode."""
from __future__ import annotations
import re
_BIG = re.compile(r"\b(all projects|everywhere|migration|migrate|security audit|deploy|refactor|rewrite|multi|database schema|auth|payment|billing)\b", re.I)
_SMALL = re.compile(r"\b(rename|typo|text|label|colour|color|style|css|spacing|padding|margin|button|heading|title|one file|single file|small|quick|read.only|explain|what is|how does)\b", re.I)
def route_task(text: str, files=None) -> dict:
    t = (text or "").strip()
    if re.search(r"\b(run|use|start).{0,12}\bloop\b", t, re.I):
        return {"mode": "loop", "reason": "explicit loop"}
    if re.search(r"\b(prompt mode|just answer|read.only|do not change|don't change)\b", t, re.I):
        return {"mode": "prompt", "reason": "explicit prompt/read-only"}
    if _BIG.search(t) or len(t) > 600 or len(files or []) > 3:
        return {"mode": "loop", "reason": "large or risky task"}
    if _SMALL.search(t) or len(t) <= 220:
        return {"mode": "prompt", "reason": "small task, prompt is faster"}
    return {"mode": "loop", "reason": "default loop"}
