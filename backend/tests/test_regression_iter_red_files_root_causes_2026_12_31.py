"""Root-cause regressions for tests that went red once #485 removed the
`services` module pollution (they had been masked/never run before).

1. `chat_with_tools(` also appears in a *comment* in routers/chat/stream_state.py.
   The source-scanning tests (m169 test_12 / m170 test_13) treat every
   `chat_with_tools(` token as a call site, saw the comment as "call #1" and
   failed with "must forward bin_ctx". There are exactly two real call sites
   (turn.py, worker.py) and both forward bin_ctx.
2. Phase 0's `GET /api/aurem-dev/admin/blocker-report` was missing from the
   admin access registry (the fitness test lists every unregistered admin
   route; an unregistered route is owner-only by D9/D19).
"""
from tests._chat_pkg_src import chat_package_source


def _call_blocks(text: str) -> list[str]:
    out: list[str] = []
    for i in range(len(text)):
        if not text.startswith("chat_with_tools(", i):
            continue
        head = text.rfind("\n", 0, i)
        if "import" in text[head + 1: i]:
            continue
        depth, j = 0, i + len("chat_with_tools")
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        out.append(text[i: j + 1])
    return out


def test_regression_iter_chat_pkg_has_exactly_two_real_chat_with_tools_calls():
    blocks = _call_blocks(chat_package_source())
    assert len(blocks) == 2, [b[:40] for b in blocks]
    assert all("bin_ctx=" in b for b in blocks)


def test_regression_iter_chat_pkg_comments_never_look_like_call_sites():
    src = chat_package_source()
    for n, line in enumerate(src.splitlines(), 1):
        if line.lstrip().startswith("#"):
            assert "chat_with_tools(" not in line, f"comment line {n}: {line.strip()}"


def test_regression_iter_blocker_report_is_registered_like_speed_diagnostic():
    from services.admin_access_registry import VIEW, lookup_route

    got = lookup_route("GET", "/api/aurem-dev/admin/blocker-report")
    assert got == ("work.slow", VIEW)
    assert got == lookup_route("GET", "/api/aurem-dev/admin/speed-diagnostic")


def test_regression_iter_blocker_report_write_methods_stay_unregistered():
    from services.admin_access_registry import lookup_route

    for m in ("POST", "PUT", "DELETE", "PATCH"):
        assert lookup_route(m, "/api/aurem-dev/admin/blocker-report") is None
