"""Scope import-time ``sys.modules`` fakes to ONE test module's run.

Some test files must replace real app modules with fakes while their own
tests run (a router imported with stubbed heavy deps, a fake
``services.journey_watch`` ...). Installing those fakes at import time
leaves them in ``sys.modules`` from collection until the very end of the
session, so every test file that runs earlier — or later, when the file
forgets to clean up — sees the fake instead of the real module
(``ImportError: cannot import name 'journey_watch_loop' from
'services.journey_watch' (unknown location)``).

Usage in a test module that cannot avoid import-time stubbing::

    import sysmodules_scope
    _SNAP = sysmodules_scope.snapshot()
    ...                      # import-time stubbing / loading as before
    _SCOPE = sysmodules_scope.capture_and_revert(_SNAP)

    @pytest.fixture(scope="module", autouse=True)
    def _scoped_modules():
        with sysmodules_scope.applied(_SCOPE):
            yield

Everything the module did to ``sys.modules`` after the snapshot is undone
right away (so nothing leaks into collection of other files) and is
re-applied only while this module's own tests run, then undone again.
"""
import contextlib
import sys

_ABSENT = object()


def snapshot():
    """Shallow copy of sys.modules as it is right now."""
    return dict(sys.modules)


def capture_and_revert(snap):
    """Undo every sys.modules change made since ``snap``.

    Returns ``{name: module-or-_ABSENT}`` describing the state the module
    wants while its tests run (``_ABSENT`` = the module removed the name).
    """
    wanted = {}
    for name, mod in list(sys.modules.items()):
        if snap.get(name, _ABSENT) is not mod:
            wanted[name] = mod
    for name in snap:
        if name not in sys.modules:
            wanted[name] = _ABSENT
    for name in wanted:
        _set(name, snap.get(name, _ABSENT))
    return wanted


def _set(name, mod):
    if mod is _ABSENT:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = mod


@contextlib.contextmanager
def applied(wanted):
    """Install ``wanted`` for the duration of the block, then restore the
    exact objects that were in sys.modules before."""
    prior = {name: sys.modules.get(name, _ABSENT) for name in wanted}
    for name, mod in wanted.items():
        _set(name, mod)
    try:
        yield
    finally:
        for name, mod in prior.items():
            _set(name, mod)
