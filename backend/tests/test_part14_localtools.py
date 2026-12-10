"""Part XIV — local-tools guard fixes (backend/services/local_tools.py):
(a1/a3) empty-scope fail-closed, (a2) scope-path normalization,
(b1/b2) syntax gate fail-closed on broken tooling + skipped-flagging,
(c1/c2) _is_safe_repo_path traversal/absolute rejection.

Loads the REAL local_tools module with stubbed sibling imports (the
module needs DB/GitHub imports at module level). Backend root resolves
from PART14_BACKEND (default: this file's parents[1]) so the same file
runs against the fixed tree AND against pristine as a negative control.
"""
import asyncio
import importlib.util
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(os.environ.get(
    "PART14_BACKEND", Path(__file__).resolve().parents[1]))
SERVICES = BACKEND / "services"


def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    # Delegate any other attribute to the REAL module so `from <name>
    # import <other>` keeps working for every other test file
    # collected after this one (same fix as tests/p1e_stubs.py).
    # The old bare fake broke `from cto_services.db import
    # set_db/require_db`, `from services.github_api_writer import
    # fetch_file`, and `from services.vanguard_scanner import
    # DANGEROUS_PATTERNS` for later files. Defined attributes win,
    # so this file's own tests still see the fakes.
    _real = [None]

    def __getattr__(attr, _name=name, _real=_real):
        if _real[0] is None:
            import importlib
            saved = sys.modules.pop(_name, None)
            try:
                _real[0] = importlib.import_module(_name)
            finally:
                if saved is not None:
                    sys.modules[_name] = saved
        return getattr(_real[0], attr)

    m.__getattr__ = __getattr__
    sys.modules[name] = m
    return m


def _pkg(name, path=None):
    m = types.ModuleType(name)
    m.__path__ = [str(path)] if path else []
    sys.modules[name] = m
    return m


# 2026-12-07 CI fix: this file used to install ~20 sys.modules fakes
# (_pkg/_mod stubs for services.*, cto_services.*, core.*) at import
# time so the REAL local_tools.py could load in a "seed tree" without
# those siblings. The fakes stayed in sys.modules for the whole pytest
# session and shadowed the real modules for every test file collected
# after this one. All of those siblings exist in this tree now, so the
# real local_tools imports cleanly with no stubs at all.
import services.local_tools as lt  # noqa: E402

COMMIT_CALLS = []


async def _fake_commit_files(*a, **k):
    # 2026-12-07 CI fix: this recording helper survived the stub-block
    # removal above — the _recording_commit_stub fixture installs it as
    # services.github_api_writer.commit_files (scoped per test, with
    # the real module restored after). It is only a recorder, not a
    # sys.modules fake on its own.
    COMMIT_CALLS.append((a, k))
    return {"sha": "deadbeef", "html_url": "https://example/x"}
def _run(coro):
    return asyncio.run(coro)


# Autouse: re-install this file's recording commit stub before every
# test — test_part14_mcp.py shares this pytest process and registers
# its own sibling stubs at collection time; the commit recorder must
# be the one these tests assert on.
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _recording_commit_stub():
    # 2026-12-07 CI fix: this used to install the fake
    # services.github_api_writer with no restore — it leaked into
    # every later test file. Save and restore around each test.
    _prior = sys.modules.get("services.github_api_writer")
    sys.modules["services.github_api_writer"] = types.ModuleType(
        "services.github_api_writer")
    sys.modules["services.github_api_writer"].commit_files = \
        _fake_commit_files
    yield
    if _prior is None:
        sys.modules.pop("services.github_api_writer", None)
    else:
        sys.modules["services.github_api_writer"] = _prior


def _bin_ctx():
    return SimpleNamespace(bin_id="u1", repo_owner="o", repo_name="r",
                           branch="main", pat="tok", is_founder=False,
                           pid="p1")


def _ctx(**extra):
    ctx = {"user_id": "u1", "project_id": "p1", "bin_ctx": _bin_ctx()}
    ctx.update(extra)
    return ctx


# --- (c1/c2) _is_safe_repo_path --------------------------------------------
def test_safe_path_rejects_traversal_and_absolute():
    assert lt._is_safe_repo_path("../x") is False
    assert lt._is_safe_repo_path("/etc/x") is False
    assert lt._is_safe_repo_path("a/../../etc/passwd") is False
    assert lt._is_safe_repo_path("a/../b.py") is False


def test_safe_path_still_accepts_benign_and_blocks_charset():
    assert lt._is_safe_repo_path("foo.py") is True
    assert lt._is_safe_repo_path("a/b/c.py") is True
    assert lt._is_safe_repo_path("foo..py") is True  # ".." as substring
    assert lt._is_safe_repo_path("a b.py") is True
    assert lt._is_safe_repo_path("foo;rm -rf") is False
    assert lt._is_safe_repo_path("$(id)") is False
    assert lt._is_safe_repo_path("") is False
    assert lt._is_safe_repo_path(None) is False


# --- (a2) normalization -------------------------------------------------------
def test_normalize_scope_path():
    assert lt._normalize_scope_path("./foo.py") == "foo.py"
    assert lt._normalize_scope_path("src//foo.py") == "src/foo.py"
    assert lt._normalize_scope_path("src/./foo.py") == "src/foo.py"
    assert lt._normalize_scope_path("foo.py") == "foo.py"
    assert lt._normalize_scope_path("/foo.py") == "foo.py"
    assert lt._normalize_scope_path("") == ""


def test_scope_check_normalized_match_both_ways():
    ctx = {"scope_files": {"foo.py"}}
    assert lt._check_write_scope(
        "write_repo_file", {"path": "./foo.py"}, ctx) is None
    ctx = {"scope_files": {"./foo.py"}}  # prompt spelling
    assert lt._check_write_scope(
        "write_repo_file", {"path": "foo.py"}, ctx) is None
    ctx = {"scope_files": {"src/foo.py"}}
    assert lt._check_write_scope(
        "write_repo_file", {"path": "src//foo.py"}, ctx) is None
    # Still blocks genuinely different files.
    assert lt._check_write_scope(
        "write_repo_file", {"path": "src/other.py"}, ctx) is not None


def test_record_discovered_scope_stores_canonical():
    ctx = {}
    lt._record_discovered_scope("read_repo_file", {"path": "./foo.py"},
                                {"ok": True}, ctx)
    assert ctx["scope_files"] == {"foo.py"}, ctx


# --- (a1/a3) empty scope fails closed -------------------------------------------
def test_empty_scope_write_is_blocked():
    for ctx in ({}, {"user_prompt": "fix it"},
                {"user_prompt": "", "scope_files": set()}):
        r = lt._check_write_scope(
            "write_repo_file", {"path": "foo.py"}, ctx)
        assert r is not None and r.get("error_class") == "scope_blocked", \
            (ctx, r)
        assert r.get("system_signal") == "scope_blocked"


def test_write_to_prompt_named_file_still_passes_first_call():
    ctx = {"user_prompt": "fix the bug in foo.py please"}
    assert lt._check_write_scope(
        "write_repo_file", {"path": "foo.py"}, ctx) is None
    r = lt._check_write_scope(
        "write_repo_file", {"path": "other.py"}, ctx)
    assert r is not None and r["error_class"] == "scope_blocked"


def test_write_to_task_state_seeded_file_still_passes():
    ctx = {"scope_files": {"x.py"}}  # orchestrator task_state pre-seed
    assert lt._check_write_scope(
        "write_repo_file", {"path": "x.py"}, ctx) is None
    ctx = {"scope_files": {"x.py"}}
    r = lt._check_write_scope(
        "write_repo_file", {"path": "y.py"}, ctx)
    assert r is not None and r["error_class"] == "scope_blocked"


def test_check_write_scope_no_path_is_not_a_block():
    assert lt._check_write_scope("write_repo_file", {}, {}) is None


def test_invoke_local_tool_enforces_empty_scope(monkeypatch):
    async def _fake_write(ctx, args):
        return {"ok": True, "sha": "x"}

    monkeypatch.setitem(lt.LOCAL_TOOLS, "write_repo_file", _fake_write)
    r = _run(lt.invoke_local_tool(
        "write_repo_file", {"path": "foo.py"}, _ctx()))
    assert r["ok"] is False and r["error_class"] == "scope_blocked", r
    r = _run(lt.invoke_local_tool(
        "write_repo_file", {"path": "foo.py"},
        _ctx(user_prompt="please fix foo.py")))
    assert r["ok"] is True and r["sha"] == "x", r


# --- (b1/b2) syntax gate ---------------------------------------------------------
def _write_py(content, monkeypatch, gate_stub=None):
    if gate_stub is not None:
        monkeypatch.setattr(lt, "_run_syntax_check", gate_stub)
    # 2026-12-07 CI fix: write_repo_file runs the Vanguard scan BEFORE
    # the syntax gate. The old import-time fake scanner always returned
    # no findings; the real scanner flags `def broken(:` as a
    # python_syntax_error CRITICAL finding and blocks first, so the
    # syntax-gate tests never reached the gate under test. Hold
    # Vanguard open (scoped to the test via monkeypatch) so these
    # tests exercise the gate, not the scanner.
    import services.vanguard_scanner as _vg
    monkeypatch.setattr(_vg, "scan_file_blocks", lambda files: [])
    monkeypatch.setattr(_vg, "has_critical_or_high",
                        lambda findings: False)
    COMMIT_CALLS.clear()
    ctx = _ctx(user_prompt="fix foo.py")
    return _run(lt.write_repo_file(
        ctx, {"path": "foo.py", "content": content})), ctx


def test_syntax_gate_passes_and_records_passed(monkeypatch):
    # NOTE: the real _run_syntax_check shells out to `python`, which
    # does not exist on this VM (only python3) — so the passed branch
    # is driven with a stubbed gate returning "passed", and the real
    # binary path is left to CI/prod. The stub still exercises the
    # real write_repo_file wiring + result field.
    def _stub(*, content, file_path, ext):
        return {"has_errors": False, "errors": "", "skipped": False}

    r, _ = _write_py("x = 1\n", monkeypatch, _stub)
    assert r["ok"] is True, r
    assert r["syntax_gate"] == {"status": "passed"}, r
    assert len(COMMIT_CALLS) == 1


def test_syntax_gate_real_syntax_error_still_blocks(monkeypatch):
    # Same VM caveat as the passed test: the real py_compile binary
    # is absent here, so a real syntax error is simulated with a
    # stubbed gate returning has_errors (the has_errors branch is
    # pre-existing behaviour, unchanged by this lane).
    def _stub(*, content, file_path, ext):
        return {"has_errors": True, "errors": "SyntaxError: bad",
                "skipped": False}

    r, _ = _write_py("def broken(:\n", monkeypatch, _stub)
    assert r["ok"] is False and r["error"] == "syntax_gate_blocked", r
    assert r["syntax_errors"] == "SyntaxError: bad", r
    assert len(COMMIT_CALLS) == 0


def test_syntax_gate_missing_binary_blocks(monkeypatch):
    def _stub(*, content, file_path, ext):
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": "py_check:FileNotFoundError"}

    r, ctx = _write_py("x = 1\n", monkeypatch, _stub)
    assert r["ok"] is False, r
    assert r["error"] == "syntax_gate_blocked", r
    assert r["gate"] == "syntax_gate", r
    assert r["syntax_gate"] == {"status": "skipped",
                                "reason": "py_check:FileNotFoundError"}, r
    assert len(COMMIT_CALLS) == 0  # nothing committed
    assert {"path": "foo.py",
            "reason": "py_check:FileNotFoundError"} in \
        ctx.get("syntax_gate_skipped", [])


def test_syntax_gate_tmp_write_failure_blocks(monkeypatch):
    def _stub(*, content, file_path, ext):
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": "tmp_write:OSError"}

    r, _ = _write_py("x = 1\n", monkeypatch, _stub)
    assert r["ok"] is False and r["error"] == "syntax_gate_blocked", r
    assert len(COMMIT_CALLS) == 0


def test_syntax_gate_timeout_fails_open_but_is_flagged(monkeypatch):
    def _stub(*, content, file_path, ext):
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": "py_check:TimeoutExpired"}

    r, ctx = _write_py("x = 1\n", monkeypatch, _stub)
    assert r["ok"] is True, r  # timeout still ships (flake, not defect)
    assert r["syntax_gate"] == {"status": "skipped",
                                "reason": "py_check:TimeoutExpired"}, r
    assert {"path": "foo.py",
            "reason": "py_check:TimeoutExpired"} in \
        ctx.get("syntax_gate_skipped", [])
    assert len(COMMIT_CALLS) == 1


def test_syntax_gate_ts_type_only_errors_ship_but_flagged(monkeypatch):
    def _stub(*, content, file_path, ext):
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": "ts_only_type_errors"}

    monkeypatch.setattr(lt, "_run_syntax_check", _stub)
    COMMIT_CALLS.clear()
    ctx = _ctx(user_prompt="fix foo.ts")
    r = _run(lt.write_repo_file(
        ctx, {"path": "foo.ts", "content": "const x: number = 1;\n"}))
    assert r["ok"] is True, r
    assert r["syntax_gate"] == {"status": "skipped",
                                "reason": "ts_only_type_errors"}, r
    assert len(COMMIT_CALLS) == 1


def test_syntax_gate_explicit_override_allows_broken_tooling(monkeypatch):
    def _stub(*, content, file_path, ext):
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": "py_check:FileNotFoundError"}

    monkeypatch.setattr(lt, "_run_syntax_check", _stub)
    COMMIT_CALLS.clear()
    ctx = _ctx(user_prompt="fix foo.py")
    r = _run(lt.write_repo_file(ctx, {
        "path": "foo.py", "content": "x = 1\n",
        "allow_unverified_syntax": True}))
    assert r["ok"] is True, r
    assert r["syntax_gate"]["status"] == "skipped", r
    assert len(COMMIT_CALLS) == 1


def test_syntax_gate_not_run_for_ungated_extension(monkeypatch):
    COMMIT_CALLS.clear()
    ctx = _ctx(user_prompt="fix foo.md")
    r = _run(lt.write_repo_file(
        ctx, {"path": "foo.md", "content": "# hi\n"}))
    assert r["ok"] is True, r
    assert "syntax_gate" not in r, r
