"""Regression: Ora truncates file generation on existing medium files
(SPG live 2026-12-31: session_refresh.dart / sign_in_screen.dart
'no usable content after 2 attempts', verifier rejected corrupted diff).

Capability required: a truncated hunk reply must retry with a SMALLER
slice and a single-smallest-hunk ask (not a wider slice, which makes
truncation worse), truncated/unbalanced results must never be accepted,
and a whole-file rewrite that ends mid-structure must route to patch
fallback instead of passing EXECUTE.
"""
from __future__ import annotations

import asyncio

from services import loop_hunks as h

DART = """class ApiService {
  Future<void> refresh() async {
    final token = await storage.read();
    if (token == null) return;
    await client.post('/auth/refresh');
  }
  void signOut() {
    storage.clear();
  }
}
"""


def run(c):
    return asyncio.run(c)


def block(old, new):
    return f"<<<<<<< SEARCH\n{old}\n=======\n{new}\n>>>>>>> REPLACE"


def test_truncated_reply_is_detected():
    assert h.reply_truncated("<<<<<<< SEARCH\nvoid signOut() {\n=======\nvoid signOut() {\n  storage.cle")
    assert h.reply_truncated(block("a", "b") + "\n<<<<<<< SEARCH\npartial")
    assert not h.reply_truncated(block("a", "b"))
    assert not h.reply_truncated("plain text, no markers")
    assert not h.reply_truncated("")
    assert not h.reply_truncated(None)


def test_patch_retries_smaller_after_truncation_then_succeeds():
    prompts = []

    async def llm(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            # model truncates mid-REPLACE (SPG live failure shape)
            return ("<<<<<<< SEARCH\n  void signOut() {\n=======\n"
                    "  void signOut() {\n    storage.clear();\n    sess")
        return block("    storage.clear();",
                     "    storage.clear();\n    session.reset();")

    big = DART + "".join(
        f"// filler line {i} padding the existing file\n" for i in range(200))
    out = run(h.patch_large_file(big, "signOut session reset",
                                 "mobile/lib/services/api_service.dart", llm))
    assert out is not None and "session.reset();" in out
    assert len(prompts) == 2
    # retry slice must be SMALLER than first, and ask for one small hunk
    assert len(prompts[1]) < len(prompts[0])
    assert "single smallest" in prompts[1].lower()


def test_patch_gives_up_after_bounded_smaller_retries():
    calls = 0

    async def llm(prompt):
        nonlocal calls
        calls += 1
        return "<<<<<<< SEARCH\nx\n=======\ny"  # always truncated

    out = run(h.patch_large_file(DART, "signOut", "a.dart", llm))
    assert out is None
    assert calls == 3  # bounded: normal, smaller, smallest


def test_unbalanced_result_is_rejected_for_dart():
    async def llm(prompt):
        return block("  void signOut() {\n    storage.clear();\n  }",
                     "  void signOut() {\n    storage.clear();")

    out = run(h.patch_large_file(DART, "signOut", "a.dart", llm))
    assert out is None


def test_rewrite_ending_mid_structure_needs_patch_fallback():
    truncated = DART[: len(DART) // 2]  # ends inside the class
    assert h.needs_patch_fallback(DART, truncated) is True
    # a complete, balanced rewrite of similar size does not
    assert h.needs_patch_fallback(DART, DART.replace("clear", "wipe")) is False
