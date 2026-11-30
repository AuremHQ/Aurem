"""Iter 416 — Fix 1: list_repo_files results must be inlined in the
max-iters fallback summary.

Retest 2026-11-29 (TJSNDHU/Aurem): "List all the files in this repo
and show the count" failed with the generic Case-3 text ("I started
digging into this but couldn't produce a concrete answer in one turn")
even though the turn had already run list_repo_files successfully —
`_synthesise_max_iters_summary` inlines read_repo_file / web_search /
fetch_url results but has NO branch for list_repo_files, so results
already in hand were hidden behind the turn limit.

These tests exercise the synthesiser directly with realistic
list_repo_files invocation transcripts.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _inv(tree, total, truncated=False, note=""):
    return [{
        "tool": "list_repo_files",
        "args": {"path": ""},
        "result": {
            "ok": True,
            "tree": tree,
            "total": total,
            "truncated": truncated,
            "source": "trees_recursive",
            "note": note or f"Showing {min(len(tree), total)} of {total} files",
        },
    }]


def test_synth_inlines_list_repo_files_tree_and_count():
    from services.orchestrator import _synthesise_max_iters_summary
    tree = ["README.md", "backend/main.py", "backend/services/orchestrator.py",
            "frontend/src/App.tsx"]
    msg = _synthesise_max_iters_summary(
        "List all the files in this repo and show the count",
        _inv(tree, 4),
    )
    # The count must be visible, not hidden behind the turn limit.
    assert "4" in msg
    # Real paths must be inlined.
    assert "README.md" in msg
    assert "backend/services/orchestrator.py" in msg
    # Never the generic "couldn't produce a concrete answer" fallback
    # when we have the actual list in hand.
    assert "couldn't produce a concrete answer" not in msg
    assert "Rephrase with the exact file path" not in msg
    assert "send the same prompt again" not in msg.lower()


def test_synth_inlines_truncated_list_with_total_and_hint():
    from services.orchestrator import _synthesise_max_iters_summary
    tree = [f"backend/services/module_{i:03d}.py" for i in range(150)]
    msg = _synthesise_max_iters_summary(
        "List all the files in this repo and show the count",
        _inv(tree, 1292, truncated=True),
    )
    # The TRUE total (1292) must be shown, not just the capped page.
    assert "1292" in msg
    assert "backend/services/module_000.py" in msg
    # The truncation must be surfaced so the user knows the list is partial.
    assert "truncat" in msg.lower()
    assert "couldn't produce a concrete answer" not in msg


def test_synth_still_falls_back_when_list_repo_files_failed():
    from services.orchestrator import _synthesise_max_iters_summary
    msg = _synthesise_max_iters_summary(
        "List all the files in this repo and show the count",
        [{
            "tool": "list_repo_files",
            "args": {"path": ""},
            "result": {"ok": False, "error": "GitHub tree fetch failed: 404"},
        }],
    )
    # No usable result -> the honest fallback (not a fabricated list).
    assert "couldn't produce a concrete answer" in msg
    assert "list_repo_files" in msg  # Context line still names the tool.


def test_run_one_trimmed_result_carries_tree_fields():
    """The `_run_one` trimmed result copy is the gate: if it drops
    `tree`/`total`, the synthesiser can never inline them (same shape
    contract as the Iter 388s test for file bodies)."""
    src = Path("/app/backend/services/orchestrator.py").read_text()
    assert 'entry["result"] = {' in src
    for k in ("tree", "total", "truncated"):
        assert f'"{k}"' in src, f"trimmed result copy must carry {k!r}"
