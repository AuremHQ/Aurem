"""Regression — test files must not leave fake/removed modules behind.

Bug (PR #414 follow-up, Lane D): several test files replaced REAL app
modules in sys.modules with fakes at import time (or popped them and
never put them back). Every test file collected/run after them then saw
the fake (`ImportError: cannot import name 'journey_watch_loop' from
'services.journey_watch' (unknown location)`, `module 'routers.admin'
has no attribute ...`, 401/503/TypeError cascades).

Each case runs the offending file in a fresh interpreter, with the real
app modules imported first, and asserts the identity of every watched
module is unchanged

  1. right after COLLECTION (import-time fakes must not outlive import), and
  2. after the file's tests have RUN (fixtures must restore what they fake).

A per-file subprocess keeps this test itself from being polluted.
"""
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

# Files that previously leaked (found by the per-file identity probe).
LEAKY_FILES = [
    "test_part14_v2tools.py",
    "test_p1k_mode_pill_and_judge_gate.py",
    "test_part14_mcp.py",
    "test_part15_admin_fixes.py",
    "test_iter212m172_five_fixes_and_timeout.py",
    "test_part89_web_skills.py",
    "test_ssot_model_id_no_drift.py",
    "test_part12b_group4_routers.py",
    "test_part89_free_scan_mount.py",
    "test_audit_p0_voice_contract.py",
    "test_iter96_sentry_live.py",
    "test_part89_engine.py",
]

_PROBE = textwrap.dedent(
    """
    import importlib, json, os, sys
    sys.path.insert(0, os.getcwd())
    PRELOAD = (
        "routers", "routers.chat", "routers.admin", "routers.cto_projects",
        "routers.cto_projects.github_browse", "routers.cto_projects.brain",
        "main", "services",
        "services.github_api_writer", "services.ora_chat.session",
        "services.ora_chat_v2.engine", "services.journey_watch", "services.local_tools", "services.dev_skills",
        "services.web_skills", "services.llm", "services.retry_guard",
        "services.ora_chat", "services.ora_chat_v2", "services.usage",
        "cto_services", "cto_services.auth", "cto_services.db", "core.task_type",
    )
    for n in PRELOAD:
        try:
            importlib.import_module(n)
        except Exception:
            pass
    WATCH = tuple(sorted(n for n in sys.modules
                         if n.split(".")[0] in ("main", "routers", "services", "core",
                                                "cto_services")))
    before = {n: id(sys.modules[n]) for n in WATCH}

    def attr_mismatches():
        # Dotted modules whose parent package attribute is a DIFFERENT
        # object than sys.modules[name] (a second copy was imported).
        bad = set()
        for n, m in list(sys.modules.items()):
            if "." not in n or n.split(".")[0] not in ("main", "routers", "services", "core", "cto_services"):
                continue
            parent, leaf = n.rsplit(".", 1)
            pm = sys.modules.get(parent)
            if pm is None or not hasattr(pm, leaf):
                continue
            attr = getattr(pm, leaf)
            if isinstance(attr, type(sys)) and attr is not m:
                bad.add(n)
        return bad

    mismatch_before = attr_mismatches()

    def diff():
        out = []
        for n, i in before.items():
            m = sys.modules.get(n)
            if m is None:
                out.append(n + " (removed)")
            elif id(m) != i:
                out.append(n + " (replaced)")
        for n in sorted(attr_mismatches() - mismatch_before):
            out.append(n + " (parent attribute != sys.modules)")
        for n, m in list(sys.modules.items()):
            if (n not in before
                    and n.split(".")[0] in ("main", "routers", "services", "core", "cto_services")
                    and getattr(m, "__spec__", None) is None):
                out.append(n + " (fake added)")
        return out

    import pytest
    target = sys.argv[1]
    common = ["-q", "--tb=no", "-p", "no:cacheprovider", "-p", "no:rerunfailures",
              "--timeout=60", "-o", "addopts="]
    pytest.main([target, "--collect-only"] + common)
    after_collect = diff()
    pytest.main([target] + common)
    after_run = diff()
    print("PROBE:" + json.dumps({"collect": after_collect, "run": after_run}))
    """
)


def _probe(fname):
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, f"tests/{fname}"],
        cwd=BACKEND, capture_output=True, text=True, timeout=240, check=False,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("PROBE:"):
            return json.loads(line[len("PROBE:"):])
    raise AssertionError(f"probe produced no result:\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}")


@pytest.mark.parametrize("fname", LEAKY_FILES)
def test_collecting_file_does_not_replace_real_modules(fname):
    assert _probe(fname)["collect"] == []


@pytest.mark.parametrize("fname", LEAKY_FILES)
def test_running_file_restores_real_modules(fname):
    assert _probe(fname)["run"] == []
