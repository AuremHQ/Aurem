"""Regression — test_p1c_routers_registry router stubs must not leak.

Bug (PR #414 follow-up, Lane D): `_install_router_stubs` in
tests/test_p1c_routers_registry.py overwrote the REAL `routers.*`
modules in sys.modules with fakes and `_remove_modules` then just
popped them. Every later test file re-imported fresh copies of
`routers.chat` / `routers.admin` / ... while submodules such as
`routers.chat.deps` stayed cached, so the new package objects had no
`deps` attribute (`AttributeError: module 'routers.chat' has no
attribute 'deps'`, 35 errors in test_phase2c_chat_router.py) and
patches aimed at the old module objects silently missed.

Contract: after install + remove, sys.modules holds the SAME module
objects it held before (and anything that was absent is absent).
"""
import importlib
import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_p1c():
    spec = importlib.util.spec_from_file_location(
        "p1c_registry_under_test", HERE / "test_p1c_routers_registry.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _real_modules():
    for name in ("routers", "routers.chat", "routers.chat.deps"):
        importlib.import_module(name)


def test_install_and_remove_restores_identical_real_modules():
    _real_modules()
    p1c = _load_p1c()
    watched = [n for n in list(sys.modules)
               if n == "routers" or n.startswith("routers.")
               or n == "routers_registry"]
    assert "routers.chat" in watched and "routers.chat.deps" in watched
    before = {n: sys.modules[n] for n in watched}
    absent_before = {"routers.__p1c_never_existed__"}

    created = p1c._install_router_stubs(include_probe=True)
    # the stubs really replaced the real modules while installed
    assert sys.modules["routers.chat"] is not before["routers.chat"]
    p1c._remove_modules(created)

    for name, mod in before.items():
        assert sys.modules.get(name) is mod, f"{name} was not restored"
    for name in absent_before:
        assert name not in sys.modules


def test_real_chat_package_still_exposes_deps_after_stub_roundtrip():
    _real_modules()
    p1c = _load_p1c()
    created = p1c._install_router_stubs(include_probe=False)
    p1c._remove_modules(created)
    import routers.chat as chat_pkg
    assert hasattr(chat_pkg, "deps")
    assert chat_pkg.deps is sys.modules["routers.chat.deps"]


def test_modules_created_by_stubs_but_absent_before_are_removed():
    _real_modules()
    p1c = _load_p1c()
    prior_registry = sys.modules.pop("routers_registry", None)
    try:
        created = p1c._install_router_stubs(include_probe=False)
        p1c._remove_modules(created)
        assert "routers_registry" not in sys.modules
    finally:
        if prior_registry is not None:  # leave sys.modules as we found it
            sys.modules["routers_registry"] = prior_registry
