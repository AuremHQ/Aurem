#!/usr/bin/env python3
"""Ratchet gate: a quality count may go down, never up.

Legacy findings are frozen in .ci-baselines/<name>.txt — the ONE baseline
source, written only by this script (`--write`), never hand-edited:

    # ratchet baseline — written by scripts/scaffold/ratchet.py --write
    count: 8156
    burn_down_by: 2027-06-30
    owner: teji

CI fails closed when: the count rose above the baseline, the count fell
below it but the baseline was not lowered in the same change (run the
tool again with `--write`), the baseline is missing/malformed/has no
owner or burn_down_by, the burn_down_by date passed with findings left,
or pip-audit reports an id not in the known list. `--write` refuses to
raise a baseline; raising one is a reviewed decision, not a script run.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from pathlib import Path

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
DEFAULT_DIR = Path(__file__).resolve().parents[2] / ".ci-baselines"


def _safe_name(name: str) -> str:
    if not _NAME.match(name):
        raise ValueError(f"invalid baseline name: {name!r}")
    return name


def _parse_baseline(raw: str) -> dict:
    """count/owner/burn_down_by from a baseline file; {} fields if absent.

    A legacy plain-integer file parses as count-only, so check_count can
    fail it closed for missing metadata while --write can still convert
    it at the same count.
    """
    raw = raw.strip()
    if raw.isdigit():
        return {"count": int(raw)}
    out: dict = {}
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or ":" not in ln:
            continue
        key, _, val = ln.partition(":")
        out[key.strip()] = val.strip()
    if str(out.get("count", "")).isdigit():
        out["count"] = int(out["count"])
    return out


def _valid_date(val: str) -> bool:
    try:
        datetime.date.fromisoformat(val)
        return True
    except (ValueError, TypeError):
        return False


def check_count(name: str, current: int, base_dir: Path,
                today: datetime.date | None = None) -> tuple[bool, str]:
    path = Path(base_dir) / f"{_safe_name(name)}.txt"
    if not path.is_file():
        return False, f"{name}: baseline file missing ({path.name})"
    meta = _parse_baseline(path.read_text())
    base = meta.get("count")
    if not isinstance(base, int) or base < 0:
        return False, f"{name}: baseline malformed (no count)"
    if not meta.get("owner") or not _valid_date(meta.get("burn_down_by", "")):
        return False, (f"{name}: baseline missing owner/burn_down_by; "
                       f"rewrite it with ratchet.py --write --owner <o> "
                       f"--burn-down-by <YYYY-MM-DD>")
    if current > base:
        return False, f"{name}: {current} findings > baseline {base} (new findings added)"
    if current < base:
        return False, (f"{name}: {current} < baseline {base}; lower the baseline "
                       f"in this same change: rerun with --write")
    if base > 0 and (today or datetime.date.today()) > \
            datetime.date.fromisoformat(meta["burn_down_by"]):
        return False, (f"{name}: burn_down_by {meta['burn_down_by']} passed with "
                       f"{base} findings left (owner {meta['owner']}); burn down "
                       f"or extend the date in a reviewed change")
    return True, f"{name}: {current} == baseline {base}"


def write_baseline(name: str, current: int, base_dir: Path,
                   owner: str | None = None,
                   burn_down_by: str | None = None) -> str:
    """The only writer of baseline files. Refuses to raise a baseline."""
    if current < 0:
        raise ValueError(f"{name}: negative count {current}")
    path = Path(base_dir) / f"{_safe_name(name)}.txt"
    meta = _parse_baseline(path.read_text()) if path.is_file() else {}
    old = meta.get("count")
    if isinstance(old, int) and current > old:
        raise ValueError(f"{name}: refusing to raise baseline {old} -> {current}")
    owner = owner or meta.get("owner")
    burn_down_by = burn_down_by or meta.get("burn_down_by")
    if not owner or not _valid_date(burn_down_by or ""):
        raise ValueError(f"{name}: --write needs --owner and a valid "
                         f"--burn-down-by YYYY-MM-DD")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# ratchet baseline — written by "
                    "scripts/scaffold/ratchet.py --write; do not hand-edit\n"
                    f"count: {current}\n"
                    f"burn_down_by: {burn_down_by}\n"
                    f"owner: {owner}\n")
    return f"{name}: baseline written {old if isinstance(old, int) else '-'} -> {current}"


def count_ruff(out: str) -> int:
    return sum(1 for ln in out.splitlines() if re.match(r"^\S+:\d+:\d+: ", ln))


def count_mypy(out: str) -> int:
    return sum(1 for ln in out.splitlines() if ": error:" in ln)


def count_bandit(out: str) -> int:
    try:
        return len(json.loads(out)["results"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("bandit output is not valid JSON") from exc


def count_pytest(out: str) -> int:
    """failed + errors from pytest's final summary line; no summary = fail closed."""
    for ln in reversed(out.splitlines()):
        if re.search(r"\b(passed|failed|errors?|skipped)\b.* in [0-9.]+s", ln):
            return sum(int(n) for n, kind in re.findall(r"(\d+) (failed|errors?)\b", ln))
    raise ValueError("no pytest summary line found")


def check_audit(out: str, base_dir: Path) -> tuple[bool, str]:
    known_file = Path(base_dir) / "pip-audit-known.txt"
    if not known_file.is_file():
        return False, "pip-audit: known-ids file missing"
    known = {ln.strip() for ln in known_file.read_text().splitlines()
             if ln.strip() and not ln.startswith("#")}
    try:
        deps = json.loads(out)["dependencies"]
        found = {v["id"] for d in deps for v in d.get("vulns", [])}
    except (ValueError, KeyError, TypeError):
        return False, "pip-audit: output is not valid JSON"
    new = sorted(found - known)
    if new:
        return False, "pip-audit: NEW vulnerabilities: " + ", ".join(new)
    return True, f"pip-audit: {len(found)} known ids, no new ones"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("count")
    c.add_argument("name")
    c.add_argument("value", type=int)
    c.add_argument("--dir", default=str(DEFAULT_DIR))
    parsers = [c]
    for tool in ("ruff", "mypy", "bandit", "pytest", "audit"):
        t = sub.add_parser(tool, help=f"read {tool} output on stdin")
        t.add_argument("--dir", default=str(DEFAULT_DIR))
        parsers.append(t)
    for t in parsers:
        t.add_argument("--write", action="store_true",
                       help="write the baseline (lower or first write only)")
        t.add_argument("--owner")
        t.add_argument("--burn-down-by")
    a = ap.parse_args(argv)
    d = Path(a.dir)
    try:
        if a.cmd == "audit":
            ok, msg = check_audit(sys.stdin.read(), d)
        else:
            if a.cmd == "count":
                name, current = a.name, a.value
            else:
                fn = {"ruff": count_ruff, "mypy": count_mypy,
                      "bandit": count_bandit, "pytest": count_pytest}[a.cmd]
                name, current = a.cmd, fn(sys.stdin.read())
            if a.write:
                msg = write_baseline(name, current, d, owner=a.owner,
                                     burn_down_by=a.burn_down_by)
                ok = True
            else:
                ok, msg = check_count(name, current, d)
    except ValueError as exc:
        print(f"FAIL {exc}")
        return 1
    print(("OK   " if ok else "FAIL ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
