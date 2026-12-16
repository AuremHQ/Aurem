"""Iter 428 — importing tests/test_mcp_ora_chat_protocol.py must not leave
stub modules behind in sys.modules.

Root cause (main CI, run on f146ff88, 2026-12-12): that file (added in #424)
replaced `services`, `services.rate_limiter`, `routers` and `routers.oauth`
in sys.modules at IMPORT time and never restored them. pytest imports every
test file before running any test, so from then on `services` was a bare
stub: the autouse fixture in conftest.py failed with
"cannot import name 'reset_buckets_for_tests' from 'services.rate_limiter'
(unknown location)" and "'services' is not a package" for ~10,000 tests
("10269 tests errored, locked baseline 62").
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

TARGET = Path(__file__).resolve().parent / "test_mcp_ora_chat_protocol.py"
WATCHED = ("services", "services.rate_limiter", "services.admin_gateway_keys",
           "services.mcp_ora_chat_tools", "routers", "routers.oauth")


def _snapshot():
    return {k: sys.modules.get(k) for k in WATCHED}


def _load_target_fresh():
    spec = importlib.util.spec_from_file_location("_iter428_probe", TARGET)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_importing_the_mcp_test_file_leaves_sys_modules_untouched():
    # make sure the real modules are loaded first, so identity is meaningful
    import routers  # noqa: F401
    import services.rate_limiter  # noqa: F401

    before = _snapshot()
    try:
        _load_target_fresh()
        after = _snapshot()
    finally:
        # never leave pollution behind even when this test fails
        for k, v in before.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    assert after == before


def test_real_rate_limiter_still_has_reset_helper():
    from services.rate_limiter import reset_buckets_for_tests

    assert callable(reset_buckets_for_tests)
