"""scripts/ci_trufflehog_summary.py — name a VERIFIED trufflehog finding safely.

The CI secret-scan gate used to fail with only a count. This prints, for
each VERIFIED finding, the detector, file and line so the owner knows what
to rotate. It never prints Raw / RawV2 / Redacted / ExtraData: location
only, no credential material.

Usage: python scripts/ci_trufflehog_summary.py /tmp/trufflehog.jsonl [--unverified]
Always exits 0 (the gate step decides pass/fail).
"""
import json
import re
import sys

MAX_LISTED = 25
_UNSAFE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")


def _clean(value, limit=200):
    text = _UNSAFE.sub(" ", str(value)).strip()
    # A leading "::" would be read by GitHub Actions as a workflow command.
    text = text.replace("::", ": :")
    return text[:limit] or "unknown"


def _location(row):
    fs = (((row.get("SourceMetadata") or {}).get("Data") or {}).get("Filesystem")) or {}
    return _clean(fs.get("file", "unknown")), _clean(fs.get("line", "unknown"), 20)


def summarize(rows):
    rows = [r for r in rows if isinstance(r, dict)]
    verified = [r for r in rows if r.get("Verified")]
    head = (f"Trufflehog redacted summary: total={len(rows)} "
            f"verified={len(verified)} unverified={len(rows) - len(verified)}")
    out = [head]
    for r in verified[:MAX_LISTED]:
        file, line = _location(r)
        out.append(f"  VERIFIED detector={_clean(r.get('DetectorName', 'unknown'), 60)} "
                   f"file={file} line={line}")
    if len(verified) > MAX_LISTED:
        out.append(f"  ... {len(verified) - MAX_LISTED} more verified not listed")
    return out


def summarize_unverified(rows):
    """Location of UNVERIFIED findings (detector/file/line), never the value."""
    rows = [r for r in rows if isinstance(r, dict) and not r.get("Verified")]
    out = [f"Trufflehog unverified locations: unverified={len(rows)}"]
    for r in rows[:MAX_LISTED]:
        file, line = _location(r)
        out.append(f"  UNVERIFIED detector={_clean(r.get('DetectorName', 'unknown'), 60)} "
                   f"file={file} line={line}")
    if len(rows) > MAX_LISTED:
        out.append(f"  ... {len(rows) - MAX_LISTED} more unverified not listed")
    return out


def _load(path):
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    fn = summarize_unverified if "--unverified" in sys.argv else summarize
    for line in fn(_load(args[0] if args else "")):
        print(line)
