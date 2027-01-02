"""Mongo compound index key order is part of the index contract."""

from services.db_indexes import _index_keys_match


def test_index_key_order_must_match_exactly():
    expected = [("user_id", 1), ("project_id", 1)]
    assert _index_keys_match(
        {"user_id": 1, "project_id": 1}, expected,
    )
    assert not _index_keys_match(
        {"project_id": 1, "user_id": 1}, expected,
    )


def test_index_key_comparison_fails_closed_on_malformed_specs():
    assert not _index_keys_match(None, [("user_id", 1)])
    assert not _index_keys_match({}, [("user_id", 1)])
