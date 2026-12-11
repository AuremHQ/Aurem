"""
test_regression_iter422_tool_router_phantom_vercel_tools.py

The deploy group in core.tool_router.TOOL_GROUPS listed five Vercel
tool names that never existed in the real catalog:

    vercel_get_project, vercel_get_deployment,
    vercel_get_deployment_build_logs, vercel_get_runtime_errors,
    vercel_get_runtime_logs

The real names are vercel_get_project_details and
vercel_get_deployment_logs (services/vercel_skills.py). The
orchestrator's intersection step silently drops unknown names, so a
deploy task was offered a smaller catalog than the router believed —
and any future real tool added under a mistyped name would silently
vanish the same way.

The authoritative catalog is services.local_tools.TOOL_SPECS (Fix #19
single source of truth: a tool is advertised if and only if it has an
implementation in LOCAL_TOOLS; drift fails loudly at import).

These tests are behavioural, not a static grep: they import the real
router groups and the real catalog, and they drive
get_tools_for_task() with deploy-flavoured prompts to prove the
router's actual output contains only callable tools.
"""
from __future__ import annotations

import pytest

from core.tool_router import TOOL_GROUPS, get_tools_for_task
from services.local_tools import TOOL_SPECS


def _real_catalog() -> set[str]:
    return {spec["name"] for spec in TOOL_SPECS}


def test_tool_router_groups_reference_only_real_tools():
    """Every name in every TOOL_GROUPS entry must exist in TOOL_SPECS."""
    catalog = _real_catalog()
    assert catalog, "TOOL_SPECS is empty — catalog import is broken, not the router"
    phantom = {
        group: sorted(set(names) - catalog)
        for group, names in TOOL_GROUPS.items()
    }
    phantom = {group: names for group, names in phantom.items() if names}
    assert not phantom, (
        "tool_router lists phantom tools not in the real catalog: "
        f"{phantom}"
    )


@pytest.mark.parametrize(
    "prompt,tier",
    [
        ("deploy to production", "agentic"),
        ("check the vercel deployment logs", "agentic"),
        ("vercel build the staging preview", "agentic"),
        ("fix the bug in auth.py then deploy", "agentic"),
        ("deploy to production", "query"),
    ],
)
def test_get_tools_for_task_never_returns_phantom_tools(prompt, tier):
    """The router's actual output for deploy tasks must be callable tools."""
    catalog = _real_catalog()
    tools = get_tools_for_task(prompt, tier)
    assert tools, f"expected deploy tools for {prompt!r}, got none"
    phantom = sorted(set(tools) - catalog)
    assert not phantom, (
        f"get_tools_for_task({prompt!r}, {tier!r}) returned phantom "
        f"tools not in the real catalog: {phantom}"
    )
