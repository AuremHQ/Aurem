"""A6 — out-of-scope step: STOP + card (2026-12-31).

#507 built the scope record (`build_scope`) and `is_out_of_scope`, but
nothing in the run used them: a task whose edits strayed outside the
files the user named (or into a protected path) still shipped. Now the
worker asks `scope_stop_card` right before committing, and on a hit it
stops with status `blocked` and a plain card.

Real `build_scope` output is used as the scope record (no hand-made
fake), so the chain "user asks -> scope record -> step checked" is the
real one. The worker call site itself runs in CI only (router import
needs reportlab, absent here).
"""
from __future__ import annotations

import pytest

from services import task_brief as tb


def _doc(task="fix the form in Signup.jsx", files=("frontend/src/Signup.jsx",),
         **extra):
    scope = tb.build_scope(task, list(files))
    return {"brief": {"scope": scope, "estimate": {}}, **extra}


class TestScopeStop:
    def test_in_scope_edit_goes(self):
        assert tb.scope_stop_card(_doc(), ["frontend/src/Signup.jsx"]) is None

    def test_out_of_scope_edit_stops_with_card(self):
        out = tb.scope_stop_card(_doc(), ["frontend/src/Signup.jsx",
                                          "frontend/src/Other.jsx"])
        assert out["reason"] == "scope_stop"
        assert out["paths"] == ["frontend/src/Other.jsx"]
        assert "Other.jsx" in out["card"]
        assert out["count"] == 1

    def test_protected_path_stops_even_when_no_files_were_named(self):
        doc = _doc(task="fix the login bug", files=())
        out = tb.scope_stop_card(doc, ["backend/routers/payments.py"])
        assert out["paths"] == ["backend/routers/payments.py"]

    def test_no_files_named_and_nothing_protected_goes(self):
        doc = _doc(task="fix the login bug", files=())
        assert tb.scope_stop_card(doc, ["frontend/src/Anything.jsx"]) is None

    def test_user_yes_lifts_the_stop(self):
        doc = _doc(scope_ack=True)
        assert tb.scope_stop_card(doc, ["frontend/src/Other.jsx"]) is None

    @pytest.mark.parametrize("doc", [None, {}, {"brief": None},
                                     {"brief": {}}, {"brief": {"scope": None}},
                                     {"brief": {"scope": "x"}}, "x", 5, []])
    def test_no_scope_record_means_not_enforced(self, doc):
        assert tb.scope_stop_card(doc, ["backend/routers/payments.py"]) is None

    @pytest.mark.parametrize("paths", [None, [], (), set(), "a.py", 5, {}])
    def test_no_usable_paths_goes(self, paths):
        assert tb.scope_stop_card(_doc(), paths) is None

    def test_bad_path_entries_fail_closed(self):
        out = tb.scope_stop_card(_doc(), [None, "", 5, {"$ne": 1}])
        assert out is not None and out["count"] == 4

    def test_leading_dot_slash_is_normalised(self):
        assert tb.scope_stop_card(_doc(), ["./frontend/src/Signup.jsx"]) is None

    def test_dotenv_is_not_eaten_by_normalisation(self):
        out = tb.scope_stop_card(_doc(), ["./.env"])
        assert out is not None

    def test_paths_are_deduplicated_sorted_and_capped(self):
        many = [f"frontend/src/X{i:02d}.jsx" for i in range(30)] * 2
        out = tb.scope_stop_card(_doc(), many)
        assert out["count"] == 30
        assert out["paths"] == sorted(out["paths"])
        assert len(out["paths"]) == 8

    def test_card_is_plain_text_no_internals(self):
        out = tb.scope_stop_card(_doc(), ["frontend/src/Other.jsx"])
        for leak in ("scope_stop", "scope_ack", "Traceback", "{", "brief"):
            assert leak not in out["card"]
        assert "commit" in out["card"].lower()

    def test_unicode_path(self):
        out = tb.scope_stop_card(_doc(), ["frontend/src/ਸਾਈਨਅਪ.jsx"])
        assert out["paths"] == ["frontend/src/ਸਾਈਨਅਪ.jsx"]

    def test_does_not_mutate_inputs(self):
        doc = _doc()
        paths = ["frontend/src/Other.jsx"]
        snap = (repr(doc), list(paths))
        tb.scope_stop_card(doc, paths)
        assert (repr(doc), paths) == snap

    def test_client_cannot_widen_scope_by_sending_brief(self):
        # scope comes from the stored task row, and a "scope_ack" value
        # must be a real True, not a truthy string from a client body.
        doc = _doc(scope_ack="false")
        assert tb.scope_stop_card(doc, ["frontend/src/Other.jsx"]) is not None
