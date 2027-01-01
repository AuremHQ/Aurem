"""services/discovery_record.py — F1 "teen log" discovery record (2026-12-31).

One small record per task with three roles and two facts:

    roles.payer       paisa wala  — who pays (the account holder)
    roles.doer        kaam wala   — who asked for the work
    roles.data_owner  data wala   — whose repo/data it touches
    pain              what hurts, one sentence from the task text
    data_access       read/write + sensitivity (secrets/payments/auth/db/none)

Everything is filled from what ORA already has (account, project, task text,
file list) — deterministic, no LLM. The user is asked ONLY on a real blocker:

    secrets_write   the task writes to secrets/.env
    owner_unknown   the task writes but nobody is on record as data owner

Any other task yields ``questions == []``. Flag ``DISCOVERY_RECORD_ENABLED``
(default OFF). The record is stored once per task (unique ``task_id``) and is
readable only by the user who owns the task.
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

from services.secret_masking import redact_secrets_in_text

logger = logging.getLogger(__name__)

_PAIN_MAX = 200
_TASK_SCAN_MAX = 2000

_SENTENCE_END = re.compile(r"(?<=[.!?])\s")
_KIND_RULES = (
    ("security", re.compile(r"\b(vulnerab\w*|xss|csrf|injection|exploit\w*|cve|secur\w*)\b", re.IGNORECASE)),
    ("performance", re.compile(r"\b(slow|speed|performance|latency|optimi[sz]\w*)\b", re.IGNORECASE)),
    ("bug", re.compile(r"\b(fix|bug|crash\w*|error|broken|fail\w*|issue|wrong)\b", re.IGNORECASE)),
    ("ui", re.compile(r"\b(button|colou?r|layout|css|style|modal|font|landing page|page)\b", re.IGNORECASE)),
    ("feature", re.compile(r"\b(add|create|build|implement|new|support)\b", re.IGNORECASE)),
)
_READ_FIRST_WORD = re.compile(
    r"^\s*(explain|review|audit|why|what|how|show|list|describe|summari[sz]e|read)\b", re.IGNORECASE)
_WRITE_VERB = re.compile(
    r"\b(fix|change|update|add|rename|delete|remove|write|edit|rotate|patch|create|replace|migrate)\b",
    re.IGNORECASE)
_SENSITIVITY_RULES = (
    ("secrets", re.compile(r"\.env\b|secret|api[_ -]?key|credential|private key|\bpat\b", re.IGNORECASE)),
    ("payments", re.compile(r"\b(stripe|payment\w*|billing|checkout|wallet|invoice)\b", re.IGNORECASE)),
    ("auth", re.compile(r"\b(auth\w*|login|password|token|session|oauth)\b", re.IGNORECASE)),
    ("db", re.compile(r"\b(migration\w*|schema|database|db)\b", re.IGNORECASE)),
)

_Q_SECRETS = {
    "id": "secrets_write",
    "text": "Ye kaam .env/secrets ko badalta hai. Kya main aage badhun? (haan / na)",
}
_Q_OWNER = {
    "id": "owner_unknown",
    "text": "Is project ka data-owner record mein nahi hai. Ye repo kiska hai?",
}


def enabled() -> bool:
    return (os.environ.get("DISCOVERY_RECORD_ENABLED") or "").strip().lower() in (
        "1", "true", "on", "yes")


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _clean_text(value: Any) -> str:
    return value[:_TASK_SCAN_MAX] if isinstance(value, str) else ""


def _pain(task_text: str) -> dict:
    text = redact_secrets_in_text(task_text).strip()
    first = _SENTENCE_END.split(text, 1)[0].strip() if text else ""
    kind = "other"
    for name, rx in _KIND_RULES:
        if rx.search(text):
            kind = name
            break
    return {"text": first[:_PAIN_MAX], "kind": kind, "source": "task_text"}


def _data_access(task_text: str, files: Any) -> dict:
    paths = [f for f in files if isinstance(f, str)][:50] if isinstance(files, list) else []
    haystack = " ".join([task_text, *paths])
    sensitivity = "none"
    for name, rx in _SENSITIVITY_RULES:
        if rx.search(haystack):
            sensitivity = name
            break
    mode = "write"
    if _READ_FIRST_WORD.search(task_text) and not _WRITE_VERB.search(task_text):
        mode = "read"
    return {"mode": mode, "sensitivity": sensitivity,
            "files_named": len(paths), "source": "task_text+files"}


def _owner_of(project: Any) -> Any:
    """The project's GitHub owner when the project names one, else None."""
    if not isinstance(project, dict):
        return None
    for key in ("github_owner", "owner"):
        if _is_id(project.get(key)):
            return project[key]
    return None


def _blockers(data_access: dict, owner: Any) -> list:
    """Questions, only for a real blocker (write + secrets / no owner)."""
    questions: list[dict] = []
    if data_access["mode"] == "write":
        if data_access["sensitivity"] == "secrets":
            questions.append(dict(_Q_SECRETS))
        if owner is None:
            questions.append(dict(_Q_OWNER))
    return questions


def _roles(who: Any, tier: Any, owner: Any) -> dict:
    return {
        "payer": {"who": who, "source": "account", "tier": tier, "auto": True},
        "doer": {"who": who, "source": "requester", "auto": True},
        "data_owner": {"who": owner,
                       "source": "project" if owner else "unknown",
                       "auto": True},
    }


def build(task_text: Any, user: dict, project: Any, files: Any = None) -> dict:
    """Build the record (pure). Raises ValueError without a user id."""
    if not isinstance(user, dict) or not _is_id(user.get("user_id")):
        raise ValueError("user_id required")
    uid = user["user_id"]
    who = user.get("email") if _is_id(user.get("email")) else uid
    tier = user.get("tier") if _is_id(user.get("tier")) else None
    task = _clean_text(task_text)
    owner = _owner_of(project)
    data_access = _data_access(task, files)
    return {
        "roles": _roles(who, tier, owner),
        "pain": _pain(task),
        "data_access": data_access,
        "questions": _blockers(data_access, owner),
        "asked": 0,
        "created_at": time.time(),
    }


async def record_for_task_safe(db, *, task_id: Any, user: Any, project: Any,
                               task_text: Any, files: Any = None) -> dict | None:
    """Create-once record for a task. Never raises into the caller: the
    submit path must not depend on this. Returns the stored record, or None
    when the flag is OFF or anything is invalid/unavailable."""
    if not enabled():
        return None
    if not _is_id(task_id):
        logger.debug("discovery_record: bad task_id, skipped")
        return None
    try:
        rec = build(task_text, user, project, files)
        rec["user_id"] = user["user_id"]
        rec["project_id"] = (project.get("project_id")
                             if isinstance(project, dict) else None)
        try:
            await db.discovery_records.update_one(
                {"task_id": task_id}, {"$setOnInsert": rec}, upsert=True)
        except Exception as e:  # a lost upsert race is fine
            if "duplicate" not in type(e).__name__.lower():
                raise
        return await db.discovery_records.find_one(
            {"task_id": task_id, "user_id": user["user_id"]}, {"_id": 0})
    except Exception as e:  # noqa: BLE001
        logger.warning("discovery_record: skipped task_id=%s err=%s",
                       task_id, type(e).__name__)
        return None


async def get_for_task(db, task_id: Any, user_id: Any) -> dict | None:
    """Owner-only read. Non-string ids never reach Mongo."""
    if not _is_id(task_id) or not _is_id(user_id):
        return None
    return await db.discovery_records.find_one(
        {"task_id": task_id, "user_id": user_id}, {"_id": 0})
