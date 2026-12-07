"""Unit tests for tests/sysmodules_scope.py (Lane D, PR #414 follow-up)."""
import sys
import types

import sysmodules_scope as scope

_REAL = "lane_d_scope_real_mod"
_NEW = "lane_d_scope_new_mod"
_GONE = "lane_d_scope_gone_mod"


def _clean():
    for n in (_REAL, _NEW, _GONE):
        sys.modules.pop(n, None)


def test_capture_reverts_added_replaced_and_removed_then_applied_reinstalls():
    _clean()
    real = types.ModuleType(_REAL)
    gone = types.ModuleType(_GONE)
    sys.modules[_REAL] = real
    sys.modules[_GONE] = gone
    try:
        snap = scope.snapshot()
        fake = types.ModuleType(_REAL)
        new = types.ModuleType(_NEW)
        sys.modules[_REAL] = fake          # replaced
        sys.modules[_NEW] = new            # added
        sys.modules.pop(_GONE)             # removed
        wanted = scope.capture_and_revert(snap)
        # everything reverted immediately
        assert sys.modules[_REAL] is real
        assert _NEW not in sys.modules
        assert sys.modules[_GONE] is gone
        with scope.applied(wanted):
            assert sys.modules[_REAL] is fake
            assert sys.modules[_NEW] is new
            assert _GONE not in sys.modules
        # and fully restored afterwards
        assert sys.modules[_REAL] is real
        assert _NEW not in sys.modules
        assert sys.modules[_GONE] is gone
    finally:
        _clean()


def test_applied_restores_even_when_the_body_raises():
    _clean()
    real = types.ModuleType(_REAL)
    sys.modules[_REAL] = real
    try:
        snap = scope.snapshot()
        sys.modules[_REAL] = types.ModuleType(_REAL)
        wanted = scope.capture_and_revert(snap)
        try:
            with scope.applied(wanted):
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        assert sys.modules[_REAL] is real
    finally:
        _clean()


def test_no_changes_means_empty_scope():
    snap = scope.snapshot()
    assert scope.capture_and_revert(snap) == {}
    with scope.applied({}):
        pass
