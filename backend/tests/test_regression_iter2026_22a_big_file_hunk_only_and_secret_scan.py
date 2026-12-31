"""2026-12-31 SPG live: a small patch request on a 1191-line Dart file
(api_service.dart) made ORA rewrite the whole file (1798 changed lines),
and the security scan then flagged the OLD token storage key name as a
hardcoded secret. 8 loops failed, nothing shipped.

Root causes pinned here (all behavioural, nothing reads source text):
  1. whole-file rewrite of a big file was accepted whatever its diff size;
  2. retries after a failed patch could go WIDER (never allowed now);
  3. the lint/secret gate had no base content, so untouched old lines were
     judged as new; the verify filter also looked up the wrong dict key
     ("file"/"path" vs the scanner's "filepath") and dropped nothing;
  4. a token STORAGE KEY NAME (e.g. 'spg_access_token_storage_key_v1') was
     treated as a secret VALUE.
"""
from __future__ import annotations

from itertools import pairwise

import pytest

from services import loop_hunks as H
from services import vanguard_scanner as VG
from services.design_linter import lint_file_blocks
from services.vanguard_verify_agent import (
    changed_lines_map,
    filter_findings_to_changed_lines,
)

PATH = "app/lib/services/api_service.dart"
KEYLINE = "  static const String kAccessToken = 'spg_access_token_storage_key_v1';"


def _big_dart(n_lines: int = 1191) -> str:
    body = [f"  Future<int> method{i}() async {{ return {i}; }}" for i in range(n_lines - 3)]
    return "\n".join(["class ApiService {", KEYLINE, *body, "}"]) + "\n"


def _fake_vendor_secret() -> str:
    # built at runtime so no secret-shaped literal sits in the repo
    return "AKIA" + "IOSFODNN7" + "EXAMPLE"


# ── 1. diff size gate ──────────────────────────────────────────────
def test_diff_stats_counts_added_plus_removed():
    a = "a\nb\nc\n"
    assert H.diff_stats(a, a) == 0
    assert H.diff_stats(a, "a\nB\nc\n") == 2
    assert H.diff_stats("", "x\ny\n") == 2
    assert H.diff_stats(a, "") == 3


def test_big_file_rewrite_with_huge_diff_is_rejected_for_patch_fallback():
    cur = _big_dart()
    assert len(cur.split("\n")) > H.BIG_FILE_LINES
    rewrite = "\n".join(f"  // rewritten line {i}" for i in range(1798)) + "\n"
    assert H.needs_patch_fallback(cur, rewrite) is True


def test_big_file_rewrite_with_small_diff_is_still_fine():
    cur = _big_dart()
    small = cur.replace("return 7; }", "return 70; }")
    assert 0 < H.diff_stats(cur, small) <= 4
    assert H.needs_patch_fallback(cur, small) is False


def test_small_file_large_rewrite_is_not_blocked():
    cur = "\n".join(f"line {i}" for i in range(50)) + "\n"
    new = "\n".join(f"other {i}" for i in range(50)) + "\n"
    assert H.diff_stats(cur, new) == 100
    assert H.needs_patch_fallback(cur, new) is False


def test_limit_boundary_is_exact():
    cur = _big_dart()
    lines = cur.split("\n")
    # change exactly MAX_DIFF_LINES // 2 lines -> add+del == MAX_DIFF_LINES
    for i in range(10, 10 + H.MAX_DIFF_LINES // 2):
        lines[i] = lines[i] + " // x"
    at_limit = "\n".join(lines)
    assert H.diff_stats(cur, at_limit) == H.MAX_DIFF_LINES
    assert H.exceeds_diff_limit(cur, at_limit) is False
    lines[10 + H.MAX_DIFF_LINES // 2] += " // y"
    assert H.exceeds_diff_limit(cur, "\n".join(lines)) is True


@pytest.mark.parametrize(
    "cur,new", [("", "x\n" * 5000), (None, "x"), ("a", None)],
    ids=["empty-original", "none-original", "none-new"])
def test_diff_limit_handles_empty_and_none(cur, new):
    assert H.exceeds_diff_limit(cur, new) is False  # new file / nothing to compare


# ── 2. patch ladder: smaller only, 3 tries, then honest None ───────
async def test_ladder_never_widens_and_stops_after_three(monkeypatch):
    seen: list[tuple[int, int]] = []
    real = H.select_window

    def spy(content, hint, context_lines=20, max_chars=H.DEFAULT_MAX_CHARS):
        seen.append((context_lines, max_chars))
        return real(content, hint, context_lines, max_chars)

    monkeypatch.setattr(H, "select_window", spy)
    calls = 0

    async def llm(_prompt: str) -> str:
        nonlocal calls
        calls += 1
        return "<<<<<<< SEARCH\nnot in the file\n=======\nx\n>>>>>>> REPLACE"

    out = await H.patch_large_file(_big_dart(), "change method5", PATH, llm)
    assert out is None
    assert calls == 3
    assert len(seen) == 3
    for (c1, m1), (c2, m2) in pairwise(seen):
        assert c2 <= c1 and m2 <= m1 and (c2, m2) != (c1, m1)


async def test_truncated_reply_also_walks_down_and_stops_at_three(monkeypatch):
    seen = []
    real = H.select_window
    monkeypatch.setattr(
        H, "select_window",
        lambda c, h, cl=20, mc=H.DEFAULT_MAX_CHARS: (seen.append((cl, mc)), real(c, h, cl, mc))[1])
    calls = 0

    async def llm(_p: str) -> str:
        nonlocal calls
        calls += 1
        return "<<<<<<< SEARCH\nfoo\n=======\nbar"  # cut off

    assert await H.patch_large_file(_big_dart(), "t", PATH, llm) is None
    assert calls == 3 and seen == sorted(seen, reverse=True)


async def test_oversized_hunk_result_is_rejected_then_smaller_one_wins():
    cur = _big_dart()
    lines = cur.split("\n")
    big_search = "\n".join(lines[10:10 + 150])
    big_reply = (f"<<<<<<< SEARCH\n{big_search}\n=======\n"
                 + "\n".join(f"  // new {i}" for i in range(150)) + "\n>>>>>>> REPLACE")
    small_reply = ("<<<<<<< SEARCH\n  Future<int> method5() async { return 5; }\n=======\n"
                   "  Future<int> method5() async { return 55; }\n>>>>>>> REPLACE")
    replies = iter([big_reply, small_reply])
    prompts: list[str] = []

    async def llm(p: str) -> str:
        prompts.append(p)
        return next(replies)

    out = await H.patch_large_file(cur, "make method5 return 55", PATH, llm)
    assert out is not None and len(prompts) == 2
    assert "diff" in prompts[1].lower()  # the retry says why the first was refused
    assert H.diff_stats(cur, out) == 2


# ── live-proof analogue: <30 line patch on a 1191-line file ────────
async def test_small_patch_on_1191_line_file_ships_under_30_changed_lines():
    cur = _big_dart(1191)
    assert len(cur.rstrip("\n").split("\n")) == 1191
    calls = 0

    async def llm(_p: str) -> str:
        nonlocal calls
        calls += 1
        return ("<<<<<<< SEARCH\n  Future<int> method100() async { return 100; }\n=======\n"
                "  Future<int> method100() async { return 101; }\n"
                "  Future<void> refreshSession() async {}\n>>>>>>> REPLACE")

    out = await H.patch_large_file(cur, "add refreshSession near method100", PATH, llm)
    assert out is not None and calls == 1
    assert 0 < H.diff_stats(cur, out) < 30
    assert KEYLINE in out  # untouched old line survives byte-for-byte
    assert H.needs_patch_fallback(cur, out) is False


# ── 3. scan only judges lines the patch changed ────────────────────
def test_old_token_key_name_line_never_blocks_with_or_without_base():
    orig = _big_dart()
    new = orig.replace("return 7; }", "return 70; }")
    assert lint_file_blocks({PATH: new})["blocked"] is False
    assert lint_file_blocks({PATH: new}, base_blocks={PATH: orig})["blocked"] is False


def test_untouched_old_line_is_not_blamed_on_the_patch_when_base_given():
    legacy = "  static const String kAuthToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF';"
    orig = _big_dart().replace(KEYLINE, legacy)
    new = orig.replace("return 7; }", "return 70; }")
    # fault on main: no base -> the old line is judged as if the patch added it
    assert lint_file_blocks({PATH: new})["blocked"] is True
    r = lint_file_blocks({PATH: new}, base_blocks={PATH: orig})
    assert r["blocked"] is False, r["block_reasons"]


def test_real_secret_added_on_changed_line_is_still_blocked():
    orig = _big_dart()
    new = orig.replace("return 7; }", f"return 7; }} // k={_fake_vendor_secret()}")
    r = lint_file_blocks({PATH: new}, base_blocks={PATH: orig})
    assert r["blocked"] is True


def test_secret_copy_of_flagged_line_added_later_is_still_caught():
    orig = _big_dart()
    dup = "  static const String kAuthToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF';"
    new = orig.replace(KEYLINE, KEYLINE + "\n" + dup)
    r = lint_file_blocks({PATH: new}, base_blocks={PATH: orig})
    assert r["blocked"] is True


def test_new_file_has_no_base_so_everything_is_judged():
    bad = f"const k = '{_fake_vendor_secret()}';\n"
    assert lint_file_blocks({"a.js": bad}, base_blocks={})["blocked"] is True


def test_verify_filter_drops_preexisting_finding_using_scanner_keys():
    orig = _big_dart()
    new = orig.replace("return 7; }", "return 70; }")
    findings = VG.scan_file_blocks({PATH: new})
    assert findings, "precondition: scanner reports the old key line"
    lm = changed_lines_map({PATH: orig}, {PATH: new})
    kept, dropped = filter_findings_to_changed_lines(findings, lm)
    assert kept == [] and len(dropped) == len(findings)


def test_verify_filter_keeps_finding_without_any_path_key():
    kept, dropped = filter_findings_to_changed_lines([{"line": 3}], {"x": {3}})
    assert len(kept) == 1 and dropped == []


# ── 4. key NAME is not a secret VALUE ──────────────────────────────
@pytest.mark.parametrize("line", [
    "const authToken = 'spg_auth_token_storage_key_v1';",
    "static const kAccessToken = 'spg_access_token_storage_key_v1';",
    "final refreshToken = \"app.refresh.token.key\";",
])
def test_storage_key_names_are_downgraded_not_blocked(line):
    f = VG.scan_text(line + "\n", filepath="lib/a.dart")
    assert f, "scanner should still report it (INFO), not hide it"
    assert all(x["severity"] == "INFO" and x.get("downgraded") for x in f)


def test_all_word_storage_key_name_never_blocks():
    # main's own rule (_is_storage_key_name, #503) skips an all-word
    # snake name outright, so there may be no finding at all; what must
    # hold is that nothing blocking is reported for it.
    f = VG.scan_text("const api_key = 'stripe_api_key_pref_name';\n", filepath="lib/a.dart")
    assert all(x["severity"] == "INFO" for x in f)


@pytest.mark.parametrize("line", [
    "const authToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF4sGj';",
    "const accessToken = 'sess-Xk29fLq8Zr1Vb7Tn4Wm0Pq';",
    "const password = 'hunter2hunter2';",
    "const api_key = 'correct-horse-battery-staple';",
    "const secret = 'spg_storage_key_but_with_secret_7f3a9c1e5b2d';",
    "const authToken = 'my_auth_token_AbCdEfGhIjKlMnOpQrStUv';",
    "const accessToken = 'session-k8Zq3Xv9Lm2Pw4';",
])
def test_real_looking_values_still_block(line):
    f = VG.scan_text(line + "\n", filepath="lib/a.dart")
    assert any(x["severity"] in ("CRITICAL", "HIGH") for x in f), f


def test_vendor_shaped_value_never_downgraded_even_with_key_name_shape():
    f = VG.scan_text(f"const tokenKey = '{_fake_vendor_secret()}';\n", filepath="a.dart")
    assert any(x["severity"] == "CRITICAL" for x in f)


def test_snippet_never_contains_full_secret_value():
    f = VG.scan_text(f"const x = '{_fake_vendor_secret()}';\n", filepath="a.dart")
    assert f and all(_fake_vendor_secret() not in x["snippet"] for x in f)


def test_downgraded_first_hit_does_not_hide_a_later_real_secret():
    text = (KEYLINE + "\n"
            "  static const String kAuthToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF';\n")
    f = VG.scan_text(text, filepath="lib/a.dart")
    assert any(x["severity"] == "CRITICAL" and x["line"] == 2 for x in f), f


async def test_lint_gate_uses_base_content_when_the_worker_passes_it(monkeypatch):
    from services import cto_pipeline_steps as steps

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(steps, "_log", _noop)
    legacy = "  static const String kAuthToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF';"
    orig = _big_dart().replace(KEYLINE, legacy)
    new = orig.replace("return 7; }", "return 70; }")
    _, res, err = await steps._run_lint_gate("t1", {PATH: new}, base_blocks={PATH: orig})
    assert err is None and res["blocked"] is False
    _, res2, err2 = await steps._run_lint_gate("t1", {PATH: new})
    assert err2 is not None and res2["blocked"] is True


async def test_hallucination_gate_hands_the_base_to_the_lint_gate_without_worker_changes(monkeypatch):
    from services import cto_pipeline_steps as steps

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(steps, "_log", _noop)
    legacy = "  static const String kAuthToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF';"
    orig = _big_dart().replace(KEYLINE, legacy)
    new = orig.replace("return 7; }", "return 70; }")
    steps._BASE_BY_TASK.clear()
    _, herr = await steps._run_hallucination_gate("t9", {PATH: new}, {PATH: orig}, "tweak method7", "sys")
    assert herr is None
    assert "t9" in steps._BASE_BY_TASK
    _, res, err = await steps._run_lint_gate("t9", {PATH: new})
    assert err is None and res["blocked"] is False
    assert "t9" not in steps._BASE_BY_TASK  # popped, no leak


def test_remembered_bases_are_bounded_and_ignore_junk():
    from services import cto_pipeline_steps as steps

    steps._BASE_BY_TASK.clear()
    for i in range(steps._BASE_BY_TASK_MAX + 20):
        steps._remember_base(f"task{i}", {"a.py": "x = 1\n", "b.py": None})
    assert len(steps._BASE_BY_TASK) == steps._BASE_BY_TASK_MAX
    assert all(set(v) == {"a.py"} for v in steps._BASE_BY_TASK.values())
    steps._remember_base("", {"a.py": "x"})
    steps._remember_base("t", None)
    assert "" not in steps._BASE_BY_TASK and "t" not in steps._BASE_BY_TASK


def test_filter_failure_never_weakens_the_scan(monkeypatch):
    import importlib

    # sys.modules entry, the one design_linter's own import resolves
    vva = importlib.import_module("services.vanguard_verify_agent")

    def boom(*_a, **_k):
        raise RuntimeError("filter broke")

    monkeypatch.setattr(vva, "changed_lines_map", boom)
    legacy = "  static const String kAuthToken = 'Zk3pQ9vLm2XcR7tYb5NwH8dF';"
    orig = _big_dart().replace(KEYLINE, legacy)
    new = orig.replace("return 7; }", "return 70; }")
    assert lint_file_blocks({PATH: new}, base_blocks={PATH: orig})["blocked"] is True
