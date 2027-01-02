"""A failed fixed-findings read must not masquerade as an empty ledger."""

import pytest

from services.fixed_findings import get_fixed_map


class _BrokenCursor:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise RuntimeError("temporary database outage")


class _FixedFindingsCollection:
    def find(self, *_args, **_kwargs):
        return _BrokenCursor()


class _DB:
    fixed_findings = _FixedFindingsCollection()


@pytest.mark.asyncio
async def test_fixed_findings_read_failure_is_not_returned_as_empty_map():
    with pytest.raises(RuntimeError, match="fixed findings ledger unavailable"):
        await get_fixed_map(_DB(), user_id="u1", project_id="p1")
