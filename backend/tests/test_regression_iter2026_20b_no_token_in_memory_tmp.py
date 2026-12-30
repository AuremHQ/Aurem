"""Regression: no auth-token literal may be tracked under memory/tmp/.

Bug (main f8d398c): `memory/tmp/tok` was committed. It holds a real, signed
HS256 JWT with is_admin=true (expired 2026-09-14, so not usable as a bearer
now, but it is a signed admin credential sitting in git history/tree).
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JWT = re.compile(rb"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")


def _tracked(prefix):
    out = subprocess.run(
        ["git", "ls-files", "-z", prefix], capture_output=True, cwd=ROOT, check=True
    ).stdout
    return [p for p in out.split(b"\0") if p]


def test_memory_tmp_has_no_tracked_jwt():
    leaks = []
    for raw in _tracked("memory/tmp"):
        path = ROOT / raw.decode()
        if path.is_file() and JWT.search(path.read_bytes()):
            leaks.append(raw.decode())
    assert leaks == [], f"JWT literal tracked: {leaks}"


def test_the_stray_tok_file_is_not_tracked():
    assert b"memory/tmp/tok" not in _tracked("memory/tmp")


def test_detector_catches_a_jwt_shaped_string():
    sample = b"x eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoiYSJ9.c2lnbmF0dXJlMTIz y"
    assert JWT.search(sample)
    assert not JWT.search(b"plain text with a.b.c dots")


def test_detector_ignores_empty_and_unicode():
    assert not JWT.search(b"")
    assert not JWT.search("t\u00e9st \u2603".encode())
