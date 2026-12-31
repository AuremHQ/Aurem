import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from services.large_file_patch import apply_patch_blocks, build_patch_task, normalize_plan_files

def test_patch_applies_to_huge_file():
    cur = "a\n" * 60000 + "oldCall();\n" + "b\n" * 60000
    out = apply_patch_blocks(cur, "<<<SEARCH>>>\noldCall();\n<<<REPLACE>>>\nnewCall();\n<<<END>>>")
    assert "newCall();" in out and "oldCall" not in out and len(out) > 200000

def test_patch_rejects_ambiguous():
    try:
        apply_patch_blocks("x\nx\n", "<<<SEARCH>>>\nx\n<<<REPLACE>>>\ny\n<<<END>>>")
        assert False
    except ValueError as e:
        assert "exactly once" in str(e)

def test_patch_task_is_small_output():
    t = build_patch_task(path="app/lib/services/api_service.dart", current="z"*200000, user_message="wire refreshSessionOnce", plan_title="SPG", plan_bullets="- wire")
    assert "SEARCH" in t and "complete new content" not in t.lower()

def test_normalize_plan_files_objects():
    plan = {"files": [{"path": "a.dart"}, {"filepath": "b.dart"}], "files_to_change": [{"file": "c.dart"}, "a.dart"]}
    assert normalize_plan_files(plan) == ["c.dart", "a.dart", "b.dart"]
