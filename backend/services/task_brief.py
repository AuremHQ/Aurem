"""services/task_brief.py - scope record + cost-before + actual (Teji 2026-12-31).

Chain on the existing "Approve the fix" door (POST /tasks/submit):
  user asks -> scope record + cost estimate/cap shown (POST /tasks/brief,
  and the 409 on submit) -> user's yes -> work -> actual cost recorded.

Deterministic, no LLM. Reuses: scope_drift_guard (protected paths),
config.token_pricing (wallet tokens), ora_chat.cost_tracker
(USD per model), cto_tasks.tokens_used (what the worker really logs,
itself a chars/4 approximation). Flag TASK_BRIEF_ENABLED, default OFF.
"""
from __future__ import annotations

import math
import os
import re
import statistics

from config.token_pricing import tokens_for
from services.ora_chat.cost_tracker import compute_cost_usd
from services.scope_drift_guard import PROTECTED_PATH_PATTERNS, _is_protected

NOT_MEASURED = "NOT MEASURED"
_MAX_TASK = 300
ABS_CAP_TOKENS = 60_000          # hard ceiling on any cap, whatever the estimate
CAP_MULTIPLIER = 2.0
MIN_HISTORY = 5
# ESTIMATE constants - not measured. Replaced by the measured median
# (cto_tasks.tokens_used of done tasks) once MIN_HISTORY runs exist.
SYSTEM_OVERHEAD_TOKENS = 1_500
PER_FILE_TOKENS = 2_500
DEFAULT_FILES = 3
MAX_FILES = 8
OUT_RATIO = 0.6
OUT_MIN, OUT_MAX = 500, 12_000    # worker's max_tokens is 12000
_IN_SHARE = 0.625                 # input share when only a measured total is known
# conservative: the dearer of the two default code models
_MODEL_SLUGS = ("deepseek/deepseek-chat", "z-ai/glm-5.2")
_MAXX_SLUG = "z-ai/glm-5.3"
CONFIRM_ABOVE_USD = 0.50


def enabled() -> bool:
    return (os.environ.get("TASK_BRIEF_ENABLED") or "").strip().lower() in (
        "1", "true", "on", "yes")


class CostCapReached(Exception):
    """Spend reached the cap the user was shown."""

    def __init__(self, msg: str = "Kharcha us hadd par pahunch gaya jo aapko dikhayi gayi thi. "
                                  "Aage ka kharcha aapki haan ke bina nahi hoga."):
        super().__init__(msg)


# ----------------------------------------------------------------- scope
_NEGATION = re.compile(
    r"\b(?:do not|don't|dont|never|without)\s+(?:touch(?:ing)?|change|changing|modify|modifying|edit(?:ing)?)\s+([^.,;\n]{2,60})",
    re.IGNORECASE)
_RISKS = (
    (re.compile(r"\b(auth|login|password|token|session|oauth)\b", re.IGNORECASE), "auth change",
     "no edits to auth core files; diff reviewed before merge"),
    (re.compile(r"\b(payment|stripe|billing|invoice|checkout|wallet)\b", re.IGNORECASE), "payment change",
     "payment files are protected; test mode only; your yes before merge"),
    (re.compile(r"\b(delete|remove|drop|purge|wipe)\b", re.IGNORECASE), "deletes data or code",
     "nothing deleted without a second confirmation naming the files"),
    (re.compile(r"\b(migration|schema|database|db)\b", re.IGNORECASE), "database/schema change",
     "migrations folder is protected; no data changes"),
    (re.compile(r"\b(deploy|production|prod|release)\b", re.IGNORECASE), "production impact",
     "change goes to a branch/PR first; nothing deployed without your yes"),
)
_PROTECTED_LABELS = (
    "auth and login code", "payments/Stripe code", "database migrations",
    "CI workflows", ".env secrets", "admin routers",
)


def _clean_task(task) -> str:
    t = task if isinstance(task, str) else ""
    return re.sub(r"\s+", " ", t).strip()[:_MAX_TASK]


def _norm(path: str) -> str:
    """Drop a leading './' (NOT str.lstrip: that would eat the dot of '.env')."""
    while path.startswith("./"):
        path = path[2:]
    return path


def _files(files) -> list:
    return [f for f in (files or []) if isinstance(f, str) and f.strip()][:MAX_FILES * 4]


def build_scope(task, files=None) -> dict:
    t = _clean_task(task)
    fl = _files(files)
    not_doing = ["protected areas: " + ", ".join(_PROTECTED_LABELS)]
    if fl:
        not_doing.insert(0, "any file other than the ones you named: " + ", ".join(fl[:5]))
    else:
        not_doing.insert(0, "files you did not name in the task")
    for m in _NEGATION.finditer(t):
        not_doing.append(f"what you said not to touch: {m.group(1).strip()}")
    success = ["the change you asked for is in the diff"]
    if fl:
        success.append("only " + ", ".join(fl[:3]) + " changed")
    success += ["existing tests still pass (same count before and after)",
                "one PR, nothing merged without your yes"]
    risks = [{"id": f"R{i + 1}", "risk": name, "mitigation": mit}
             for i, (rx, name, mit) in enumerate(r for r in _RISKS if r[0].search(t))]
    return {"task": t, "not_doing": not_doing, "success": success, "risks": risks,
            "files": fl}


def _missing_fields(scope: dict) -> list:
    msgs = (("task", "task is empty"), ("success", "success criteria missing"),
            ("not_doing", "out-of-scope list missing"))
    return [m for k, m in msgs if not scope.get(k)]


def validate_scope(scope: dict) -> list:
    """Problems that make the scope record unusable ([] = fine)."""
    scope = scope or {}
    probs = _missing_fields(scope)
    for r in scope.get("risks") or []:
        if not str(r.get("mitigation") or "").strip():
            probs.append(f"risk {r.get('id')}: mitigation is empty")
    return probs


def _is_named(p: str, named: list) -> bool:
    return any(p == n or p.endswith("/" + n) or n.endswith("/" + p) for n in named)


def is_out_of_scope(scope: dict, path: str) -> bool:
    """A write outside the named files, or into a protected path,
    is scope drift. Reuses scope_drift_guard's protected patterns."""
    if not isinstance(path, str) or not path:
        return True
    p = _norm(path)
    if _is_protected(p) or any(rx.search(p) for rx in PROTECTED_PATH_PATTERNS):
        return True
    named = [_norm(f) for f in (scope or {}).get("files") or []]
    return bool(named) and not _is_named(p, named)


MAX_CARD_PATHS = 8
_BAD_PATH = "(unreadable path)"


def scope_stop_card(task_doc, paths) -> dict | None:
    """A6 - the step that is about to commit `paths`: STOP + card when any
    is outside the scope record stored on the task. None = go ahead.

    Not enforced (None) when the task has no scope record or the user
    already said yes (`scope_ack is True`, a real bool only). A path that
    is not a usable string counts as out of scope (fail closed).
    """
    if not isinstance(task_doc, dict) or task_doc.get("scope_ack") is True:
        return None
    brief = task_doc.get("brief")
    scope = brief.get("scope") if isinstance(brief, dict) else None
    if not isinstance(scope, dict) or not isinstance(paths, (list, tuple, set)):
        return None
    bad = 0
    hits = set()
    for p in paths:
        if not isinstance(p, str) or not p.strip():
            bad += 1
        elif is_out_of_scope(scope, p):
            hits.add(p)
    if not hits and not bad:
        return None
    shown = sorted(hits)[:MAX_CARD_PATHS]
    if bad:
        shown = (shown + [_BAD_PATH])[:MAX_CARD_PATHS]
    count = len(hits) + bad
    lines = "\n".join(f"- {x}" for x in shown)
    card = (
        f"Ruk gaya: {count} file(s) aapke bataye scope ke bahar hain.\n"
        f"{lines}\n"
        "Maine kuch commit nahi kiya. Agar ye changes chahiye to 'haan' bolo "
        "aur main dobara chalaunga; warna scope ke andar hi kaam hoga."
    )
    return {"reason": "scope_stop", "paths": shown, "count": count, "card": card}


# ------------------------------------------------------------------ cost
def _slug(maxx: bool) -> str:
    if maxx:
        return _MAXX_SLUG
    return max(_MODEL_SLUGS, key=lambda s: compute_cost_usd(s, 1_000_000, 1_000_000))


def _clean_history(history) -> list:
    out = []
    for v in history or []:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if not math.isfinite(v) or v <= 0:
            continue
        out.append(min(float(v), ABS_CAP_TOKENS))
    return out


def estimate_cost(task, files=None, *, maxx: bool = False, history_tokens=None) -> dict:
    fl = _files(files)
    n_files = min(len(fl) or DEFAULT_FILES, MAX_FILES)
    hist = _clean_history(history_tokens)
    if len(hist) >= MIN_HISTORY:
        total = int(statistics.median(hist))
        in_t = int(total * _IN_SHARE)
        out_t = total - in_t
        source = f"measured_median_of_{len(hist)}"
    else:
        in_t = SYSTEM_OVERHEAD_TOKENS + len(_clean_task(task)) // 4 + n_files * PER_FILE_TOKENS
        out_t = int(min(max(in_t * OUT_RATIO, OUT_MIN), OUT_MAX))
        total = in_t + out_t
        source = "heuristic_not_measured"
    total = max(1, min(total, ABS_CAP_TOKENS))
    slug = _slug(maxx)
    cap = min(math.ceil(total * CAP_MULTIPLIER), ABS_CAP_TOKENS)
    cap = max(cap, total)
    usd = max(compute_cost_usd(slug, in_t, out_t), 1e-6)
    cap_usd = max(compute_cost_usd(slug, int(cap * _IN_SHARE), cap - int(cap * _IN_SHARE)), usd)
    return {"tokens": total, "usd": round(usd, 6), "cap_tokens": cap,
            "cap_usd": round(cap_usd, 6), "source": source, "model": slug,
            "wallet_tokens": tokens_for("fix")}


def over_cap(actual_tokens, estimate: dict) -> bool:
    if isinstance(actual_tokens, bool) or not isinstance(actual_tokens, (int, float)):
        return False
    if not math.isfinite(actual_tokens) or actual_tokens < 0:
        return False
    return actual_tokens > (estimate or {}).get("cap_tokens", math.inf)


def actual_vs_estimate(estimate: dict, actual_tokens) -> dict:
    est = (estimate or {}).get("tokens")
    if isinstance(actual_tokens, bool) or not isinstance(actual_tokens, (int, float)) \
            or not math.isfinite(actual_tokens) or actual_tokens < 0:
        return {"estimate_tokens": est, "actual_tokens": NOT_MEASURED,
                "diff_pct": NOT_MEASURED, "actual_usd": NOT_MEASURED,
                "within_cap": NOT_MEASURED}
    a = int(actual_tokens)
    slug = (estimate or {}).get("model") or _slug(False)
    a_in = int(a * _IN_SHARE)
    return {"estimate_tokens": est, "actual_tokens": a,
            "diff_pct": round((a - est) * 100.0 / est, 1) if est else NOT_MEASURED,
            "actual_usd": round(compute_cost_usd(slug, a_in, a - a_in), 6),
            "within_cap": not over_cap(a, estimate)}


def render_screen(scope: dict, est: dict) -> str:
    risks = ", ".join(r["risk"] for r in scope.get("risks") or []) or "none spotted"
    src = "andaaz, naapa nahi" if est["source"] == "heuristic_not_measured" else \
        "pichhle " + est["source"].rsplit("_", 1)[-1] + " kaam ka median"
    return "\n".join((
        f"Kaam: {scope['task'][:120]} | Nahi karunga: {scope['not_doing'][0]}",
        f"Safalta: {scope['success'][0]}; {scope['success'][-2]} | Risk: {risks}",
        (f"Kharcha: ~{est['tokens']:,} tokens (~${est['usd']:.4f}, {src}) | "
         f"hadd: {est['cap_tokens']:,} tokens (${est['cap_usd']:.4f}) | "
         f"wallet: {est['wallet_tokens']} tokens"),
    ))


# --------------------------------------------------------------- runtime
def assert_under_cap(task_doc) -> None:
    """Raise CostCapReached when the task's logged spend is over the cap
    it was approved with. No brief / cap = not enforced. A user's extra
    yes (cost_ack on the task) lifts it."""
    if not isinstance(task_doc, dict) or task_doc.get("cost_ack"):
        return
    cap = ((task_doc.get("brief") or {}).get("estimate") or {}).get("cap_tokens")
    if cap and over_cap(task_doc.get("tokens_used"), {"cap_tokens": cap}):
        raise CostCapReached()


async def history_tokens(db, user_id: str, n: int = 20) -> list:
    """tokens_used of this user's recent done tasks (what the worker logged)."""
    try:
        cur = db.cto_tasks.find({"user_id": user_id, "status": "done",
                                 "tokens_used": {"$gt": 0}}, {"_id": 0, "tokens_used": 1})
        rows = await cur.sort("created_at", -1).limit(n).to_list(n)
        return [r.get("tokens_used") for r in rows]
    except Exception:                                    # noqa: BLE001
        return []


async def record_actual(db, task_id: str):
    """After the run: store estimate vs actual on the task. None if the
    task has no brief (flag was off)."""
    doc = await db.cto_tasks.find_one({"task_id": task_id}, {"_id": 0, "brief": 1, "tokens_used": 1})
    est = ((doc or {}).get("brief") or {}).get("estimate")
    if not est:
        return None
    res = actual_vs_estimate(est, (doc or {}).get("tokens_used"))
    await db.cto_tasks.update_one({"task_id": task_id}, {"$set": {"brief_actual": res}})
    return res
