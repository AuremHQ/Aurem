import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from backend.services.large_file_patch import apply_search_replace


def make_large_text():
    prefix = "line %d\n" * 1000
    suffix = "trailing %d\n" * 500
    return "".join(prefix % i for i in range(1000)) + "ANCHOR_UNIQUE_TOKEN\n" + "".join(suffix % i for i in range(500))


def test_small_patch_preserves_rest():
    original = make_large_text()
    before_anchor = original[:original.index("ANCHOR_UNIQUE_TOKEN")]
    after_anchor = original[original.index("ANCHOR_UNIQUE_TOKEN") + len("ANCHOR_UNIQUE_TOKEN\n"):]

    patched = apply_search_replace(original, "ANCHOR_UNIQUE_TOKEN\n", "REPLACED_TOKEN\n")

    assert patched.startswith(before_anchor)
    assert patched.endswith(after_anchor)
    assert "REPLACED_TOKEN" in patched
    assert "ANCHOR_UNIQUE_TOKEN" not in patched
    # byte count should only differ by replacement delta, proving no truncation/rewrite beyond patch
    expected_len = len(original) - len("ANCHOR_UNIQUE_TOKEN\n") + len("REPLACED_TOKEN\n")
    assert len(patched) == expected_len


def test_missing_anchor_raises_value_error():
    try:
        apply_search_replace("hello world", "nonexistent snippet here", "bye")
        raise AssertionError("expected ValueError for missing anchor")
    except ValueError as exc:
        assert "not found" in str(exc).lower()


def test_duplicate_anchor_raises_value_error():
    original = "abc DEF ghi DEF jkl"
    try:
        apply_search_replace(original, "DEF", "XYZ")
        raise AssertionError("expected ValueError for duplicate anchor")
    except ValueError as exc:
        msg = str(exc).lower()
        assert ("duplicate" in msg) or ("count" in msg)


if __name__ == "__main__":
    test_small_patch_preserves_rest()
    test_missing_anchor_raises_value_error()
    test_duplicate_anchor_raises_value_error()
    print("ok")