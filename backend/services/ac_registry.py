"""
services/ac_registry.py — AC REGISTRY gate (2026-12-31).

Teji order: Dot wale teen gate Ora par bhi. Pehla gate ye hai.

Problem (pehle): plan ke acceptance criteria free-text strings the
(loop_task_specs.acceptance_criteria: list[str]). Machine-checkable
count = 0; ship-time par sirf ek LLM judge (loop_independent_verifier)
"yes/no" bolta tha — koi check asal me run nahi hota tha.

Rule (baad): Lead (planner) sirf registry check types emit kar sakta
hai. Har AC ek typed check hai:

    {"id": "ac1", "text": "...", "check": {"type": <registry type>, ...}}

Registry (8 machine types, Dot design ke same):
    tests_pass       {command: [..]}                  exit == 0
    file_exists      {path}
    file_sha         {path, sha256}
    command_exit     {command: [..], expect_exit: int}
    http_status      {url, expect_status: int}
    grep_count       {path, pattern, op, value}
    metric_threshold {metric, op, value}
    json_schema      {path, schema}  (JSON file vs JSON Schema)

Plus ek escape hatch, capped:
    manual           {}  — cap MANUAL_CAP=2 per task. Bina human
                     sign-off status UNVERIFIED rehta hai aur task
                     PROVEN nahi hota, chahe saare machine checks PASS
                     hon.

Type missing / registry se bahar / params galat = AC planning me hi
reject (validate_acceptance_criteria ok=False; planner ek repair
retry ke baad plan reject karta hai — loop_engine_plan).

Dry-run: kaam se pehle checks chalana. FAIL / NOT_RUN verdict hai,
script error NAHI — dry_run()/evaluate() check failure par kabhi
raise nahi karte. Jo cheez run hi nahi ho sakti (runner/http/metrics
context me nahi diya) wo NOT_RUN hai, PASS kabhi nahi (fail-closed).

Ye module pure hai: koi DB, koi LLM, koi network, koi subprocess.
Execution context caller deta hai:
    ctx = {
      "files":          {path: content_str},   # repo snapshot / diff
      "command_runner": callable(list[str]) -> int exit code,
      "http_get":       callable(url) -> int status,
      "metrics":        {name: number},
    }
Isi liye verifier (jiske paas sirf diff files hain) file checks run
kar sakta hai aur baaki NOT_RUN dikhata hai — jhootha PASS nahi.
"""
from __future__ import annotations

import hashlib
import json
import operator
import re
from typing import Any, Callable, Optional

MANUAL_CAP = 2
MANUAL_TYPE = "manual"

_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "==": operator.eq, "!=": operator.ne,
    ">=": operator.ge, "<=": operator.le,
    ">": operator.gt, "<": operator.lt,
}

# Registry: type -> required params (name -> python type(s)).
# Yehi list planner prompt me jaati hai; Lead iske bahar kuch emit
# kare to planning reject.
CHECK_TYPES: dict[str, dict[str, Any]] = {
    "tests_pass":       {"command": list},
    "file_exists":      {"path": str},
    "file_sha":         {"path": str, "sha256": str},
    "command_exit":     {"command": list, "expect_exit": int},
    "http_status":      {"url": str, "expect_status": int},
    "grep_count":       {"path": str, "pattern": str, "op": str,
                         "value": (int, float)},
    "metric_threshold": {"metric": str, "op": str, "value": (int, float)},
    "json_schema":      {"path": str, "schema": dict},
}


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_invented_path(p: str) -> bool:
    p = (p or "").strip()
    return (not p or p.startswith(("/", "~")) or ".." in p.split("/")
            or p.startswith(("dev/", "tmp/", "temp/"))
            or p in ("/dev/stdin", "/dev/null") or "stdin" in p)

def ground_criteria(criteria, files_to_change):
    """Drop planner-invented criteria; ground checks in changed files.
    Invented/temp/directory paths caused ship rejects. Keep valid typed
    checks on changed files; if none remain, file_exists per changed file."""
    files = [str(f) for f in (files_to_change or []) if str(f).strip()]
    kept = []
    for ac in criteria or []:
        if not isinstance(ac, dict):
            continue
        check = ac.get("check") or {}
        p = check.get("path")
        if isinstance(p, str) and (_is_invented_path(p) or (files and p not in files)):
            continue
        if check.get("type") in CHECK_TYPES or check.get("type") == MANUAL_TYPE:
            kept.append(ac)
    if not any((a.get("check") or {}).get("type") in CHECK_TYPES for a in kept):
        kept = [{"id": f"ac{i+1}", "text": f"{f} changed",
                 "check": {"type": "file_exists", "path": f}}
                for i, f in enumerate(files[:5])]
    return kept

def validate_acceptance_criteria(criteria: Any) -> dict:
    """Planning gate. Returns {ok, errors, machine_count,
    manual_count, total}. Kabhi raise nahi karta — planner errors
    ko repair prompt me daalta hai."""
    errors: list[str] = []
    if not isinstance(criteria, list) or not criteria:
        return {"ok": False,
                "errors": ["acceptance_criteria must be a non-empty list "
                           "of typed checks"],
                "machine_count": 0, "manual_count": 0, "total": 0}
    machine = manual = 0
    seen_ids: set[str] = set()
    for i, ac in enumerate(criteria):
        where = f"acceptance_criteria[{i}]"
        if not isinstance(ac, dict):
            errors.append(
                f"{where}: untyped criterion {ac!r:.60} — har AC ko "
                f"registry check type chahiye "
                f"({', '.join(sorted(CHECK_TYPES))}, ya capped 'manual')")
            continue
        ac_id = ac.get("id")
        if ac_id is not None:
            if str(ac_id) in seen_ids:
                errors.append(f"{where}: duplicate id {ac_id!r}")
            seen_ids.add(str(ac_id))
        if not str(ac.get("text") or "").strip():
            errors.append(f"{where}: text missing")
        check = ac.get("check")
        if not isinstance(check, dict) or not check.get("type"):
            errors.append(f"{where}: check.type missing — type na ho to "
                          f"AC reject")
            continue
        ctype = str(check["type"])
        if ctype == MANUAL_TYPE:
            manual += 1
            continue
        if ctype not in CHECK_TYPES:
            errors.append(
                f"{where}: check type {ctype!r} registry me nahi hai "
                f"(allowed: {', '.join(sorted(CHECK_TYPES))}, manual)")
            continue
        machine += 1
        for param, ptype in CHECK_TYPES[ctype].items():
            val = check.get(param)
            if val is None or (isinstance(val, str) and not val.strip()):
                errors.append(f"{where}: {ctype} check me {param!r} missing")
            elif ptype is int and not (isinstance(val, int)
                                       and not isinstance(val, bool)):
                errors.append(f"{where}: {ctype}.{param} int hona chahiye")
            elif ptype == (int, float) and not _is_number(val):
                errors.append(f"{where}: {ctype}.{param} number hona chahiye")
            elif ptype not in (int, (int, float)) \
                    and not isinstance(val, ptype):
                errors.append(
                    f"{where}: {ctype}.{param} {ptype.__name__} hona chahiye")
        if ctype in ("tests_pass", "command_exit"):
            cmd = check.get("command")
            if isinstance(cmd, list) and (
                    not cmd or not all(isinstance(c, str) and c for c in cmd)):
                errors.append(f"{where}: {ctype}.command non-empty "
                              f"list[str] hona chahiye")
        if ctype in ("grep_count", "metric_threshold") \
                and check.get("op") not in _OPS:
            errors.append(f"{where}: {ctype}.op in {sorted(_OPS)} hona chahiye")
        if ctype == "grep_count" and isinstance(check.get("pattern"), str):
            try:
                re.compile(check["pattern"])
            except re.error as e:
                errors.append(f"{where}: grep_count.pattern invalid regex: {e}")
        if ctype == "file_sha" and isinstance(check.get("sha256"), str) \
                and not re.fullmatch(r"[0-9a-fA-F]{64}", check["sha256"].strip()):
            errors.append(f"{where}: file_sha.sha256 64-char hex hona chahiye")
        if ctype == "http_status" and isinstance(check.get("url"), str) \
                and not check["url"].startswith(("http://", "https://")):
            errors.append(f"{where}: http_status.url http(s) hona chahiye")
        _p = check.get("path")
        if isinstance(_p, str) and _is_invented_path(_p):
            errors.append(f"{where}: invented path {_p!r} not allowed")
    if manual > MANUAL_CAP:
        errors.append(
            f"manual AC cap {MANUAL_CAP}/task hai, {manual} diye — "
            f"baaki ko machine check banao")
    return {"ok": not errors, "errors": errors,
            "machine_count": machine, "manual_count": manual,
            "total": len(criteria)}


def machine_checkable_count(criteria: Any) -> int:
    """Kitne AC asal me machine se check ho sakte hain. Legacy
    list[str] par 0 — yehi pehle/baad ka number hai."""
    if not isinstance(criteria, list):
        return 0
    n = 0
    for ac in criteria:
        if isinstance(ac, dict):
            ctype = str((ac.get("check") or {}).get("type") or "")
            if ctype in CHECK_TYPES:
                n += 1
    return n


def _row(ac: dict, idx: int, status: str, evidence: str) -> dict:
    check = ac.get("check") or {}
    return {"id": str(ac.get("id") or f"ac{idx + 1}"),
            "text": str(ac.get("text") or ""),
            "type": str(check.get("type") or ""),
            "status": status, "evidence": evidence[:300]}


def _run_machine_check(check: dict, ctx: dict) -> tuple[str, str]:
    """(status, evidence). FAIL/NOT_RUN normal verdict hai — raise
    sirf caller bug par bhi nahi, sab catch hokar NOT_RUN banta hai
    taaki dry-run kabhi script error na bane."""
    ctype = str(check.get("type") or "")
    files: dict = ctx.get("files") or {}
    try:
        if ctype == "file_exists":
            p = check["path"].rstrip("/")
            hit = p in files or any(k.startswith(p + "/") for k in files)
            return ("PASS", f"{p} present") if hit else ("FAIL", f"{p} missing")
        if ctype == "file_sha":
            p = check["path"]
            if p not in files:
                return "FAIL", f"{p} missing"
            got = hashlib.sha256(files[p].encode()).hexdigest()
            return ("PASS", f"sha256 match {p}") \
                if got == check["sha256"].strip().lower() \
                else ("FAIL", f"sha256 {got[:12]}… != expected "
                              f"{check['sha256'][:12]}…")
        if ctype == "grep_count":
            p = check["path"].rstrip("/")
            bodies = [files[p]] if p in files else [v for k, v in files.items() if k.startswith(p + "/")]
            if not bodies:
                return "FAIL", f"{p} missing"
            n = sum(len(re.findall(check["pattern"], b)) for b in bodies)
            ok = _OPS[check["op"]](n, check["value"])
            return ("PASS" if ok else "FAIL",
                    f"{check['pattern']!r} count={n} "
                    f"(want {check['op']} {check['value']})")
        if ctype == "json_schema":
            p = check["path"]
            if p not in files:
                return "FAIL", f"{p} missing"
            try:
                doc = json.loads(files[p])
            except ValueError as e:
                return "FAIL", f"{p} invalid JSON: {e}"
            # jsonschema requirements me hai; na mile to NOT_RUN,
            # kabhi khud ka aadha validator PASS nahi dega.
            try:
                import jsonschema
            except ImportError:
                return "NOT_RUN", "jsonschema package unavailable"
            try:
                jsonschema.validate(doc, check["schema"])
            except jsonschema.ValidationError as e:
                return "FAIL", f"schema: {e.message}"[:300]
            except jsonschema.SchemaError as e:
                return "FAIL", f"schema itself invalid: {e.message}"[:300]
            return "PASS", f"{p} matches schema"
        if ctype in ("tests_pass", "command_exit"):
            runner = ctx.get("command_runner")
            if not callable(runner):
                return "NOT_RUN", "no command_runner in context"
            expect = 0 if ctype == "tests_pass" else check["expect_exit"]
            got = runner(list(check["command"]))
            return ("PASS" if got == expect else "FAIL",
                    f"{' '.join(check['command'])} exit={got} want={expect}")
        if ctype == "http_status":
            getter = ctx.get("http_get")
            if not callable(getter):
                return "NOT_RUN", "no http_get in context"
            got = getter(check["url"])
            return ("PASS" if got == check["expect_status"] else "FAIL",
                    f"GET {check['url']} -> {got} "
                    f"want={check['expect_status']}")
        if ctype == "metric_threshold":
            metrics = ctx.get("metrics") or {}
            if check["metric"] not in metrics:
                return "NOT_RUN", f"metric {check['metric']!r} not measured"
            got = metrics[check["metric"]]
            ok = _is_number(got) and _OPS[check["op"]](got, check["value"])
            return ("PASS" if ok else "FAIL",
                    f"{check['metric']}={got} (want {check['op']} "
                    f"{check['value']})")
    except Exception as e:                                    # noqa: BLE001
        return "NOT_RUN", f"check error: {type(e).__name__}: {e}"[:300]
    return "NOT_RUN", f"unknown check type {ctype!r}"


def evaluate(criteria: Any, ctx: Optional[dict] = None, *,
             human_signoffs: Optional[dict] = None) -> dict:
    """Verdict table. proven=True sirf tab jab har machine check PASS
    ho AUR har manual AC par human sign-off ho. FAIL/NOT_RUN/
    UNVERIFIED me se kuch bhi ho to proven=False. Raise nahi karta."""
    ctx = ctx or {}
    signoffs = human_signoffs or {}
    rows: list[dict] = []
    if not isinstance(criteria, list):
        criteria = []
    for i, ac in enumerate(criteria):
        if not isinstance(ac, dict):
            rows.append({"id": f"ac{i + 1}", "text": str(ac), "type": "",
                         "status": "UNVERIFIED",
                         "evidence": "untyped criterion — machine check "
                                     "nahi ho sakta"})
            continue
        check = ac.get("check") or {}
        ctype = str(check.get("type") or "")
        if ctype == MANUAL_TYPE:
            ac_id = str(ac.get("id") or f"ac{i + 1}")
            sign = signoffs.get(ac_id)
            if isinstance(sign, dict) and sign.get("by"):
                rows.append(_row(ac, i, "PASS",
                                 f"human sign-off by {sign['by']}"
                                 f" at {sign.get('at') or '?'}"))
            else:
                rows.append(_row(ac, i, "UNVERIFIED",
                                 "manual AC — human sign-off pending"))
        elif ctype in CHECK_TYPES:
            status, evidence = _run_machine_check(check, ctx)
            rows.append(_row(ac, i, status, evidence))
        else:
            rows.append(_row(ac, i, "UNVERIFIED",
                             f"check type {ctype!r} registry me nahi"))
    proven = bool(rows) and all(r["status"] == "PASS" for r in rows)
    return {
        "rows": rows,
        "proven": proven,
        "machine_count": machine_checkable_count(criteria),
        "manual_count": sum(1 for r in rows if r["type"] == MANUAL_TYPE),
        "pass": sum(1 for r in rows if r["status"] == "PASS"),
        "fail": sum(1 for r in rows if r["status"] == "FAIL"),
        "not_run": sum(1 for r in rows if r["status"] == "NOT_RUN"),
        "unverified": sum(1 for r in rows if r["status"] == "UNVERIFIED"),
    }


def dry_run(criteria: Any, ctx: Optional[dict] = None) -> dict:
    """Kaam se pehle ka dry-run. FAIL yahan expected hai (kaam hua hi
    nahi) aur NOT_RUN ka matlab context adhoora hai — dono script
    error NAHI hain. Table wapas milti hai, exception nahi."""
    table = evaluate(criteria, ctx)
    table["dry_run"] = True
    return table


def planner_prompt_block() -> str:
    """Planner system prompt me jaane wala registry contract. Ek hi
    jagah se banta hai taaki prompt aur validator drift na karein."""
    lines = [
        '  "acceptance_criteria": [typed checks — REQUIRED, at least 1],',
        "Each acceptance criterion MUST be an object:",
        '  {"id": "ac1", "text": str, "check": {"type": <type>, ...params}}',
        "Allowed check types (registry — anything else is REJECTED):",
        '  tests_pass       {"command": ["pytest", "path", "-q"]}',
        '  file_exists      {"path": "relative/path"}',
        '  file_sha         {"path": "...", "sha256": "<64 hex>"}',
        '  command_exit     {"command": [...], "expect_exit": 0}',
        '  http_status      {"url": "https://...", "expect_status": 200}',
        '  grep_count       {"path": "...", "pattern": "regex", '
        '"op": "==", "value": 0}',
        '  metric_threshold {"metric": "coverage_pct", "op": ">=", '
        '"value": 80}',
        '  json_schema      {"path": "config.json", "schema": {...}}',
        f'  manual           {{}} — ONLY for what a machine cannot '
        f'check; max {MANUAL_CAP} per task; a human must sign off '
        f'or the task is not proven.',
        "Prefer machine checks. A criterion without a registry type "
        "rejects the whole plan.",
    ]
    return "\n".join(lines)
