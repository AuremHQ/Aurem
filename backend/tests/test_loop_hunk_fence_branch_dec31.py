"""2026-12-31 SPG live, three Ora roots:

1. 58.6KB api_service.dart: +2-line import hunk failed. The hunk window
   was a 41-line slice around one scored line; the import anchor at the
   top of the file was never shown to the model.
2. AdminManage.tsx shipped wrapped in a markdown fence with a fake
   "Commit SHA:" trailer; checks said passed.
3. Cleanup loop read main, not the open ship PR branch, so it could
   not see its own shipped state.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import loop_hunks, loop_integrity_guard, loop_safety  # noqa: E402


def _dart_file() -> str:
    """Real shape: imports at top, _errorMessage deep, ~59KB / 1790 lines."""
    lines = ["import 'dart:async';", "import 'dart:convert';", ""]
    lines += [f"import '../models/model_{i}.dart';" for i in range(30)]
    lines += ["", "class ApiService {"]
    for i in range(1700):
        lines.append(
            f"  // session refresh pin error handling filler line {i}")
    lines += [
        "  String _errorMessage(String body, String fallback) {",
        "    return fallback;",
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def test_import_hunk_on_large_dart_file_sees_head_anchor():
    current = _dart_file()
    assert len(current) > 50_000

    async def llm(prompt: str) -> str:
        # A real model can only anchor on what it was shown.
        if "import 'dart:async';" not in prompt:
            return "I cannot see the imports."
        return (
            "<<<<<<< SEARCH\nimport 'dart:async';\n=======\n"
            "import 'dart:async';\nimport 'api_error_message.dart';\n"
            "import 'session_refresh.dart';\n>>>>>>> REPLACE"
        )

    out = asyncio.run(loop_hunks.patch_large_file(
        current,
        "Wire session refresh and clean PIN error into api_service.dart",
        "app/lib/services/api_service.dart", llm))
    assert out is not None
    assert "import 'api_error_message.dart';" in out
    assert abs(len(out.splitlines()) - len(current.splitlines())) == 2


def test_window_fills_budget_not_41_lines():
    current = _dart_file()
    s, e, text = loop_hunks.select_window(
        current, "session refresh PIN error _errorMessage", 20, 24_000)
    assert len(text) > 10_000, (s, e, len(text))


def test_fence_and_fake_trailer_stripped():
    raw = "```tsx\nexport const A = 1;\n```\nCommit SHA: a1c4f7e2b9d3\n"
    cleaned = loop_integrity_guard.strip_model_wrapping(raw)
    assert cleaned.strip() == "export const A = 1;"


def test_guard_rejects_fence_wrapped_file():
    raw = "```tsx\nexport const A = 1;\n```\nCommit SHA: a1c4f7e2b9d3\n"
    v = loop_integrity_guard.check_file_integrity(
        path="backend/admin/src/components/AdminManage.tsx",
        submitted_content=raw, repo_bytes=5_000,
        original_request="add reset pin", action="edit")
    assert v is not None
    assert v["rule_fired"] in ("model_wrapping", "fence_trailer")


def test_syntax_gate_rejects_broken_tsx_accepts_good():
    assert not loop_hunks.file_syntax_ok(
        "AdminManage.tsx", "```tsx\nexport const A = () => { return <div/>; }",
        "export const A = () => { return <div/>; }")
    assert loop_hunks.file_syntax_ok(
        "AdminManage.tsx", "export const A = () => { return <div/>; }",
        "export const A = () => { return <div/>; }")


def test_read_branch_is_open_ship_pr_branch(monkeypatch):
    async def fake_find(**kw):
        return {"number": 16} if kw["head_branch"].startswith("auremcto/ship-") else None
    monkeypatch.setattr(loop_safety, "find_open_pr_for_branch", fake_find)
    branch = asyncio.run(loop_safety.resolve_ship_read_branch(
        owner="AuremHQ", repo="spg-hospitality", base_branch="main",
        project_id="p_119c18d923", token="t", ship_via_pr=True))
    assert branch == loop_safety.ship_branch_name("p_119c18d923")


def test_read_branch_falls_back_to_base_without_open_pr(monkeypatch):
    async def fake_find(**kw):
        return None
    monkeypatch.setattr(loop_safety, "find_open_pr_for_branch", fake_find)
    branch = asyncio.run(loop_safety.resolve_ship_read_branch(
        owner="AuremHQ", repo="spg-hospitality", base_branch="main",
        project_id="p_119c18d923", token="t", ship_via_pr=True))
    assert branch == "main"
    branch = asyncio.run(loop_safety.resolve_ship_read_branch(
        owner="AuremHQ", repo="spg-hospitality", base_branch="main",
        project_id="p_119c18d923", token="t", ship_via_pr=False))
    assert branch == "main"
