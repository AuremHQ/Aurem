"""services/exec_path_recheck.py — re-check the FINAL paths Execute will write.

The plan linter checks the plan; file_selector can still change the list
afterwards. This runs on what Execute is actually about to write:
unsafe paths (traversal, absolute, NUL) and PROTECTED paths (CI workflows,
.env, migrations, auth/payments...).

Flag EXEC_PATH_RECHECK = off (default) | warn | enforce.
Pure, no I/O, no LLM.
"""
from __future__ import annotations

import os
from typing import Any

from services.plan_linter import _unsafe, normalize
from services.scope_drift_guard import _is_protected

_MAX_MSG = 200


def mode() -> str:
    v = os.environ.get("EXEC_PATH_RECHECK", "").strip().lower()
    return v if v in ("warn", "enforce") else "off"


def recheck(paths: Any) -> dict:
    if paths is None:
        paths = []          # nothing to write; the engine handles "no files"
    if not isinstance(paths, list):
        return {"ok": False, "protected": [],
                "unsafe": ["paths is not a list"]}
    unsafe: list[str] = []
    protected: list[str] = []
    for raw in paths:
        why = _unsafe(raw)
        if why:
            unsafe.append(why[:_MAX_MSG])
            continue
        p = normalize(raw)
        if _is_protected(p) and p not in protected:
            protected.append(p[:_MAX_MSG])
    return {"ok": not unsafe and not protected,
            "unsafe": unsafe, "protected": protected}


def decide(paths: Any) -> tuple[str, dict | None]:
    """('off'|'ok'|'warn'|'block', result). Only enforce blocks."""
    m = mode()
    if m == "off":
        return "off", None
    res = recheck(paths)
    if res["ok"]:
        return "ok", res
    return ("block" if m == "enforce" else "warn"), res
