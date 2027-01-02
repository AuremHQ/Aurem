"""
Iter 212m-158 — Backend require_admin decorator + /tools preview page.

Two-part landing:

PART 1 — Backend admin gate
  • New shared helper `cto_services.auth.require_admin(authorization)`
    that is the single source of truth for admin-only routes.
  • Applied to /security-scan/run, /security-scan/fix, and all four
    /codebase-health/* endpoints (cache-stats, scan, last, fix).
  • Returns HTTP 403 "Admin access required" for non-admins.
  • CI-side endpoints (/vanguard/ci-findings etc.) still use the
    shared-token auth — they are NOT user-auth gated, so we leave
    them alone.

PART 2 — /tools preview page
  • New ToolsPage.jsx with the four Coming-Soon cards (Bug Hunt,
    Vanguard, Security Scan, Health Scan).
  • /tools route registered (visible to ALL users — no admin gate).
  • Sidebar TOOLS array has a new "Developer tools" entry without
    `adminOnly`.
  • Notify-me form POSTs to /notify-interest which persists into
    the `tool_notify_interest` Mongo collection (anon-friendly,
    rate-limited 20/min per IP).
  • Page does NOT link to the real /codebase-health, /admin/vanguard,
    /bug-hunt routes — the cards are display-only previews.
"""
from pathlib import Path

import pytest

_BACKEND  = Path(__file__).resolve().parent.parent
_FRONTEND = Path(__file__).resolve().parent.parent.parent / "frontend" / "src"


# ─── Part 1 — backend require_admin ─────────────────────────────────

def test_require_admin_is_exposed_from_auth_module():
    src = (_BACKEND / "cto_services" / "auth.py").read_text()
    assert "async def require_admin" in src
    # Falls through to 403 when neither the JWT claim nor the live
    # DB row mark the user as admin/founder.
    assert 'HTTPException(403, "Admin access required")' in src


def test_security_scan_run_uses_require_admin():
    text = (_BACKEND / "routers" / "security_scan.py").read_text()
    assert "from cto_services.auth import current_dev, require_admin" in text
    # The two routes both gate through require_admin now.
    run_idx = text.index("async def run_security_scan")
    run_body = text[run_idx: run_idx + 1500]
    assert "await require_admin(authorization)" in run_body
    fix_idx = text.index("async def apply_security_fix")
    fix_body = text[fix_idx: fix_idx + 1500]
    assert "await require_admin(authorization)" in fix_body


def test_codebase_health_scan_and_last_use_current_dev_not_admin():
    """2026-08-22 fix — `/scan` and `/last` were regressed to
    require_admin in Iter 212m-158, but the frontend route guard was
    already relaxed to <PrivateRoute> (any logged-in user) in a later
    iteration, and `/fix` (Iter 212m-190) already uses current_dev
    with its own Pro+ tier gate — the admin-only gate on `/scan`/
    `/last` silently 403'd every real paying customer clicking
    "Review findings →" from the chat reminder banner. Both are now
    current_dev, already scoped to (project_id, user_id) internally,
    matching `/fix`'s pattern. `/cache-stats` (ops-only) and
    `/scanner-feedback` stay admin-gated — those are NOT in the
    regular-user findings-review flow."""
    text = (_BACKEND / "routers" / "codebase_health.py").read_text()
    assert "from cto_services.auth import current_dev, require_admin" in text

    scan_idx = text.index("async def scan(")
    scan_body = text[scan_idx: scan_idx + 1200]
    assert "await current_dev(authorization)" in scan_body
    assert "await require_admin(authorization)" not in scan_body

    last_idx = text.index("\n@router.get(\"/last\")")
    last_body = text[last_idx: last_idx + 800]
    assert "await current_dev(authorization)" in last_body
    assert "await require_admin(authorization)" not in last_body

    # cache-stats + scanner-feedback + the newer bug-hunt-trigger
    # telemetry listing are admin-only; scan/last/fix remain user-scoped.
    assert text.count("await require_admin(authorization)") == 3
    telemetry_idx = text.index("async def list_bug_hunt_triggers")
    telemetry_body = text[telemetry_idx: telemetry_idx + 700]
    assert "await require_admin(authorization)" in telemetry_body
    assert 'raise HTTPException(403, "Admin only")' not in text


def test_vanguard_ci_routes_left_alone():
    """The CI ingestion endpoint must keep shared-token auth, while
    separate admin inspection routes may use the user-admin gate."""
    text = (_BACKEND / "routers" / "vanguard_ci.py").read_text()
    ingest_idx = text.index("async def ingest_ci_findings")
    ingest_body = text[ingest_idx: ingest_idx + 1800]
    assert "_verify_ci_auth(authorization)" in ingest_body
    assert "require_admin" not in ingest_body
    # Admin-only inspection routes are independent of CI ingestion.
    assert "await require_admin(authorization)" in text


# ─── Part 2 — /tools preview page ───────────────────────────────────

def test_tools_page_exists_and_has_all_four_cards():
    p = _FRONTEND / "pages" / "ToolsPage.jsx"
    assert p.exists(), "ToolsPage.jsx missing"
    src = p.read_text()
    for tool_id in ("bug-hunt", "vanguard", "security-scan", "health-scan"):
        assert f'id: "{tool_id}"' in src, f"missing tool entry: {tool_id}"
    # testids are built via template literal `tools-card-${tool.id}` —
    # the pattern lives in the JSX once and the suffix is per-tool at
    # render time.
    assert 'data-testid={`tools-card-${tool.id}`}' in src
    # UI-fix C1 (commit 81a908f3f8359ed4dc6e8c57bce1a60b418600f2)
    # deliberately changed the cards from previews to real links for the
    # two live pages; embedded tools still have no standalone route.
    assert 'route: "/bug-hunt"' in src
    assert 'route: "/codebase-health"' in src
    assert 'kind: "embedded"' in src
    assert 'route: "/admin/vanguard"' not in src


def test_tools_page_does_not_duplicate_the_dashboard_repo_picker():
    # UI-fix C1 (commit 81a908f3f8359ed4dc6e8c57bce1a60b418600f2)
    # removed the duplicate repo picker; this page now only links to
    # existing tools and must not make a second project-list request.
    src = (_FRONTEND / "pages" / "ToolsPage.jsx").read_text()
    assert '"your-org/frontend"' not in src
    assert '/cto/projects/list' not in src
    assert "function useRepos" not in src


def test_tools_page_has_no_stale_notify_form_for_live_or_embedded_tools():
    # UI-fix C1 (commit 81a908f3f8359ed4dc6e8c57bce1a60b418600f2)
    # replaced "Coming soon" cards + notify form with real links for live
    # tools and honest embedded-tool descriptions.
    src = (_FRONTEND / "pages" / "ToolsPage.jsx").read_text()
    assert 'api.post("/notify-interest"' not in src
    assert "notify-interest" not in src


def test_tools_route_registered_in_app_jsx():
    app = (_FRONTEND / "App.jsx").read_text()
    assert "ToolsPage" in app
    assert '<Route path="/tools"' in app


def test_sidebar_has_developer_tools_link_no_admin_gate():
    src = (_FRONTEND / "components" / "dashboard" / "v2" / "SidebarBound.jsx").read_text()
    # New TOOLS entry, no adminOnly flag.
    assert 'id: "tools",' in src
    assert "Developer tools" in src
    # The new id is NOT gated.  We approximate this by checking that
    # the `tools` id line does NOT contain adminOnly anywhere on it.
    tools_line = next(
        (ln for ln in src.splitlines() if 'id: "tools",' in ln),
        "",
    )
    assert "adminOnly" not in tools_line


def test_dashboard_routes_tools_id_to_slash_tools():
    src = (_FRONTEND / "pages" / "Dashboard.jsx").read_text()
    # onToolClick → /tools navigation handler is present.
    assert '_go("/tools")' in src


# ─── /notify-interest backend endpoint ──────────────────────────────

def test_notify_interest_router_is_not_exposed_without_a_client_form():
    # UI-fix C1 (commit 81a908f3f8359ed4dc6e8c57bce1a60b418600f2)
    # removed the notify form, so the unused persistence endpoint must not
    # be mounted as a public API route.
    main = (_BACKEND / "main.py").read_text()
    assert "from routers.notify_interest import router" not in main
    assert "notify_interest_router" not in main


def test_notify_interest_validates_input():
    src = (_BACKEND / "routers" / "notify_interest.py").read_text()
    # Allowed tools whitelist must match the four cards on /tools.
    for tool_id in ("bug-hunt", "vanguard", "security-scan", "health-scan"):
        assert f'"{tool_id}"' in src
    # Email regex + length cap.
    assert "_EMAIL_RX" in src
    # Per-IP rate limit.
    assert "_rate_check" in src
    # Persists into tool_notify_interest collection.
    assert "tool_notify_interest" in src
