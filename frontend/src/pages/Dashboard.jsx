/**
 * Dashboard.jsx — Iter 212m-82
 *
 * Real /dashboard route — REWRAPPED with the v0 design shell
 * (sidebar-changes.zip) while preserving every existing backend
 * connection: real ORA SSE chat, real Vanguard scan, real Loop mode,
 * real GitHub repo switching, real token system.
 *
 * Strategy: `<Shell requireAuth chromeless>` keeps the auth gate +
 * SessionCtx provider (so `useChatSession()` still works) but
 * skips Shell's legacy sidebar/topbar.  This file then renders the
 * v2 chrome around the SAME `<ChatPanel />` that already does all
 * the real work.
 *
 * What's WIRED to real data:
 *   • Sidebar.Repositories  → /cto/projects/list   (existing endpoint)
 *   • Sidebar repo click    → setActiveProjectId() (existing TabBar helper)
 *   • Sidebar.Tools         → tooltip-only for now; clicks route to
 *                             /codebase-health (Health), /bug-hunt (Bug Hunt)
 *   • Sidebar avatar drop   → real Edit Profile / Settings / Logout
 *                             (uses existing api.post("/auth/logout"))
 *   • TopBar breadcrumb     → {github_owner}/{github_repo} of active project
 *   • TopBar tabs           → Chat (real ChatPanel) / Preview (toggles the
 *                             existing iframe via aurem:toggle-preview)
 *                             / Graph (no-op for now — feature window WIP)
 *   • TopBar "New run"      → starts a new chat session via
 *                             window.dispatchEvent("aurem:chat-session-reset")
 *
 * What we DROPPED from the v0 mock:
 *   • Mock "ChatView" component (real ChatPanel takes its place)
 *   • Mock AskAdvisor side panel (the existing FloatingORAButton on the
 *     right is the real Ask Advisor — fires aurem:ora-open)
 *   • Mock Ship modal (real ship flow lives inside ChatPanel)
 */
import React, { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import Shell, { useChatSession } from "../components/Shell";
import ChatPanel from "../components/ChatPanel";
import {
  useActiveProject,
  setActiveProjectId as setActiveProjectIdGlobal,
} from "../components/TabBar";
import NewUserWizard from "../components/NewUserWizard";
import StarterChoiceModal from "../components/StarterChoiceModal";
import { useOverlaySlot } from "../hooks/useOverlaySlot";
import VisibilityKitPanel from "../components/VisibilityKitPanel";
import { EngagementNudge } from "../components/EngagementNudge";
import RepoCleanupBanner from "../components/RepoCleanupBanner";
import ConnectRepoTour from "../components/tour/ConnectRepoTour";     // Iter 212m-200
import AddLiveSiteModal from "../components/AddLiveSiteModal";        // Iter 212m-203
import ShipConfirmModal from "../components/ShipConfirmModal";
import ShipStreakWidget from "../components/ShipStreakWidget";
import SecretScanCard from "../components/SecretScanCard";
import SessionSwitcher from "../components/SessionSwitcher";
import { toast } from "../components/Toast";
import { api } from "../lib/api";
import { logout, getUser } from "../lib/api";

// v2 chrome
import { TopBar }       from "../components/dashboard/v2/TopBar";
import TopBarStatusSlot from "../components/TopBarStatusSlot";
import SidebarV2Bound   from "../components/dashboard/v2/SidebarBound";
import RailShell        from "../components/nav/RailShell";
import BottomTabBar from "../components/mobile/BottomTabBar";
import MobileMenuSheet from "../components/mobile/MobileMenuSheet";
import AskAdvisorReal   from "../components/dashboard/v2/AskAdvisorReal";
import { CONNECT_REPOSITORY_PATH, ProjectSwitcher } from "../components/dashboard/v2/ProjectSwitcher";
import { UserNotificationBell } from "../components/dashboard/v2/UserNotificationBell";
import { StaleDataNotice } from "../components/ui-states/UiStates.jsx";

const SHARE_MILESTONES = [10, 25, 50, 100, 250];

export default function Dashboard() {
  return (
    <Shell requireAuth chromeless>
      <DashboardV2Body />
    </Shell>
  );
}

function DashboardV2Body() {
  const { sessionId, setSessionId, refreshSessions } = useChatSession();
  const activeProject = useActiveProject();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [showWizard, setShowWizard] = useState(false);
  const [projectCount, setProjectCount] = useState(null);

  // Iter 212m-200 — Interactive Connect-Repo tour state. Reachable via
  // the email deep-link `?tour=connect-repo` (2026-08-28 · First-
  // Experience Wave B1/B7: the OTHER entry point, FinishSetupBanner's
  // "Show me how" button, was imported but never rendered anywhere in
  // this file — dead code, removed. ConnectRepoBanner is the single
  // hero CTA for a fresh, repo-less dashboard; it already opens the
  // same NewUserWizard this tour complements).
  const [tourOpen, setTourOpen] = useState(false);
  useEffect(() => {
    if (searchParams.get("tour") === "connect-repo") {
      setTourOpen(true);
      const next = new URLSearchParams(searchParams);
      next.delete("tour");
      setSearchParams(next, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  // v2 chrome state ----------------------------------------------------
  const [projects,         setProjects]         = useState([]);
  const [tab,              setTab]              = useState("Chat");
  // Phase 1 mobile view (2026-11-24) -- bottom tab bar selection (mobile only).
  const [mobileTab, setMobileTab] = useState("chat");
  // 2026-11-25 — Mobile nav fix (Teji's phone screenshot): the 56px desktop
  // rail showed on phones AND the bottom tab bar showed (Chat/Ship twice).
  // The rail is hidden on mobile now (rendered only when !isMobile below),
  // so Projects and Menu open their own bottom sheets instead of the
  // desktop sidebar drawer. `null` = no sheet open.
  const [mobileSheet, setMobileSheet] = useState(null); // null | "projects" | "menu"
  const closeMobileSheet = useCallback(() => {
    setMobileSheet(null);
    setMobileTab("chat");
  }, []);
  const handleMobileTabChange = (next) => {
    setMobileTab(next);
    if (next === "chat") {
      setMobileSheet(null);
      setTab("Chat");
    } else if (next === "projects") {
      // Repo switcher sheet (same repos RailShell's Chat flyout showed).
      setMobileSheet("projects");
    } else if (next === "menu") {
      // Menu sheet: Insights + Settings + Security + New run + AUTO + Logout.
      setMobileSheet("menu");
    } else if (next === "ship") {
      setMobileSheet(null);
      // Opens the CTO confirmation modal (ShipConfirmModal listens for it).
      window.dispatchEvent(new CustomEvent("aurem:open-ship-modal"));
    }
  };
  const [kitOpen,          setKitOpen]          = useState(false);
  // Iter 212m-143 — Track preview window state so the topbar "Preview"
  // tab can TOGGLE: click once → open, click again → close. Previously
  // every click hard-set `open: true` so a second click was a no-op.
  // ChatPanel broadcasts `aurem:preview-state-changed` on every state
  // flip (incl. auto-open when a code reply lands), so we just mirror
  // that here as the source of truth for the button's effective state.
  const [previewOpen,      setPreviewOpen]      = useState(false);
  // 2026-08-21 — Swift/Pro/Maxx + Loop picker moved OUT of the TopBar
  // into the chat composer (ModeLoopPill.jsx, lives inside ChatPanel
  // now) — Dashboard no longer needs to own/bridge this state.
  const [sidebarPinned,    setSidebarPinned]    = useState(false);
  const [sidebarHovered,   setSidebarHovered]   = useState(false);

  // Iter 212m-156 — Mobile drawer state.  The desktop sidebar reveal
  // logic (hover + left-edge mousemove) does NOTHING on touch
  // devices, leaving mobile users with no way to switch repos / open
  // tools / log out (caught by iter 212m-154 PROD chat E2E).  On
  // mobile (<=900 px viewport) we ignore the hover state and use
  // this explicit toggle driven by the hamburger button below.
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [isMobile,          setIsMobile]          = useState(() => {
    if (typeof window === "undefined") return false;
    try { return window.matchMedia("(max-width: 900px)").matches; }
    catch { return false; }
  });
  useEffect(() => {
    if (typeof window === "undefined") return undefined;
    const mq = window.matchMedia("(max-width: 900px)");
    const onChange = (e) => {
      setIsMobile(e.matches);
      if (!e.matches) { setMobileSidebarOpen(false); setMobileSheet(null); }   // back to desktop, close drawer + sheets
    };
    try { mq.addEventListener("change", onChange); }
    catch { mq.addListener(onChange); }
    return () => {
      try { mq.removeEventListener("change", onChange); }
      catch { mq.removeListener(onChange); }
    };
  }, []);
  // Auto-close the mobile drawer when the user picks a repo OR when
  // the underlying route changes — otherwise it stays open over the
  // chat surface and feels broken.
  const closeMobileSidebar = useCallback(() => setMobileSidebarOpen(false), []);
  // Iter 212m-124 — "edge-trigger reveal" lives separately from the
  // intent-based hover state.  When the sidebar is fully translated
  // off-screen we can't hover the panel itself; we listen for the
  // cursor crossing the left 16 px of the viewport instead.
  const [sidebarEdgeReveal, setSidebarEdgeReveal] = useState(false);
  // Iter 339i — founder: sidebar default HIDDEN on every load. Opens
  // via the bottom-left MENU tab (click) or the left-edge hover.
  // 2026-11-25 — Mobile nav fix: on mobile the MENU tab now opens the
  // Menu sheet (MobileMenuSheet), not this sidebar; the tab handler no
  // longer sets sidebarManualOpen. This state stays for the desktop
  // hover/edge-reveal path only.
  const [sidebarManualOpen, setSidebarManualOpen] = useState(false);
  const [chatActive,       setChatActive]       = useState(false);
  const [healthScore,      setHealthScore]      = useState(null);
  // Iter 212m-147 — Health ring UX hardening:
  //   • `healthScoreLoading` drives a "--" skeleton ring so the user
  //     never sees a flash of nothing → "0" when switching repos.
  //   • `_healthScoreCacheRef` keeps per-project last-known scores
  //     so a repo switch can show the cached value INSTANTLY while
  //     a background fetch refreshes.  Solves the "shows the previous
  //     repo's score for ~600ms" race.
  const [healthScoreLoading, setHealthScoreLoading] = useState(false);
  const [scoreFetchedAt, setScoreFetchedAt] = useState(null);
  const [scoreRefreshing, setScoreRefreshing] = useState(false);
  const [scoreRefreshTick, setScoreRefreshTick] = useState(0);
  const _healthScoreCacheRef = useRef(new Map());
  // Iter 339h — founder: Ask Advisor stays COMPRESSED by default on
  // every login / refresh; opens only when clicked.
  const [advisorCollapsed, setAdvisorCollapsed] = useState(true);

  // Minor 11 - announce the dashboard Ask Advisor panel on the same
  // aurem:ora-panel-state event useORAPanel dispatches, so the floating
  // ORA Guide button hides while the Advisor is open instead of covering
  // its input/send row.
  useEffect(() => {
    try {
      window.dispatchEvent(new CustomEvent("aurem:ora-panel-state", { detail: { open: !advisorCollapsed } }));
    } catch { /* ignore */ }
  }, [advisorCollapsed]);

  // 2026-08-20 — bug fix: OraGuideMascot's "Open Advisor" button
  // dispatches `aurem:ora-open` expecting FloatingORAButton to pick
  // it up, but FloatingORAButton is only mounted in Shell.jsx when
  // `!chromeless` — the dashboard route runs chromeless and uses its
  // own AskAdvisorReal panel instead, so the event previously had no
  // listener here and the button did nothing. Expand the real panel
  // on this event too.
  useEffect(() => {
    const onOraOpen = () => setAdvisorCollapsed(false);
    window.addEventListener("aurem:ora-open", onOraOpen);
    return () => window.removeEventListener("aurem:ora-open", onOraOpen);
  }, []);

  // 2026-08-20 — Live Site Reminder. ChatPanel fires this once per
  // project right after its first successful ship if there's no
  // preview_url yet, so the user doesn't hit an empty Preview tab.
  useEffect(() => {
    const onSuggest = () => setShowLiveSiteModal(true);
    window.addEventListener("aurem:suggest-live-site", onSuggest);
    return () => window.removeEventListener("aurem:suggest-live-site", onSuggest);
  }, []);

  // Iter 212m-124 — Left-edge reveal trigger.  Per founder spec:
  // once the sidebar fully hides (chatActive=true), the ONLY way to
  // bring it back without explicit pinning is to move the cursor
  // into the leftmost 16 px of the viewport.  Mouse leaving the
  // sidebar area (clientX > sidebar width) collapses it again so
  // the chat pane reclaims the full width.
  useEffect(() => {
    if (typeof window === "undefined") return undefined;
    const SIDEBAR_PX = 240;       // width of the expanded sidebar
    const onMove = (e) => {
      const x = e.clientX;
      if (x <= 16) {
        if (!sidebarEdgeReveal) setSidebarEdgeReveal(true);
      } else if (x > SIDEBAR_PX + 24) {
        // Mouse drifted off the sidebar — re-hide (edge OR manual).
        if (sidebarEdgeReveal) setSidebarEdgeReveal(false);
        if (sidebarManualOpen) setSidebarManualOpen(false);
      }
    };
    window.addEventListener("mousemove", onMove, { passive: true });
    return () => window.removeEventListener("mousemove", onMove);
  }, [sidebarEdgeReveal, sidebarManualOpen]);

  // Iter 212m-111 — Theme is permanently locked to NIGHT (dark). The
  // user-facing day/night toggle has been removed per founder spec.
  // The data-theme attribute below is hard-coded to "dark" so any
  // CSS variable scoped to [data-theme="dark"] resolves correctly.
  const effectiveTheme = "dark";

  // ── Real /cto/projects/list load + refresh ────────────────────────
  // Iter 212m-104 — Instant render: read localStorage cache synchronously
  // (default useState value), then refresh from server in the background.
  // Eliminates the 200-800ms "no repos visible" flicker right after
  // login that made users think repos were missing.
  const PROJECTS_CACHE_KEY = "aurem_projects_cache";
  const [projectsHydrated, setProjectsHydrated] = useState(false);
  useEffect(() => {
    if (projectsHydrated) return;
    try {
      const raw = localStorage.getItem(PROJECTS_CACHE_KEY);
      if (raw) {
        const cached = JSON.parse(raw);
        if (Array.isArray(cached) && cached.length > 0) {
          setProjects(cached);
          setProjectCount(cached.length);
        }
      }
    } catch { /* corrupt cache — ignore */ }
    setProjectsHydrated(true);
  }, []);
  const reloadProjects = useCallback(() => {
    api.get("/cto/projects/list")
      .then((r) => {
        const list = (r.data?.projects || []);
        setProjects(list);
        setProjectCount(list.length);
        try { localStorage.setItem(PROJECTS_CACHE_KEY, JSON.stringify(list)); }
        catch { /* quota / private mode — ignore */ }
        // 2026-08-27 · Journey Watch Phase 1 fix (signup drop-off F1):
        // this used to auto-open the wizard at ZERO clicks. Later
        // replaced with a banner-first, click-to-open flow.
        // 2026-09-09 — founder ticket Part 0/1: real funnel data (not
        // a guess) showed the banner-first approach was ALSO failing
        // — new signups just never clicked it (Sessions:0). Reverted
        // to auto-showing on first load, but now as a real, skippable
        // gate (showGate below) rather than an unskippable modal —
        // the earlier F1 fix's actual complaint (permission-ask
        // before value) is addressed by Skip staying one real click
        // away, not by hiding the ask behind a banner nobody clicks.
      })
      .catch(() => { /* silent — cached list keeps the UI populated */ });
  }, []);

  useEffect(() => {
    reloadProjects();
    window.addEventListener("aurem:projects-refresh", reloadProjects);
    return () => window.removeEventListener(
      "aurem:projects-refresh", reloadProjects,
    );
  }, [reloadProjects]);

  // Iter 212m-32 — open wizard automatically when landing on
  // /dashboard?action=connect-repo (from the onboarding nudge email).
  useEffect(() => {
    if (searchParams.get("action") === "connect-repo") {
      setShowWizard(true);
      const next = new URLSearchParams(searchParams);
      next.delete("action");
      setSearchParams(next, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  const openWizardFromBanner = useCallback(() => setShowWizard(true), []);
  const onWizardComplete     = useCallback(() => {
    setShowWizard(false);
    reloadProjects();
  }, [reloadProjects]);

  // 2026-09-09 — founder ticket Part 0 (round 2): the post_skip
  // nudge's "Connect" action now lives inside OraGuideMascot (single
  // floating entry point) instead of its own removed badge, and the
  // mascot has no direct handle on Dashboard's `showWizard` state —
  // same cross-component event pattern as `aurem:ora-open` elsewhere.
  useEffect(() => {
    window.addEventListener("aurem:open-connect-wizard", openWizardFromBanner);
    return () => window.removeEventListener("aurem:open-connect-wizard", openWizardFromBanner);
  }, [openWizardFromBanner]);

  // ── Mandatory Repo-Connect Gate (2026-09-09), Part 1 ─────────────
  // `gateSkipped === null` while loading (fail nothing yet — the
  // gate simply doesn't render until we know); resolves to a bool.
  // Fails OPEN on error (treated as "skipped") so a broken check can
  // never trap a user behind a gate that will never clear — same
  // philosophy as the rest of this onboarding flow: skippable, not
  // a hard wall.
  const [gateSkipped, setGateSkipped] = useState(null);
  useEffect(() => {
    api.get("/onboarding/repo-connect-gate/state")
      .then((r) => setGateSkipped(!!r.data?.skipped))
      .catch(() => setGateSkipped(true));
  }, []);
  const showGate = projectCount === 0 && gateSkipped === false;
  // UI-fix D1 — announce to the overlay coordinator whenever either
  // NewUserWizard flavor (banner-triggered or the mandatory gate) is
  // on screen, so the mascot's auto-open bubble backs off instead of
  // piling on top of it.
  useOverlaySlot("wizard", showWizard || showGate);
  // UI-fix D3 — tracks whether RepoCleanupBanner currently has a
  // blocking repo issue to show; gates the next-action nudges below.
  const [hasBlockingBanner, setHasBlockingBanner] = useState(false);

  // 2026-09-22 — chat_opened funnel-event timing fix. ChatPanel below
  // mounts unconditionally (the gate is an overlay ON TOP of it, not a
  // render gate — see the `showGate` conditional JSX block near the
  // end of this component that wraps NewUserWizard), so
  // `chat_opened` used to fire the instant a brand-new user landed on
  // /dashboard, even while the mandatory repo-connect gate was actively
  // blocking them. That made "stuck at the gate" users indistinguishable
  // from users who'd actually reached usable chat in the activity log.
  // `chatOpenReady` mirrors `showGate`'s own two-fact wait (don't decide
  // before both `projectCount` and `gateSkipped` have resolved), then
  // only reports "ready" once the gate is truly resolved — either a real
  // project exists, or the user explicitly clicked Skip. Flips to true
  // live (no reload needed) the moment either happens, since it derives
  // from the same state `showGate` already reacts to.
  const chatOpenReady =
    projectCount !== null &&
    (projectCount > 0 || gateSkipped !== null) &&
    !showGate;

  // Iter 145 — celebratory ship milestone toast (carried over from
  // the old Dashboard verbatim — no functional change).
  useEffect(() => {
    const handler = (e) => {
      const id = e?.detail?.task_id;
      if (!id) return;
      api.get("/wrapped/me?period=all_time").then((r) => {
        const shipped = r.data?.stats?.tasks_shipped || 0;
        const milestone = SHARE_MILESTONES.find(
          (m) => shipped >= m
            && !localStorage.getItem(`aurem_toast_${m}`),
        );
        if (!milestone) return;
        try { localStorage.setItem(`aurem_toast_${milestone}`, "1"); }
        catch { /* ignore */ }
        toast({
          message: `🎉 You've shipped ${milestone} tasks with AUREM — tap to share your Wrapped`,
          kind: "info",
          duration: 8000,
          onClick: () => navigate("/wrapped"),
          position: "bottom-right",   // iter 212m-221 — avoid header overlap
        });
      }).catch(() => { /* silent */ });
    };
    window.addEventListener("aurem:shipped", handler);
    return () => window.removeEventListener("aurem:shipped", handler);
  }, [navigate]);

  // Track when ChatPanel reports streaming started/ended, so the
  // sidebar auto-collapses (v0 design's "in-chat" behaviour).
  // Iter 212m-111 — Focus Mode: any user activity inside the chat
  // pane (typing in composer, scrolling history, clicking inside
  // chat) also flips chatActive=true so the sidebar / topbar / Ask
  // Advisor all fade away. They reappear on hover near their
  // respective edges (handled in their own mousemove listeners).
  useEffect(() => {
    const onStart = () => setChatActive(true);
    const onReset = () => setChatActive(false);
    const onFocus = () => setChatActive(true);
    window.addEventListener("aurem:chat-session-started", onStart);
    window.addEventListener("aurem:chat-session-reset", onReset);
    window.addEventListener("aurem:chat-focus", onFocus);
    return () => {
      window.removeEventListener("aurem:chat-session-started", onStart);
      window.removeEventListener("aurem:chat-session-reset", onReset);
      window.removeEventListener("aurem:chat-focus", onFocus);
    };
  }, []);

  // Iter 212m-111 — Auto-collapse Ask Advisor on chat focus; expand
  // again when the cursor lands near the right edge (last 32 px). The
  // existing AskAdvisor toggle button keeps working — this just adds
  // a hover-reveal complement so users don't have to chase the toggle.
  // Iter 212m-112 — Effect deps are intentionally limited to
  // `chatActive` (not `advisorCollapsed`) so the hover-reveal path on
  // the mousemove listener below doesn't get instantly reverted by
  // this effect re-firing on advisorCollapsed flips.
  const advisorAutoRef = useRef(false);
  useEffect(() => {
    if (chatActive) {
      // Auto-collapse ONCE per chatActive=true transition.
      if (!advisorAutoRef.current) {
        advisorAutoRef.current = true;
        setAdvisorCollapsed(true);
      }
    } else if (advisorAutoRef.current) {
      // Iter 212m-122 — Per founder spec: do NOT auto-re-expand the
      // Ask Advisor when the chat becomes inactive. Once collapsed
      // (by either focus mode or the user's manual click), the ONLY
      // way to bring it back is to click the small ADVISOR toggle.
      // We still flip the ref so the next chatActive=true transition
      // can collapse again if the user re-opened it manually.
      advisorAutoRef.current = false;
    }
  }, [chatActive]);
  // Iter 212m-122 — Per founder spec: once Ask Advisor auto-collapses
  // (chat focus mode), the ONLY way to re-open it is to click the
  // small "ADVISOR" toggle button. No hover-reveal, no edge-trigger.
  // The previous mousemove listener that auto-expanded the panel
  // when the cursor entered the last 32 px of the right edge has
  // been intentionally removed — it surprised the user mid-typing
  // and broke the focus-mode contract.

  // Iter 212m-147 — Per-repo health score:
  //   1. Switch repo → instantly show cached score (no 0/flash).
  //   2. Show "--" skeleton if no cache (loading: true).
  //   3. Background-refetch and update cache + state.
  //   4. Stale-while-revalidate: cached score stays until fresh
  //      arrives, so the user never sees their score drop to 0
  //      mid-switch.
  useEffect(() => {
    const pid = activeProject?.project_id;
    if (!pid) { setHealthScore(null); setHealthScoreLoading(false); return; }
    // 1) Instant-show cached value if we have one.
    const cached = _healthScoreCacheRef.current.get(pid);
    if (cached !== undefined) {
      setHealthScore(cached.score);
      setScoreFetchedAt(cached.fetchedAt || null);
      setHealthScoreLoading(false);
    } else {
      setHealthScore(null);
      setHealthScoreLoading(true);
    }
    // 2) Always refetch in the background so the cache stays warm.
    let cancelled = false;
    setScoreRefreshing(true);
  api.get(`/codebase-health/last?project_id=${pid}`)
      .then((r) => {
        if (cancelled) return;
        const raw = r.data?.score;
        // Distinguish "no scan yet" (null/undefined → hide ring) from
        // a real "score: 0" (legitimately critical → show red ring).
        const normalised = typeof raw === "number" ? raw : null;
        _healthScoreCacheRef.current.set(pid, { score: normalised, fetchedAt: Date.now() });
        setHealthScore(normalised);
        setHealthScoreLoading(false);
        setScoreFetchedAt(Date.now());
        setScoreRefreshing(false);
      })
      .catch(() => {
        if (cancelled) return;
        setScoreRefreshing(false);
        setHealthScoreLoading(false);
      });
    return () => { cancelled = true; };
  }, [activeProject?.project_id, scoreRefreshTick]);

  // ── Map real projects → Sidebar shape ────────────────────────────
  const repoEntries = projects.map((p) => ({
    id:     p.project_id,
    owner:  p.github_owner || "",
    name:   p.github_repo || p.name,
    branch: p.branch || "main",
    dot:    p.project_id === activeProject?.project_id ? "orange" : "gray",
    active: p.project_id === activeProject?.project_id,
    raw:    p,
  }));

  // 2026-02 — Issue #1 bug B. Switching the active project must clear
  // any stale `?session=<id>` left in the URL from a previous
  // "open from Previous chats" deep link — otherwise Shell's mount
  // effect (which re-runs on every activeProjectId change) wrongly
  // re-adopts that OLD project's session under the NEW project's
  // key. Shared by both project-switch entry points below.
  const switchActiveProject = useCallback((id) => {
    setActiveProjectIdGlobal(id);
    if (searchParams.get("session")) {
      const next = new URLSearchParams(searchParams);
      next.delete("session");
      setSearchParams(next, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  const handleSelectRepo = useCallback((repo) => {
    if (!repo?.id) return;
    switchActiveProject(repo.id);
  }, [switchActiveProject]);

  const handleAddRepo  = useCallback(() => setShowWizard(true), []);

  // Iter 212m-204 — Listen for global "open Add Repository" event so
  // any child (PreviewPanel codebase error, banners, tour tooltip
  // CTAs) can request the wizard without prop-drilling.
  useEffect(() => {
    const onOpen = () => setShowWizard(true);
    window.addEventListener("aurem:open-add-repo", onOpen);
    return () => window.removeEventListener("aurem:open-add-repo", onOpen);
  }, []);
  const handleNewRun   = useCallback(() => {
    // TC-11 fix (Feb 2026) — Rotate the sessionId so ChatPanel's
    // `useEffect([sessionId])` at line 1181 fetches fresh (empty)
    // history and paints [WELCOME]. That effect ALSO fires
    // ChatPanel:374 which dispatches `aurem:chat-session-reset`
    // downstream — so the cosmetic listeners (chatActive,
    // toolbarHidden, hiddenForTyping) still flip correctly as a
    // second-order side effect. No need to dispatch the event
    // manually here anymore; doing so caused a double-dispatch that
    // fired the cosmetic flags before sessionId had settled.
    if (typeof setSessionId === "function") {
      const newId =
        (typeof crypto !== "undefined" && crypto.randomUUID)
          ? crypto.randomUUID()
          : `s_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      setSessionId(newId);
    } else {
      // Fallback for any environment where the context isn't wired
      // (shouldn't happen in prod — Shell always provides it) so we
      // at least keep the pre-fix cosmetic reset firing.
      window.dispatchEvent(new CustomEvent("aurem:chat-session-reset"));
    }
    // 2026-02 — Issue #1 bug A. A stale `?session=<old-id>` left over
    // from an earlier explicit "open from Previous chats" deep link
    // must be cleared here too, otherwise a refresh right after
    // "New run" re-adopts the OLD conversation (Shell's mount effect
    // gives an explicit `?session=` top priority on every reload).
    if (searchParams.get("session")) {
      const next = new URLSearchParams(searchParams);
      next.delete("session");
      setSearchParams(next, { replace: true });
    }
  }, [setSessionId, searchParams, setSearchParams]);
  const handleTogglePreview = useCallback(() => {
    // Iter 212m-143 — flip the state instead of hard-setting open:true
    // so consecutive clicks on the topbar Preview tab actually toggle
    // the panel open/closed (Claude-style behaviour).
    //
    // Iter 212m-203 — if the user is OPENING the preview on a project
    // that has no `preview_url` yet, intercept and show a lightweight
    // "Add your live site" modal instead of dropping them into an
    // empty iframe. On save we PATCH the project and let the effect
    // that mirrors ChatPanel state open the panel naturally.
    setPreviewOpen((cur) => {
      const next = !cur;
      const needsLiveSite =
        next
        && !!activeProject?.project_id
        && !(activeProject?.preview_url || "").trim();
      if (needsLiveSite) {
        setShowLiveSiteModal(true);
        // Don't broadcast open — modal owns the flow now.
        return cur;
      }
      window.dispatchEvent(new CustomEvent("aurem:toggle-preview", {
        detail: { open: next },
      }));
      // When closing the preview we should also re-select the Chat tab
      // so the topbar's "active" highlight follows the visible state.
      if (!next) setTab("Chat");
      return next;
    });
  }, [activeProject]);

  // Iter 212m-203 — Add-live-site modal state (per-visit). Opens the
  // first time a user clicks Preview on a project without a saved
  // `preview_url`, PATCHes the value on save, then broadcasts the
  // toggle event so the existing preview panel wiring lights up.
  const [showLiveSiteModal, setShowLiveSiteModal] = useState(false);
  // Trust Surfaces (S1-P4), 2026-08-29 — auto-detect the live URL
  // from repo config BEFORE showing the manual modal; one-tap
  // confirm if found, existing manual entry unchanged if not.
  const [detectedLiveUrl, setDetectedLiveUrl] = useState({ url: "", source: null, checked: false });
  useEffect(() => {
    if (!showLiveSiteModal || !activeProject?.project_id) return;
    setDetectedLiveUrl({ url: "", source: null, checked: false });
    api.get(`/cto/projects/${activeProject.project_id}/detect-live-url`)
      .then((r) => setDetectedLiveUrl({ url: r.data?.url || "", source: r.data?.source || null, checked: true }))
      .catch(() => setDetectedLiveUrl({ url: "", source: null, checked: true }));
  }, [showLiveSiteModal, activeProject?.project_id]);
  const handleSaveLiveSite = useCallback(async (url) => {
    if (!activeProject?.project_id) return;
    await api.patch(`/cto/projects/${activeProject.project_id}`, { preview_url: url });
    // Optimistically reflect on the in-memory project so the iframe
    // renders immediately without waiting for the next list-fetch.
    activeProject.preview_url = url;
    setShowLiveSiteModal(false);
    setPreviewOpen(true);
    window.dispatchEvent(new CustomEvent("aurem:toggle-preview", {
      detail: { open: true },
    }));
    setTab("Preview");
  }, [activeProject]);

  // Iter 212m-143 — keep our local `previewOpen` mirror in sync with
  // ChatPanel's authoritative state (which can flip on its own when a
  // code reply lands, when a project with `preview_url` is selected,
  // or when the user hits the Hide button inside the preview panel).
  useEffect(() => {
    const onState = (e) => {
      const open = !!e?.detail?.open;
      setPreviewOpen(open);
      // If the panel closed for any reason, the Preview tab shouldn't
      // stay highlighted as "active".
      if (!open) setTab((cur) => (cur === "Preview" ? "Chat" : cur));
    };
    window.addEventListener("aurem:preview-state-changed", onState);
    return () => window.removeEventListener("aurem:preview-state-changed", onState);
  }, []);

  // Iter 212m-124 — Two sidebar states now:
  //   • sidebarCollapsed → still drives the existing narrow icon-rail
  //     mode that the in-sidebar toggle button uses (manual collapse).
  //   • sidebarFullyHidden → full translateX(-100%), used when the
  //     user is typing in chat. Reveal trigger is the left-edge
  //     mousemove listener above + sidebarPinned (explicit intent).
  // Iter 212m-156 — On mobile (<=900 px) the hover/edge-reveal logic
  // is bypassed: visibility is driven purely by `mobileSidebarOpen`
  // because touch devices can't synthesise the cursor events that
  // gate the desktop behaviour.
  // Iter 339i — sidebar is HIDDEN BY DEFAULT (fresh load / refresh).
  // Visible only while: pinned, manual (bottom-left MENU tab click),
  // left-edge hover reveal, or panel hover. Mobile stays drawer-driven.
  const sidebarCollapsed = !isMobile
    && !sidebarPinned && !sidebarHovered && !sidebarEdgeReveal
    && !sidebarManualOpen;
  const sidebarFullyHidden = isMobile
    ? !mobileSidebarOpen
    : (!sidebarPinned && !sidebarEdgeReveal && !sidebarManualOpen
       && !sidebarHovered);
  const user = getUser() || {};

  return (
    <div className="ds2-root aurem-dashboard-root" data-testid="dashboard-v2-root"
      data-theme={effectiveTheme}
      style={{ overflow: "hidden" }}>
      {/* Iter 212m-156 — mobile drawer fade-in keyframes. */}
      <style>{`
        @keyframes ds2-fade-in {
          from { opacity: 0 }
          to   { opacity: 1 }
        }
      `}</style>
      <div style={{ display: "flex", height: "100%", width: "100%" }}>

        {/* Iter 356 — Unified rail shell replaces the hover-expand
            sidebar, the mobile hamburger/drawer and the bottom-left
            MENU tab. The rail (56px) is always visible on every
            viewport; the Chat flyout carries the repo switcher +
            recent chats that used to live in the old sidebar. Old
            components stay in the tree unused until Phase 4 cleanup. */}
        {/* 2026-11-25 — Mobile nav fix (Teji's phone screenshot): the 56px
            desktop rail showed on phones AND the bottom tab bar showed
            (Chat/Ship twice, layout squeezed). The rail is desktop-only
            now — on mobile (<=900px) its items live in the bottom sheets
            (MobileMenuSheet, opened from the tab bar below) instead. */}
        {!isMobile && (
          <RailShell
            railOnly
            repos={repoEntries}
            onSelectRepo={handleSelectRepo}
            onAddRepo={handleAddRepo}
          />
        )}

        {/* Main column */}
        <div style={{ display: "flex", flexDirection: "column",
                      minWidth: 0, flex: 1 }}>
          <TopBar
            tab={tab}
            onTabChange={(next) => {
              // Iter 212m-143 — if user clicks the Preview tab while
              // the preview is ALREADY visible, treat that as "hide"
              // (Claude-style toggle). Otherwise: open it.
              if (next === "Preview") {
                handleTogglePreview();
                // If the preview was already open, the toggle will
                // close it and reset tab → "Chat" inside the callback.
                // Don't double-write tab here.
                if (!previewOpen) setTab("Preview");
                return;
              }
              setTab(next);
              if (next === "Kit") {
                setKitOpen(true);
              }
              if (next === "Graph") {
                // Iter 212m-106 — opens the existing GraphPanel drawer
                // (force-directed nodes of the active project's repo).
                window.dispatchEvent(new CustomEvent("aurem:toggle-graph", {
                  detail: { open: true },
                }));
              }
              if (next === "Chat") {
                // Best-effort hide of the preview when returning to Chat.
                window.dispatchEvent(new CustomEvent("aurem:toggle-preview", {
                  detail: { open: false },
                }));
                window.dispatchEvent(new CustomEvent("aurem:toggle-graph", {
                  detail: { open: false },
                }));
                setKitOpen(false);
              }
            }}
            hidden={false}
            onNewRun={handleNewRun}
            // 2026-11-25 — Mobile nav fix: the rail (with the logo) is
            // hidden on mobile, so the logo moves into the top bar
            // (TopBar renders it only at <=900px).
            onLogoClick={() => navigate("/dashboard")}
            breadcrumb={activeProject ? {
              owner:  activeProject.github_owner || "",
              repo:   activeProject.github_repo  || activeProject.name || "",
              branch: activeProject.branch       || "main",
            } : { owner: "", repo: "", branch: "" }}
            projectSwitcherSlot={
              <ProjectSwitcher
                projects={projects}
                activeProjectId={activeProject?.project_id}
                onSelect={switchActiveProject}
          onAddRepository={() => navigate(CONNECT_REPOSITORY_PATH)}
              />
            }
            notificationBellSlot={<UserNotificationBell />}
            hasRepo={!!activeProject}
            healthScore={healthScore}
            healthScoreLoading={healthScoreLoading}
            statusSlot={<TopBarStatusSlot sessionId={sessionId} />}
            historySlot={<SessionSwitcher />}
            streakSlot={
              <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
                <ShipStreakWidget />
                <SecretScanCard
                  variant="dashboard"
                  repoOwner={activeProject?.github_owner}
                  repoName={activeProject?.github_repo}
                />
              </span>
            }
          />

          {/* Empty-state banner above ChatPanel */}
          <div style={{ flex: 1, minHeight: 0, display: "flex",
                        flexDirection: "column", overflow: "hidden" }}>
            {/* Iter 212m-136 — orphan-repo cleanup banner. Auto-hides
                when no projects are broken. Renders ABOVE the
                post-skip engagement nudge below so the user is
                reminded to clean up stale rows first. */}
            {/* Iter 390 — PersonalTrackBanner removed. Every new signup
                now defaults to "developer" at insert time and the
                startup backfill (main.py::_backfill_dev_users_track)
                migrates any legacy null-track row on boot, so the
                banner's "track is null" trigger can never fire. */}
            {/* 2026-09-09 — founder ticket Part 0: the old always-on
                "Connect your repo to unlock your free SEO fix" banner
                (ConnectRepoBanner) is removed from here — it's now
                fully superseded by the mandatory gate (Dashboard
                renders <NewUserWizard asGate .../> below whenever
                showGate is true) plus the small post-skip nudge
                right below this comment once a user has explicitly
                skipped that gate. Two competing always-visible
                banners was the exact clutter problem being fixed. */}
            <RepoCleanupBanner onHasBlocking={setHasBlockingBanner} />
            {/* UI-fix D3 — cap the dashboard to 2 competing banners at
                once: the blocking repo-cleanup banner (priority 1)
                above, and at most ONE next-action nudge (priority 2)
                below. The full detail for whichever nudge is
                deferred stays reachable via the notification bell
                (repo_revoked / scan_done notification types already
                cover the same underlying signal). */}
            {!hasBlockingBanner && projectCount === 0 && gateSkipped === true && (
              <EngagementNudge variant="post_skip" />
            )}
            {!hasBlockingBanner && !!activeProject && (
              <EngagementNudge variant="post_scan" projectId={activeProject.project_id} />
            )}
            <div data-testid="chat-pane"
              style={{ flex: 1, minHeight: 0, width: "100%",
                       minWidth: 0, overflow: "hidden" }}>
              {healthScore !== null && scoreRefreshing && scoreFetchedAt && (<StaleDataNotice lastUpdatedMinutes={Math.max(0, Math.round((Date.now() - scoreFetchedAt) / 60000))} onRefresh={() => setScoreRefreshTick((t) => t + 1)} />)}
              <ChatPanel
                sessionId={sessionId}
                onTurnSaved={refreshSessions}
                activeProject={activeProject}
                readyToTrackOpen={chatOpenReady}
              />
            </div>
          </div>
        {/* Phase 1 mobile view (2026-11-24) -- bottom tab bar (mobile only, <=900px). */}
        <BottomTabBar activeTab={mobileTab} onTabChange={handleMobileTabChange} />
        {/* 2026-11-25 — Mobile nav fix: bottom sheets for the Projects and
            Menu tabs. The desktop rail is hidden on mobile, so the rail's
            repo switcher + settings/security/AUTO/logout live here now —
            the tabs no longer open the desktop sidebar drawer. */}
        <MobileMenuSheet
          sheet={mobileSheet}
          open={mobileSheet !== null}
          onClose={closeMobileSheet}
          repos={repoEntries}
          onSelectRepo={handleSelectRepo}
          onAddRepo={handleAddRepo}
          onNewRun={handleNewRun}
          onLogout={() => {
            try { logout(); } catch { /* ignore */ }
            navigate("/login");
          }}
        />
        </div>

        {/* Real Ask Advisor — replaces legacy FloatingORAButton in chromeless mode.
            2026-08 — the "ORA GUIDE" suggestions card (topSlot) moved off this
            sidebar and into the floating OraGuideMascot bubble (bottom-right),
            per founder direction — one robot does all the guiding. */}
        <AskAdvisorReal
          collapsed={advisorCollapsed}
          onCollapse={setAdvisorCollapsed}
          projectId={activeProject?.project_id || null}
        />
      </div>

      {showWizard && <NewUserWizard onComplete={onWizardComplete} />}
      {showGate && (
        <NewUserWizard
          asGate
          onComplete={onWizardComplete}
          onSkip={() => setGateSkipped(true)}
        />
      )}
      {/* Iter 212m-200 — Connect-Repo interactive tour overlay. */}
      {tourOpen && <ConnectRepoTour onClose={() => setTourOpen(false)} />}

      {/* 2026-09-28 "ACTIVATION FIRST" Part 3 — guided first-task
          modal (website scan / paste-code bugfix / demo project).
          Always mounted (listens for aurem:open-starter-choices); the
          repo-connect gate's Skip action and the post_skip mascot
          nudge both fire that event. */}
      <StarterChoiceModal />

      {/* 2026-08-30 — Visibility Kit visual panel (spec §6), the
          "Kit" tab. Only renders when a project with a repo is active
          (TopBar's own TABS.filter already hides the tab otherwise). */}
      {kitOpen && activeProject?.project_id && (
        <VisibilityKitPanel
          projectId={activeProject.project_id}
          siteDomain={(() => {
            try { return activeProject.preview_url ? new URL(activeProject.preview_url).hostname : null; }
            catch { return null; }
          })()}
          onClose={() => { setKitOpen(false); setTab("Chat"); }}
        />
      )}

      {/* 2026-08-20 — bug fix: this modal was imported but never
          rendered, so clicking Preview on a project with no
          preview_url set `showLiveSiteModal=true` and nothing ever
          appeared (dead click — tab highlighted, no content). */}
      {showLiveSiteModal && (
        <AddLiveSiteModal
          projectName={activeProject?.name}
          onSave={handleSaveLiveSite}
          onCancel={() => setShowLiveSiteModal(false)}
          detectedUrl={detectedLiveUrl.url}
          detectedSource={detectedLiveUrl.source}
        />
      )}

      {/* Iter 212m-86 BUG 5 — Ship via CTO confirmation modal.
          Mounted once; opens on `aurem:open-ship-modal` event. */}
      <ShipConfirmModal />
    </div>
  );
}


/**
 * Local thin wrapper around the v2 Sidebar to inject:
 *   • Real repos (already mapped to v0 shape above)
 *   • Real avatar + dropdown menu actions
 *   • Tool routing — Vanguard → Security tab inside ChatPanel,
 *                    Health   → /codebase-health,
 *                    Bug Hunt → /bug-hunt,
 *                    Graph    → /feature-window
 */
function SidebarReal({
  collapsed, pinned, onPinChange,
  repos, onSelectRepo, onAddRepo, user,
  onAfterAction,
  isMobile = false,
}) {
  const navigate = useNavigate();
  // Wrap navigate so the parent (Dashboard) can auto-close the mobile
  // drawer right after any nav action.
  const _go = (to) => {
    try { navigate(to); } finally { onAfterAction?.(); }
  };
  return (
    <SidebarV2Bound
      collapsed={collapsed}
      pinned={pinned}
      onPinChange={onPinChange}
      repos={repos}
      onSelectRepo={onSelectRepo}
      onAddRepo={onAddRepo}
      isMobile={isMobile}
      onToolClick={(toolId) => {
        if (toolId === "tools") _go("/tools");
        // Iter 212m-189 — Developer tools accordion sub-items route to
        // /tools/<slug> (only "live" tools dispatch this).
        else if (toolId.startsWith("tool:")) _go(`/tools/${toolId.slice(5)}`);
      }}
      user={user}
      onLogout={() => {
        try { logout(); } catch { /* ignore */ }
        _go("/login");
      }}
      onSettings={() =>     _go("/settings")}
    />
  );
}
