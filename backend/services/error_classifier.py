"""
services/error_classifier.py — 2026-08-24 (Pillar 5, Production-Readiness)

Centralized error classification: network / auth / quota / internal /
input. Reuses the exact status-code-extraction pattern already proven
in `services/tool_executor.py`'s `_extract_status_code` (that module's
mapping is scoped to GitHub tool-call errors only — this generalizes
the same technique app-wide) and `services/http/client.py`'s
`ExternalCallError`/`BreakerOpenError` types for the network/quota
categories.

Wired as the mandatory hop for every UNCAUGHT exception in the app
(see main.py's `_global_exc_handler`) plus FastAPI's
`RequestValidationError` path (input category) — the two places that
are structurally guaranteed to see every request that reaches the
frontend without an endpoint author's own deliberate `HTTPException`
message. Explicit `raise HTTPException(...)` calls throughout routers/
remain the endpoint author's own considered message (out of scope for
a blanket rewrite here — see PRD Pillar 5 notes for the honest scope
boundary).
"""
from __future__ import annotations

import re
from typing import Optional

_STATUS_RE = re.compile(r"\b(?:HTTP|status)[\s:]*?(\d{3})\b", re.IGNORECASE)

CATEGORIES = ("network", "auth", "quota", "credits", "internal", "input")

_TEMPLATES = {
    "network": "We couldn't reach an external service just now. Please try again in a moment.",
    "auth":    "Your session isn't valid or has expired. Please sign in again.",
    "quota":   "You've hit a rate or usage limit. Please wait a moment and try again.",
    "credits": "You're out of credits. Please recharge to continue.",
    "input":   "That request couldn't be processed as sent. Please check the details and try again.",
    "internal": "An internal error occurred. Please try again.",
    "storage": "The server couldn't save working files. This is on our side, not your account. Please try again in a moment.",
}


def _extract_status_code(exc: Exception) -> Optional[int]:
    """Same technique as tool_executor._extract_status_code, generalized."""
    rsp = getattr(exc, "response", None)
    if rsp is not None:
        sc = getattr(rsp, "status_code", None)
        if isinstance(sc, int):
            return sc
    sc = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if isinstance(sc, int):
        return sc
    m = _STATUS_RE.search(str(exc))
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def classify_error(exc: Exception) -> dict:
    """Returns {category, user_message, http_status, exc_class} —
    NEVER includes the raw exception string or a stack trace. Callers
    log the real exception separately (already done via
    logger.error(..., exc_info=True) in main.py's global handler)."""
    from services.retry_guard import BreakerOpenError
    try:
        from services.http.client import ExternalCallError
    except Exception:
        ExternalCallError = ()  # noqa: N806 — optional import guard

    exc_name = type(exc).__name__
    status = _extract_status_code(exc)
    response = getattr(exc, "response", None)

    if isinstance(exc, BreakerOpenError):
        return {"category": "quota", "user_message": _TEMPLATES["quota"],
                "http_status": 503, "exc_class": exc_name}
    # Iter 429 — the user's own wallet is empty: the wallet raises
    # HTTPException(402, tokens_exhausted) or InsufficientTokens. A 402 that
    # comes back from an upstream provider (a real `response`) is the
    # PLATFORM's problem and is deliberately not matched here.
    try:
        from services.wallet import InsufficientTokens
    except Exception:                                           # noqa: BLE001
        InsufficientTokens = ()  # noqa: N806
    if (InsufficientTokens and isinstance(exc, InsufficientTokens)) or (
            response is None and exc_name == "HTTPException" and status == 402):
        return {"category": "credits", "user_message": _TEMPLATES["credits"],
                "http_status": 402, "exc_class": exc_name}
    if ExternalCallError and isinstance(exc, ExternalCallError):
        return {"category": "network", "user_message": _TEMPLATES["network"],
                "http_status": status or 502, "exc_class": exc_name}

    # 2026-10 — A3 fix (ref ORA-5ff229). A real HTTP response (e.g.
    # `httpx.HTTPStatusError` from `raise_for_status()`) must be
    # classified by its STATUS CODE, never by exception module name.
    # The old check below ("httpx" in exc_mod) matched
    # HTTPStatusError too — its module is also under the `httpx`
    # package — so EVERY 4xx from a GitHub write (404/409/422, none
    # of which will ever succeed on retry) was misclassified
    # "network" ("We couldn't reach an external service"), a false
    # and misleading message. Checking `response is not None` first
    # means a real response always wins on status code; only a
    # response-less httpx exception (genuine timeout/connect failure)
    # falls through to the module-name check further below.
    if response is not None and status is not None:
        if status >= 500:
            return {"category": "network", "user_message": _TEMPLATES["network"],
                    "http_status": status, "exc_class": exc_name}
        if status == 429:
            return {"category": "quota", "user_message": _TEMPLATES["quota"],
                    "http_status": 429, "exc_class": exc_name}
        if status in (401, 403):
            return {"category": "auth", "user_message": _TEMPLATES["auth"],
                    "http_status": status, "exc_class": exc_name}
        if status in (400, 404, 409, 422):
            host = ""
            try:
                host = (getattr(exc, "request", None) and exc.request.url.host) or ""
            except Exception:                                   # noqa: BLE001
                host = ""
            msg = ("GitHub rejected the change." if "github" in host
                   else _TEMPLATES["input"])
            return {"category": "input", "user_message": msg,
                    "http_status": status, "exc_class": exc_name}

    exc_mod = type(exc).__module__ or ""
    if "TimeoutError" in exc_name or "ConnectError" in exc_name or (
            "httpx" in exc_mod and response is None):
        return {"category": "network", "user_message": _TEMPLATES["network"],
                "http_status": status or 502, "exc_class": exc_name}
    # Iter 429 — OSError/PermissionError (Errno 13, disk full, ...) is a
    # server-side filesystem problem, never "your session expired".
    if isinstance(exc, OSError):
        return {"category": "internal", "user_message": _TEMPLATES["storage"],
                "http_status": 500, "exc_class": exc_name}
    if "jwt" in exc_mod or "JWT" in exc_name:
        return {"category": "auth", "user_message": _TEMPLATES["auth"],
                "http_status": status or 401, "exc_class": exc_name}
    if status == 429:
        return {"category": "quota", "user_message": _TEMPLATES["quota"],
                "http_status": 429, "exc_class": exc_name}
    if status in (400, 422) or exc_name in ("ValidationError", "ValueError"):
        return {"category": "input", "user_message": _TEMPLATES["input"],
                "http_status": status or 400, "exc_class": exc_name}
    if status in (401, 403):
        return {"category": "auth", "user_message": _TEMPLATES["auth"],
                "http_status": status, "exc_class": exc_name}

    return {"category": "internal", "user_message": _TEMPLATES["internal"],
            "http_status": status or 500, "exc_class": exc_name}
