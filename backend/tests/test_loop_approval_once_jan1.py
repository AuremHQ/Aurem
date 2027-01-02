"""Approve-once: same scope auto, hard gates and expansion ask."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from services.loop_approval_once import decide, make_grant  # noqa: E402

GRANT = make_grant(project_id="p1", files=["a.py", "b.py"],
                   task="fix login")


def test_ship_retry_auto_approved_same_scope():
    d = decide(GRANT, gate="ship", project_id="p1", files=["a.py"])
    assert d["action"] == "auto_approve"


def test_replan_and_plan_retry_auto_approved():
    for gate in ("retry", "replan", "plan_retry", "human_review"):
        d = decide(GRANT, gate=gate, project_id="p1",
                   files=["a.py", "b.py"])
        assert d["action"] == "auto_approve", gate


def test_no_grant_asks_user():
    d = decide(None, gate="ship", project_id="p1", files=["a.py"])
    assert d["action"] == "ask_user"


def test_scope_expansion_asks_user():
    d = decide(GRANT, gate="ship", project_id="p1",
               files=["a.py", "new_file.py"])
    assert d["action"] == "ask_user"
    assert "new_file.py" in d["reason"]


def test_different_project_asks_user():
    d = decide(GRANT, gate="ship", project_id="p2", files=["a.py"])
    assert d["action"] == "ask_user"


def test_hard_gates_always_ask_even_with_grant():
    for gate in ("money", "cost_cap", "delete", "public",
                 "credentials", "auth", "security", "scope_drift"):
        d = decide(GRANT, gate=gate, project_id="p1", files=["a.py"])
        assert d["action"] == "ask_user", gate


def test_unknown_gate_asks_user():
    d = decide(GRANT, gate="something_new", project_id="p1")
    assert d["action"] == "ask_user"


if __name__ == "__main__":
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
    print("ALL PASS")
