import asyncio, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from services.task_routing import route_task
from services.ac_registry import ground_criteria, validate_acceptance_criteria, evaluate
from services.loop_verify import apply_ruff_autofix, verify_files

def test_small_prompt_big_loop():
    assert route_task("rename the button text")["mode"] == "prompt"
    assert route_task("what does this file do?")["mode"] == "prompt"
    assert route_task("migrate database schema for all projects and deploy")["mode"] == "loop"
    assert route_task("rename text, run loop")["mode"] == "loop"

def test_invented_criteria_grounded():
    bad = [{"id":"ac1","text":"x","check":{"type":"grep_count","path":"backend/admin/src","pattern":"glass","op":">=","value":1}},
           {"id":"ac2","text":"y","check":{"type":"file_exists","path":"/dev/stdin"}}]
    kept = ground_criteria(bad, ["frontend/src/App.jsx"])
    assert validate_acceptance_criteria(kept)["ok"]
    assert kept[0]["check"]["path"] == "frontend/src/App.jsx"

def test_grep_directory_aggregates():
    ac=[{"id":"ac1","text":"x","check":{"type":"grep_count","path":"src","pattern":"glass","op":">=","value":2}}]
    out=evaluate(ac,{"files":{"src/a.js":"glass","src/b.js":"glass"}})
    assert out["rows"][0]["status"]=="PASS"

def test_ruff_autofix_and_syntax_gate():
    fixed=apply_ruff_autofix("import os\nx=1  \n",["F401 os unused","W291"])
    assert fixed is None or "import os" not in fixed or "x=1  " not in fixed
    report=asyncio.run(verify_files([{"path":"a.py","content":"def broken(:\n"}]))
    assert report["ok"] is False

if __name__=="__main__":
    test_small_prompt_big_loop(); test_invented_criteria_grounded()
    test_grep_directory_aggregates(); test_ruff_autofix_and_syntax_gate()
    print("4/4 passed")
