/**
 * TopBar.jsx — Iter 212m-81 — JSX port of v0 `topbar.tsx`.
 */
import React, { useEffect, useState } from "react";
import { cn } from "./cn";
import { MonitorPlay, Workflow, ChevronRight, Plus, Sparkles } from "lucide-react";

// 2026-09-17 — "Chat" toggle removed from this tab row per founder
// request (screenshot review): chat is the default/home view of the
// dashboard already — a redundant tab chip for it just added visual
// noise next to Preview/Graph/Kit. `tab` state still defaults to and
// falls back to "Chat" internally elsewhere in Dashboard.jsx (closing
// Kit, repo disconnect, etc.) — only the clickable chip is gone.
// Removing it from this array also naturally shifts Preview/Graph/Kit
// left into the vacated slot (plain flex row, no fixed offsets).
const TABS = [
  { id: "Preview", label: "Preview", icon: MonitorPlay },
  { id: "Graph",   label: "Map", icon: Workflow },
  { id: "Kit",     label: "Get found", icon: Sparkles },
];

function HealthRing({ score = 87 }) {
  const r = 13;
  const c = 2 * Math.PI * r;
  const offset = c * (1 - score / 100);
  // Iter 355 — colors must mirror the backend `_category_label` bands
  // (codebase_health.py): <20 CRITICAL, 20-49 NEEDS ATTENTION,
  // 50-80 GOOD, >80 HEALTHY. The old 80/50 cutoffs disagreed with the
  // Health page (score 44 → page amber "NEEDS ATTENTION" but ring RED;
  // score 80 → page "GOOD" but ring GREEN) — the founder's
  // "health badge showing wrong data" suggestion (2026-07-12).
  const ringColor =
    score > 80 ? "#22c55e"
    : score >= 50 ? "#38bdf8"
    : score >= 20 ? "#f59e0b"
    : "#ef4444";
  const ringLabel =
    score > 80 ? "HEALTHY"
    : score >= 50 ? "GOOD"
    : score >= 20 ? "NEEDS ATTENTION"
    : "CRITICAL RISK";
  return (
    <div className="flex items-center gap-1.5"
         data-testid="topbar-health-ring"
         data-health-score={score}
         title={`Codebase health · ${score}/100 · ${ringLabel}`}>
      <div className="relative size-9 shrink-0">
        <svg viewBox="0 0 36 36" className="size-9 -rotate-90">
          <circle cx="18" cy="18" r={r} fill="none" stroke="#222222" strokeWidth="3" />
          <circle cx="18" cy="18" r={r} fill="none" stroke={ringColor} strokeWidth="3"
            strokeLinecap="round" strokeDasharray={c} strokeDashoffset={offset} />
        </svg>
        <span className="absolute inset-0 flex items-center justify-center text-[10px] font-bold tabular-nums text-foreground">{score}</span>
      </div>
      <span className="ds2-topbar-health-label text-[9px] font-semibold uppercase tracking-[0.1em] text-muted-foreground">Health</span>
    </div>
  );
}

/* Iter 212m-147 — Skeleton ring shown while the score is being fetched.
 * Prevents the "ring vanishes → ring re-appears with 0" flash on repo
 * switch. Renders a muted ring with `--` instead of a number. */
function HealthRingSkeleton() {
  const r = 13;
  return (
    <div className="flex items-center gap-1.5"
         data-testid="topbar-health-ring-skeleton"
         title="Loading health score…">
      <div className="relative size-9 shrink-0">
        <svg viewBox="0 0 36 36" className="size-9 -rotate-90">
          <circle cx="18" cy="18" r={r} fill="none" stroke="#222222" strokeWidth="3" />
          <circle cx="18" cy="18" r={r} fill="none" stroke="#404040" strokeWidth="3"
            strokeLinecap="round" strokeDasharray="6 4" />
        </svg>
        <span className="absolute inset-0 flex items-center justify-center text-[10px] font-bold tabular-nums text-muted-foreground">--</span>
      </div>
      <span className="ds2-topbar-health-label text-[9px] font-semibold uppercase tracking-[0.1em] text-muted-foreground">Health</span>
    </div>
  );
}

// 2026-11-25 — Mobile nav fix: the same gold O logo asset RailShell
// uses (its 56px rail is hidden on mobile now, so the logo moves here).
const LOGO_SRC = "https://customer-assets.emergentagent.com/job_launch-pad-237/artifacts/oj4581h8_Gemini_Generated_Image_sozbptsozbptsozb.png";

// 2026-11-25 — Mobile nav fix: at <=900px the top row must fit 390px
// (Teji's screenshot: "Previous Sessions" cut off at the right edge).
// The logo shows only on mobile; the streak slot, the "Health" text
// label and the "New run" button hide (streak status + New run stay
// reachable via the Menu sheet). Plain CSS in a <style> block, same
// pattern BottomTabBar uses — Tailwind has no 900px screen.
const CSS = `
.ds2-topbar-logo { display: none; }
@media (max-width: 900px) {
  .ds2-topbar-logo { display: flex; }
  .ds2-topbar-row { padding-left: 12px !important; padding-right: 12px !important; gap: 8px !important; }
  .ds2-topbar-streak { display: none !important; }
  .ds2-topbar-health-label { display: none; }
  .ds2-topbar-newrun { display: none; }
}
`;

export function TopBar({
  tab, onTabChange,
  hidden = false, onNewRun,
  // 2026-11-25 — Mobile nav fix: logo tap goes to the dashboard (the
  // rail logo's cache-clear reload is a desktop power-user behaviour
  // and stays on the rail only).
  onLogoClick = null,
  // Iter 212m-191 — NO hardcoded repo fallback: an empty breadcrumb
  // renders "No repo connected" instead of leaking a placeholder
  // repo name to users with zero connected repos.
  breadcrumb = { owner: "", repo: "", branch: "" },
  healthScore = null,
  // Iter 212m-147 — loading flag → render skeleton ring instead of nothing.
  healthScoreLoading = false,
  // Iter 212m-89 — optional slot for the ShipStreakWidget chip
  streakSlot = null,
  // Iter 330 — slot for the F12 error strip + ModePill, previously
  // rendered as `composer-status-bar` beside the input. Moved here
  // per founder screenshot request. Sits between the mode-toggle
  // pill row and the healthRing/streak block so it's visible but
  // not adjacent to "New run" (safe placement).
  statusSlot = null,
  // Iter 212m-192 — Preview/Graph tabs + "New run" hidden until a repo
  // is connected; they appear automatically once one is.
  hasRepo = true,
  // 2026-08-23 — slot for the SessionSwitcher ("Chats") dropdown,
  // placed right beside "New run" so past sessions for this project
  // are always visible/switchable, not just the most-recent one.
  historySlot = null,
  // R3 (2026-08-28) — Repo Quick-Switch. Rendered immediately after
  // the breadcrumb text (the ONE place founders already look for
  // "what am I looking at right now") — never a second picker
  // elsewhere.
  projectSwitcherSlot = null,
  // P2-A (2026-08-28) — user-facing notification bell slot.
  notificationBellSlot = null,
}) {
  // Iter 212m-93 → 212m-123 — Founder spec: TopBar hides ONLY when
  // the user starts typing in the chat composer (driven by the
  // `aurem:chat-focus` event from ChatPanel), and re-appears ONLY
  // when the cursor enters the top 20 px of the viewport. The
  // earlier scroll-based auto-hide (translateY -100% on scroll-
  // down, return on scroll-up) was surprising users mid-read and
  // has been deleted; this useEffect now wires just the two
  // approved triggers.
  const [autoHidden, setAutoHidden] = useState(false);
  useEffect(() => {
    const onMouseMove = (e) => {
      if (e.clientY <= 20) setAutoHidden(false);
    };
    const onChatFocus = () => setAutoHidden(true);
    window.addEventListener("mousemove", onMouseMove, { passive: true });
    window.addEventListener("aurem:chat-focus", onChatFocus);
    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("aurem:chat-focus", onChatFocus);
    };
  }, []);
  // Iter 212m-111 — Theme is permanently locked to NIGHT (dark). The
  // 3-state cycle (dark/light/auto) + toggle button were removed per
  // founder spec: app must run dark-only, no user-facing toggle. We
  // still dispatch `aurem:theme-changed: "dark"` on mount so any
  // legacy listener (Dashboard data-theme attribute) stays in sync.
  useEffect(() => {
    try {
      localStorage.setItem("aurem_theme", "dark");
      window.dispatchEvent(new CustomEvent("aurem:theme-changed", {
        detail: { theme: "dark" },
      }));
    } catch { /* ignore */ }
  }, []);

  const effectiveHidden = hidden || autoHidden;

  return (
    <header data-testid="ds2-topbar" className={cn(
      "sticky top-0 z-20 flex flex-col border-b border-border bg-[#0A0A0A]/95 backdrop-blur-xl overflow-hidden",
      // Iter 212m-104 — collapse layout slot (not just translate) when
      // hidden so the chat pane reclaims the space and there's no
      // black "ghost header" gap above. We drive max-height inline
      // since arbitrary Tailwind classes can race with JIT compile.
      "transition-[max-height,transform,border-color] duration-200 ease-in-out",
      effectiveHidden
        ? "-translate-y-full border-b-transparent"
        : "translate-y-0",
    )} style={{ maxHeight: effectiveHidden ? 0 : 200 }}>
      <style>{CSS}</style>
      <div className="ds2-topbar-row flex h-[48px] items-center gap-3 px-5">
        {/* 2026-11-25 — Mobile nav fix: compact brand mark, mobile only
            (<=900px, see CSS above). The desktop rail carried the logo;
            it is hidden on mobile now, so the logo lives here. */}
        {onLogoClick && (
          <button type="button" data-testid="ds2-topbar-logo"
            onClick={onLogoClick} title="AUREM — go to dashboard" aria-label="AUREM home"
            className="ds2-topbar-logo"
            style={{ border: "none", background: "transparent", cursor: "pointer", padding: 0, flexShrink: 0 }}>
            <img src={LOGO_SRC} alt="AUREM"
              style={{ width: 28, height: 28, borderRadius: "50%", border: "1px solid rgba(255,200,120,.1)", objectFit: "cover", display: "block" }} />
          </button>
        )}
        <nav className="flex min-w-0 flex-1 items-center gap-[5px] font-mono text-[11px]">
          {breadcrumb.owner || breadcrumb.repo ? (
            <>
              <span className="text-muted-foreground truncate">{breadcrumb.owner}/{breadcrumb.repo}</span>
              <ChevronRight className="size-3 shrink-0 text-border" strokeWidth={2} />
              <span className="truncate text-foreground">{breadcrumb.branch}</span>
            </>
          ) : (
            <span data-testid="ds2-breadcrumb-empty" className="truncate text-muted-foreground/50">
              No repo connected
            </span>
          )}
          {projectSwitcherSlot}
        </nav>

        {typeof healthScore === "number" ? (
          <>
            <HealthRing score={healthScore} />
            <div className="h-5 w-px bg-border" />
          </>
        ) : healthScoreLoading ? (
          <>
            <HealthRingSkeleton />
            <div className="h-5 w-px bg-border" />
          </>
        ) : null}

        {streakSlot && (
          <div className="ds2-topbar-streak" style={{ display: "flex", alignItems: "center", gap: 12 }}>
            {streakSlot}
            <div className="h-5 w-px bg-border" />
          </div>
        )}

        {historySlot}

        {notificationBellSlot}

        {hasRepo && (
          <button onClick={onNewRun} data-testid="ds2-new-run"
            className="ds2-topbar-newrun flex items-center gap-1.5 rounded-md bg-primary px-3 py-[6px] text-[12px] font-semibold text-primary-foreground transition-opacity hover:opacity-90 active:scale-95">
            <Plus className="size-3 shrink-0" strokeWidth={3} /> New run
          </button>
        )}
      </div>

      <div className="flex h-[38px] items-end px-5">
        {TABS.filter(() => hasRepo).map(({ id, label, icon: Icon }) => (
          <button key={id} onClick={() => onTabChange(id)}
            data-testid={`ds2-tab-${id.toLowerCase()}`}
            className={cn("relative flex items-center gap-1.5 px-3 pb-[8px] text-[12px] font-medium transition-colors",
              tab === id ? "text-foreground" : "text-muted-foreground hover:text-foreground")}>
            <Icon className={cn("size-[13px] shrink-0", tab === id && "text-primary")} strokeWidth={2} />
            {label}
            {tab === id && <span className="absolute bottom-0 left-2 right-2 h-[2px] rounded-full bg-primary" />}
          </button>
        ))}
        {/* Iter 330 — F12 + ModePill slot moved from the header top
            row (which was already crowded: mode-toggle + health +
            streak + new-run) into this tabs row, right-aligned.
            Empty space here is otherwise unused, so this is the
            safe "not crowding anything else" location per founder
            correction on the previous placement attempt. */}
        {statusSlot && (
          <div
            className="ml-auto flex items-end pb-[6px] pr-1"
            data-testid="topbar-status-slot-wrap"
          >
            {statusSlot}
          </div>
        )}
      </div>
    </header>
  );
}
