"""Regression: Loop's eslint flags must be accepted by the pinned eslint@8.

Bug (main ef8c458): services/capabilities.py passes `--no-config-lookup`
(a flat-config flag) next to `--no-eslintrc` (an eslintrc flag). Under the
eslint@8 that the Dockerfile and CI pin, eslint exits 2 with
"Invalid option '--config-lookup'", so EVERY .js/.jsx/.ts/.tsx file fails
Loop verify (ok=False) even when the code is clean.
"""
import re
import shutil
import subprocess

import pytest

from services.capabilities import VERIFIED_LANGUAGES

ESLINT = shutil.which("eslint")


def _major():
    out = subprocess.run([ESLINT, "--version"], capture_output=True, text=True, check=False)
    m = re.search(r"v?(\d+)\.", out.stdout)
    return int(m.group(1)) if m else None


needs_pinned_eslint = pytest.mark.skipif(
    ESLINT is None or _major() != 8,
    reason="Dockerfile/CI pin eslint@8; the flag set is only defined for that major",
)

JS_EXTS = [e for e, (tool, _) in VERIFIED_LANGUAGES.items() if tool == "eslint"]


@needs_pinned_eslint
@pytest.mark.parametrize("ext", JS_EXTS)
def test_clean_file_lints_without_invalid_option_error(ext, tmp_path):
    _, flags = VERIFIED_LANGUAGES[ext]
    target = tmp_path / f"clean{ext}"
    target.write_text("const y = 1;\n", encoding="utf-8")
    r = subprocess.run(
        ["eslint", *flags, str(target)], capture_output=True, text=True, cwd=tmp_path, check=False
    )
    assert "Invalid option" not in r.stderr + r.stdout, r.stderr[:200]
    assert r.returncode == 0, (r.returncode, r.stdout[:200], r.stderr[:200])


@needs_pinned_eslint
def test_real_error_is_still_reported_not_swallowed(tmp_path):
    """Fix must not turn the linter into a no-op: an undefined name still fails."""
    _, flags = VERIFIED_LANGUAGES[".js"]
    target = tmp_path / "bad.js"
    target.write_text("undefinedThing();\n", encoding="utf-8")
    r = subprocess.run(
        ["eslint", *flags, str(target)], capture_output=True, text=True, cwd=tmp_path, check=False
    )
    assert r.returncode == 1 and "no-undef" in r.stdout


def test_every_js_language_entry_is_covered():
    assert set(JS_EXTS) == {".js", ".jsx", ".ts", ".tsx"}
