"""Iter 2026-21d — behaviour locks for the qa_matrix readers that the
Auto-QA report depends on: backend/frontend coverage summaries (never
fake numbers) and the replay-buffer stall detector.

Born from PR #491: qa_matrix.py is a touched file, and the CI touched-file
floor (60%) needs these paths exercised by real calls, not text greps.
"""
import json

from services import qa_matrix


def _write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


# ── backend coverage_summary ────────────────────────────────────────
def test_backend_summary_reports_no_run_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(qa_matrix, "_COVERAGE_JSON", str(tmp_path / "nope.json"))
    out = qa_matrix.coverage_summary()
    assert out["ok"] is False and out["reason"] == "no_run"
    assert "percent" not in out  # never a fabricated number


def test_backend_summary_reports_parse_error_for_corrupt_file(tmp_path, monkeypatch):
    bad = tmp_path / "cov.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(qa_matrix, "_COVERAGE_JSON", str(bad))
    out = qa_matrix.coverage_summary()
    assert out["ok"] is False and out["reason"] == "parse_error"


def test_backend_summary_sorts_worst_files_first_and_skips_non_numeric(tmp_path, monkeypatch):
    data = {
        "totals": {"percent_covered": 71.5, "num_statements": 300, "missing_lines": 85},
        "meta": {"timestamp": "2026-12-31T00:00:00"},
        "files": {
            "a.py": {"summary": {"percent_covered": 90.0, "missing_lines": 1, "num_statements": 10}},
            "b.py": {"summary": {"percent_covered": 10.0, "missing_lines": 9, "num_statements": 10}},
            "c.py": {"summary": {"percent_covered": None, "missing_lines": 0, "num_statements": 0}},
            "d.py": {},
        },
    }
    monkeypatch.setattr(qa_matrix, "_COVERAGE_JSON", _write(tmp_path / "cov.json", data))
    out = qa_matrix.coverage_summary()
    assert out["ok"] is True
    assert out["percent"] == 71.5
    assert out["files_scanned"] == 4
    assert [w["file"] for w in out["worst_10"]] == ["b.py", "a.py"]
    assert out["generated_at"] == "2026-12-31T00:00:00"


def test_backend_summary_caps_worst_list_at_ten(tmp_path, monkeypatch):
    files = {f"f{i}.py": {"summary": {"percent_covered": float(i), "num_statements": 5, "missing_lines": 1}}
             for i in range(15)}
    monkeypatch.setattr(qa_matrix, "_COVERAGE_JSON",
                        _write(tmp_path / "cov.json", {"totals": {}, "files": files}))
    out = qa_matrix.coverage_summary()
    assert len(out["worst_10"]) == 10
    assert out["worst_10"][0]["file"] == "f0.py"


# ── frontend coverage summary ───────────────────────────────────────
def test_frontend_summary_reports_no_run_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(qa_matrix, "_FRONTEND_COV_JSON", str(tmp_path / "nope.json"))
    out = qa_matrix._frontend_coverage_summary()
    assert out["ok"] is False and out["reason"] == "no_run"


def test_frontend_summary_reports_parse_error_for_corrupt_file(tmp_path, monkeypatch):
    bad = tmp_path / "fe.json"
    bad.write_text("[[", encoding="utf-8")
    monkeypatch.setattr(qa_matrix, "_FRONTEND_COV_JSON", str(bad))
    assert qa_matrix._frontend_coverage_summary()["reason"] == "parse_error"


def test_frontend_summary_excludes_total_row_and_orders_worst_first(tmp_path, monkeypatch):
    data = {
        "total": {"statements": {"pct": 55.0, "total": 100, "covered": 55}},
        "src/a.jsx": {"statements": {"pct": 80.0, "total": 10, "covered": 8}},
        "src/b.jsx": {"statements": {"pct": 20.0, "total": 50, "covered": 10}},
        "src/c.jsx": {"statements": {"pct": None, "total": 5, "covered": 0}},
    }
    monkeypatch.setattr(qa_matrix, "_FRONTEND_COV_JSON", _write(tmp_path / "fe.json", data))
    out = qa_matrix._frontend_coverage_summary()
    assert out["ok"] is True and out["percent"] == 55.0
    assert out["files_scanned"] == 3
    assert out["worst_5"][0]["file"] == "src/b.jsx"
    assert "total" not in [w["file"] for w in out["worst_5"]]


# ── stall detector ──────────────────────────────────────────────────
def _fake_buffer(narrations):
    """buffer_events returns newest-first rows of {"event": {...}}."""
    rows = [{"event": {"data": {"type": "narration", "narration_text": t}}} for t in narrations]
    return lambda loop_id, max_events=500: list(reversed(rows))


def test_stall_detected_when_same_window_repeats(monkeypatch):
    monkeypatch.setattr("services.sse_replay_buffer.buffer_events",
                        _fake_buffer(["a", "b", "c", "a", "b", "c"]))
    assert qa_matrix.detect_stall_from_replay_buffer("loop-1") is True


def test_no_stall_when_sequence_progresses(monkeypatch):
    monkeypatch.setattr("services.sse_replay_buffer.buffer_events",
                        _fake_buffer(["a", "b", "c", "d", "e", "f"]))
    assert qa_matrix.detect_stall_from_replay_buffer("loop-1") is False


def test_no_stall_when_too_few_narrations(monkeypatch):
    monkeypatch.setattr("services.sse_replay_buffer.buffer_events", _fake_buffer(["a", "b", "a"]))
    assert qa_matrix.detect_stall_from_replay_buffer("loop-1") is False


def test_stall_ignores_non_narration_events_and_empty_text(monkeypatch):
    rows = [
        {"event": {"data": {"type": "tool", "narration_text": "x"}}},
        {"event": {"data": {"type": "narration", "narration_text": ""}}},
        {"event": {"data": {"type": "narration", "narration_text": "a"}}},
        {"event": {}},
    ]
    monkeypatch.setattr("services.sse_replay_buffer.buffer_events",
                        lambda loop_id, max_events=500: rows)
    assert qa_matrix.detect_stall_from_replay_buffer("loop-1", window=1, repeats_before_flag=2) is False


def test_stall_window_and_repeat_parameters_are_honoured(monkeypatch):
    monkeypatch.setattr("services.sse_replay_buffer.buffer_events",
                        _fake_buffer(["x", "y", "y", "y"]))
    assert qa_matrix.detect_stall_from_replay_buffer("l", window=1, repeats_before_flag=3) is True


# ── matrix path normaliser (keys must match coverage.json) ──────────
def test_norm_path_strips_backend_prefixes_and_function_suffix():
    assert qa_matrix._norm_path("backend/routers/mcp.py") == "routers/mcp.py"
    assert qa_matrix._norm_path("/app/backend/services/x.py") == "services/x.py"
    assert qa_matrix._norm_path("backend/services/x.py::do_it") == "services/x.py"


def test_norm_path_keeps_unprefixed_and_handles_empty_input():
    assert qa_matrix._norm_path("  services/x.py ") == "services/x.py"
    assert qa_matrix._norm_path("") == ""
    assert qa_matrix._norm_path(None) == ""
