"""Type-only cleanup that takes the mypy ratchet from 516 to 469 (2026-12-31).

No behaviour change is intended; these pin what the annotations touch so a
later edit cannot drift it: the tool schema/dispatch pairing in
`services/ora_chat_v2/tools.py` (whose containers were re-typed), and the
ratchet baseline file itself (lowered in the same change, as the ratchet
requires).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from services.ora_chat_v2 import tools

BASELINE = Path(__file__).resolve().parents[2] / ".ci-baselines" / "mypy.txt"


def test_every_dispatched_tool_has_a_schema_and_the_reverse():
    assert set(tools._DISPATCH) == tools._KNOWN_TOOLS
    assert len(tools.TOOL_SCHEMAS) == len(tools._KNOWN_TOOLS)


def test_schemas_are_function_dicts_with_a_parameters_object():
    for s in tools.TOOL_SCHEMAS:
        assert s["type"] == "function"
        assert s["function"]["parameters"]["type"] == "object"
        assert tools._SCHEMA_BY_NAME[s["function"]["name"]] is s["function"]["parameters"]


@pytest.mark.parametrize("bad", ["", "nope", "GET_ALERTS", None])
async def test_unknown_tool_is_still_rejected_not_dispatched(bad):
    out = await tools.execute_tool(None, bad, {}, user_id="u1")
    assert isinstance(out, dict) and out.get("error")


def test_mypy_baseline_is_lowered_and_well_formed():
    raw = BASELINE.read_text()
    m = re.search(r"^count:\s*(\d+)\s*$", raw, re.MULTILINE)
    assert m, raw
    assert int(m.group(1)) <= 469
    assert "owner:" in raw and "burn_down_by:" in raw
