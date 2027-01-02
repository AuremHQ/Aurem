// ── Iter 329 · Task 2 — Ship info extractor ────────────────────────
// Walks the raw event stream newest → oldest for a terminal
// state=completed · phase=ship frame carrying `data.commit_sha` (that
// is the exact shape the loop_engine emits for a successful ship,
// verified by the modal-dispatch site that used to consume it at
// ChatPanel.jsx line ~2673 pre-Task-2). Returns null when the loop
// isn't done or wasn't a ship. Kept pure/exported so tests can lock
// in the extraction contract without mounting the full component.
export function extractShipInfo(events) {
  if (!Array.isArray(events)) return null;
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i];
    if (!ev) continue;
    const state = String(ev.state || "").toLowerCase();
    const phase = String(ev.phase || "").toLowerCase();
    const d = ev.data || {};
    if ((state === "completed" || state === "done")
        && phase === "ship"
        && d.commit_sha) {
      const fullSha = d.full_sha || d.commit_sha;
      const shortSha = String(d.commit_sha).slice(0, 7);
      return {
        commitSha:   String(d.commit_sha),
        fullSha:     String(fullSha),
        shortSha,
        htmlUrl:     d.html_url || null,
        files:       d.files_changed || [],
        commitMsg:   d.commit_message || null,
        // P2-C (2026-08-28) — present only when the ship_via_pr flag
        // landed this ship as an open PR (not yet merged/live).
        prUrl:       d.pr_url || null,
        prNumber:    d.pr_number || null,
      };
    }
  }
  return null;
}

// ── Iter 329 · Task 2 — inline Shipped row ─────────────────────────
// Renders "Shipped {sha7} · View on GitHub · Rollback" as a
// persistent line at the bottom of the feed on terminal-success.
// Replaces the dark-overlay ShipConfirmModal that previously fired
// via `aurem:open-ship-modal` on every loop-mode ship.
//
// Rollback wiring: calls the PROVEN POST /loop/{id}/rollback
// (Iter 329 Deploy 3-A · production-verified with commit 5d939a4 →
// revert ea3ebcf on 2026-07-27). Two-click safety: first click sets
// state="confirming" with a 10s auto-timeout back to idle; second
// click within the window kicks the real revert. Progress updates
// via a lightweight poll of /loop/{id}/status until
// rollback_status ∈ {done, failed}. Zero force-push semantics
// because the backend uses github_api_writer.revert_commit which
// produces a new revert commit (history preserved).
//
// Iter 329 · Fix C — confirm-click hardening (real production bug):
// Founder reported the second click never firing POST even though
// data-rollback-phase advanced to "confirming" on first click.
// Root causes:
//   (1) Bug X — parent unmounts (fixed via Fix A dropping the
//       `terminal` gate). Row now persists across parent re-renders.
//   (2) Bug Y — `useCallback` with `phase` in deps captured a stale
//       phase from an old render under React 18 concurrent
//       scheduling. Now the callback reads `phaseRef.current` (a
//       useRef mirror synced via effect) so it ALWAYS sees the
//       latest phase, regardless of when the callback was created.
//   (3) Insufficient visual feedback — bumped confirm window from
//       4s → 10s + high-contrast red-fill with white text +
//       distinct data-testid suffix so DOM inspection can prove
//       the confirming state visually landed.
// Iter 342 — ROOT FIX: the two-click arm/confirm state machine is GONE.
// Three prod incidents proved ANY multi-click flow that depends on
// React state/timers surviving between clicks is fragile here (SSE
// churn remounts the row between clicks and the browser can even eat
// the `click` event entirely when the DOM node is replaced between
// mousedown and mouseup). New contract:
//   • `pointerdown` (fires synchronously at press, BEFORE any remount
//     can swallow the click) → native window.confirm() → POST.
//   • window.confirm is a synchronous browser dialog — immune to
//     remounts, state resets, timers and re-renders by construction.
//   • Module-level in-flight registry (survives remounts) blocks
//     double-fires; a lastFire timestamp swallows the synthetic
//     `click` that follows the handled `pointerdown`.
const _rollbackInFlight = new Map();   // loopId → true while POST in flight / handed off
const _rollbackLastFire = new Map();   // loopId → ts of last handled trigger
// Iter 362 · Bug C — Cross-component signal for terminal rollback
// completion, so ShippedRow can transition its button label from
// "Rolling back — see history" to "Rolled back — view history"
// once the rollback op actually finishes on the backend.
// OperationHistory's SSE stream calls markRollbackTerminal(loopId)
// when a `rollback` op event lands with a terminal state.
const _rollbackTerminal = new Map();   // loopId → true when rollback op terminal

export function markRollbackTerminal(loopId) {
  if (!loopId) return;
  _rollbackTerminal.set(loopId, true);
}

// Exported for test-fixture reset only.
export function _resetRollbackRegistriesForTests() {
  _rollbackInFlight.clear();
  _rollbackLastFire.clear();
  _rollbackTerminal.clear();
}

export function ShippedRow({ loopId, ship, onDone, onRollbackStarted }) {
  // Iter 342 — phase is VISUALS-ONLY: idle | submitting | handed-off | failed.
  // The actual double-fire protection lives in module-level Maps that
  // survive any remount. On mount we resync visuals from the registry
  // so a remount mid-flight still shows "Rolling back…".
  const [phase, setPhase] = useState(() =>
    _rollbackInFlight.get(loopId) ? "handed-off" : "idle");
  const [error, setError] = useState(null);
  // Wave 2 (2026-09-08) — the PR status chip. Static "PR opened" never
  // updated after the ship, even once the PR was merged/closed on
  // GitHub. Poll /loop/{id}/status (already used by the rollback flow)
  // every 5s until the chip reaches a terminal state, capped at 2min —
  // same bounded-poll shape used elsewhere (background repo sync).
  const [prStatus, setPrStatus] = useState("open");
  useEffect(() => {
    if (!ship.prUrl) return undefined;
    let cancelled = false;
    let attempts = 0;
    const MAX_ATTEMPTS = 24; // 24 * 5s = 2min
    const poll = async () => {
      if (cancelled) return;
      attempts += 1;
      try {
        const data = await getLoopStatus(loopId);
        const live = data?.pr_status;
        if (!cancelled && live) setPrStatus(live);
        if (live === "merged" || live === "closed") return; // terminal, stop
      } catch (_) {
        // transient — keep polling, chip just stays at last-known state
      }
      if (!cancelled && attempts < MAX_ATTEMPTS) {
        setTimeout(poll, 5000);
      }
    };
    poll();
    return () => { cancelled = true; };
  }, [loopId, ship.prUrl]);
  // Iter 362 · Bug B — in-app themed rollback confirmation modal.
  // Replaces the previous native window.confirm() (which rendered a
  // plain-white browser dialog pinned below the address bar, broke
  // the app's dark theme, and synchronously blocked the JS thread).
  // The confirmation is now non-blocking + focus-managed + a11y
  // labelled — see RollbackConfirmModal for the shared component.
  const [confirmOpen, setConfirmOpen] = useState(false);
  // Part XIII · 1 — drift-acknowledge state. When the backend answers
  // rollback_status "drift_detected" (HTTP 200, ok: false), we do NOT
  // hand off to OperationHistory — we reopen the modal in its drift
  // variant so the user can review branch/expected/current and
  // confirm "Roll back anyway", which resends with acknowledge_drift.
  const [driftInfo, setDriftInfo] = useState(null);
  const stopWatchRef = useRef(null);
  const watch = useCallback((reply) => {
    stopWatchRef.current?.();
    stopWatchRef.current = watchRollback(loopId, reply, (outcome) => {
      _rollbackInFlight.delete(loopId);
      if (outcome.kind === "done") {
        _rollbackTerminal.set(loopId, true);
        setError(null);
        setPhase("completed");
        return;
      }
      setError(outcome.text);
      setPhase("failed");
    });
  }, [loopId]);
  // A remount mid-rollback has no POST reply left — go by the stored status.
  useEffect(() => {
    if (_rollbackInFlight.get(loopId)) watch(null);
    return () => { stopWatchRef.current?.(); };
  }, [loopId, watch]);

  // Iter 362 · Bug C — the button label used to lock at
  // "Rolling back — see history" the moment the POST succeeded and
  // never re-evaluated, so a completed rollback still read as
  // "ROLLING BACK — SEE HISTORY". Now the ShippedRow subscribes to
  // its own rollback op-history state via a small module-level
  // registry keyed by loopId. When the OperationHistory stream
  // (or a manual poll) marks the rollback op terminal, we transition
  // phase → "completed" so the label reverts to a neutral
  // "Rolled back — view history".
  useEffect(() => {
    // Poll the shared registry for terminal status. Cheap — the
    // registry is a Map with O(1) lookup; the interval only runs
    // while phase === "handed-off".
    if (phase !== "handed-off") return undefined;
    const iv = setInterval(() => {
      const terminal = _rollbackTerminal.get(loopId);
      if (terminal === true) {
        setPhase("completed");
        _rollbackInFlight.delete(loopId);
      }
    }, 500);
    return () => clearInterval(iv);
  }, [phase, loopId]);

  // Iter 342 — single trigger, fired from `pointerdown` (synchronous,
  // pre-remount) with `click` kept only as a keyboard fallback.
  // Iter 362 · Bug B — window.confirm() replaced with the themed
  // in-app RollbackConfirmModal. Trigger now just opens the modal;
  // the actual POST fires from the modal's onConfirm handler below.
  const triggerRollback = useCallback((source) => {
    const now = Date.now();
    const last = _rollbackLastFire.get(loopId) || 0;
    // Swallow the synthetic `click` that follows a handled `pointerdown`.
    if (source === "click" && now - last < 800) return;
    _rollbackLastFire.set(loopId, now);

    // eslint-disable-next-line no-console
    console.debug("[rollback] trigger", { source, loopId, sha: ship.shortSha,
      inFlight: !!_rollbackInFlight.get(loopId) });

    if (_rollbackInFlight.get(loopId)) return;
    setDriftInfo(null);
    setConfirmOpen(true);
  }, [loopId, ship.shortSha]);

  // Iter 362 · Bug B — invoked when user clicks "Rollback" inside
  // the themed confirmation modal. Part XIII · 1 — the return value
  // is now inspected: a drift response (HTTP 200, ok: false,
  // rollback_status "drift_detected") is NOT a queued rollback, so it
  // must not hand off to OperationHistory (the progress stream would
  // close immediately and the row would hang as "running"). Instead
  // the modal reopens in its drift variant and the user confirms the
  // acknowledged retry. `acknowledgeDrift=true` is passed only on
  // that second, explicit confirmation.
  const performRollback = useCallback(async (acknowledgeDrift = false) => {
    setConfirmOpen(false);
    if (_rollbackInFlight.get(loopId)) return;
    _rollbackInFlight.set(loopId, true);
    _rollbackTerminal.delete(loopId);
    setPhase("submitting");
    setError(null);
    try {
      // eslint-disable-next-line no-console
      console.debug("[rollback] POST /loop/%s/rollback firing", loopId);
      // Part XIII · 1 — default call keeps the exact old signature
      // rollbackLoop(loopId); the opts object is only passed when the
      // user actually acknowledged drift (keeps the Iter 362
      // expectation toHaveBeenCalledWith("lp-b2") green).
      const res = await (acknowledgeDrift
        ? rollbackLoop(loopId, { acknowledgeDrift: true })
        : rollbackLoop(loopId));
      // Part XIII · 1 — drift gate: backend blocked the rollback
      // (branch moved since ship). Surface the drift detail and let
      // the user acknowledge it — do NOT mark handed-off.
      if (res && res.ok === false && res.rollback_status === "drift_detected") {
        // eslint-disable-next-line no-console
        console.debug("[rollback] drift detected — awaiting user acknowledgement", res.drift);
        _rollbackInFlight.delete(loopId);
        setPhase("idle");
        setDriftInfo({
          branch:   res.drift?.branch,
          expected: res.drift?.expected,
          current:  res.drift?.current,
          detail:   res.detail,
        });
        setConfirmOpen(true);
        return;
      }
      setDriftInfo(null);
      // eslint-disable-next-line no-console
      console.debug("[rollback] POST ok — handed off to OperationHistory");
      setPhase("handed-off");
      if (typeof onRollbackStarted === "function") {
        onRollbackStarted(loopId);
      }
      watch(res);
    } catch (e) {
      // eslint-disable-next-line no-console
      console.warn("[rollback] POST failed:", e?.response?.data?.detail || e?.message);
      _rollbackInFlight.delete(loopId);
      setPhase("failed");
      setError(sanitizeErrorMessage(e, "Rollback failed"));
    }
  }, [loopId, onRollbackStarted, watch]);

  // P2-D (this round) — the button label is now derived by the shared
  // ShipApproveCard via useShipState/shipStatus.js (canonical "Rolling
  // back…" / "Rolled back" wording), not a local ternary.

  // Visibility Kit Phase A / A5 (2026-08-28) — "moment of delight" nudge.
  // Ship only fires after scan passes, so a successful ShippedRow render
  // IS "a completed scan" per spec. Shown once ever per browser (R9 —
  // thin implementation, no new backend schema for a marketing nudge).
  const [showPreferredSource] = useState(() => {
    try {
      if (localStorage.getItem("aurem_ps_shown_v1")) return false;
      localStorage.setItem("aurem_ps_shown_v1", "1");
      return true;
    } catch (_) {
      return false;
    }
  });

  return (
    <>
    <div
      data-testid={`loop-shipped-row-${ship.shortSha}`}
      data-rollback-phase={phase}
      data-canonical-ship-status={toCanonicalShipStatus(phase)}
      style={{
        display: "flex", alignItems: "center", gap: 10,
        padding: "6px 0 3px 0",
        borderTop: "1px dashed #ffffff1a",
        marginTop: 6,
      }}
    >
      <Check
        size={12}
        strokeWidth={2.5}
        style={{ color: "#22C55E", flexShrink: 0 }}
      />
      <span
        data-testid={`loop-shipped-label-${ship.shortSha}`}
        style={{ color: "#e6ebf3" }}
      >
        {ship.prUrl ? "PR opened for" : "Shipped"}{" "}
        <span style={{
          color: "#22C55E",
          fontFamily: "'JetBrains Mono', ui-monospace, monospace",
        }}>
          {ship.shortSha}
        </span>
      </span>
      {/* P2-E (2026-08-28) — mini-guide, only when this ship went via
          an open PR (ship_via_pr flag). No fake "Approve here" button —
          the app has no auto-merge path today, so the copy only
          promises what's actually true: review + merge on GitHub. */}
      {ship.prUrl && (
        <span
          data-testid={`loop-shipped-pr-guide-${ship.shortSha}`}
          title={"(1) ORA opened a Pull Request on GitHub — a proposed change, nothing is live yet. "
               + "(2) Review the diff on GitHub. "
               + "(3) Merging it there makes it live on your branch."}
          style={{ color: "#9aa0a8", cursor: "help", display: "inline-flex" }}
        >
          <Info size={12} strokeWidth={2.5} />
        </span>
      )}
      {ship.prUrl && (
        <span
          data-testid={`loop-shipped-pr-status-chip-${ship.shortSha}`}
          data-pr-status={prStatus}
          style={{
            display: "inline-flex", alignItems: "center", gap: 3,
            fontSize: 10, fontWeight: 600, padding: "1px 6px",
            borderRadius: 999, whiteSpace: "nowrap",
            color: prStatus === "merged" ? "#22C55E"
                 : prStatus === "closed" ? "#9aa0a8" : "#eab308",
            background: prStatus === "merged" ? "#22C55E22"
                      : prStatus === "closed" ? "#9aa0a822" : "#eab30822",
          }}
        >
          {prStatus === "merged" && <Check size={9} strokeWidth={3} />}
          {prStatus === "merged" ? "Merged" : prStatus === "closed" ? "Closed" : "Open"}
        </span>
      )}
      {ship.prUrl ? (
        <a
          data-testid={`loop-shipped-pr-link-${ship.shortSha}`}
          href={ship.prUrl}
          target="_blank"
          rel="noopener noreferrer"
          style={{
            color: "#9aa0a8", textDecoration: "none",
            display: "inline-flex", alignItems: "center", gap: 4,
            fontSize: 11,
          }}
        >
          <GitPullRequest size={10} strokeWidth={2.5} /> Review PR on GitHub <ExternalLink size={10} strokeWidth={2.5} />
        </a>
      ) : ship.htmlUrl && (
        <a
          data-testid={`loop-shipped-github-${ship.shortSha}`}
          href={ship.htmlUrl}
          target="_blank"
          rel="noopener noreferrer"
          style={{
            color: "#9aa0a8", textDecoration: "none",
            display: "inline-flex", alignItems: "center", gap: 4,
            fontSize: 11,
          }}
        >
          View on GitHub <ExternalLink size={10} strokeWidth={2.5} />
        </a>
      )}
      <span style={{ flex: 1 }} />
      {/* P2-D (this round) — physical merge into the shared ship
          card/hook, per founder's explicit ask to unify all 3 ship
          surfaces. Iter-342's pointerdown race-safety (fires before
          an SSE-driven remount can eat the click) is preserved via
          the dedicated onRollbackPointerDown prop; the legacy
          testid (`loop-shipped-rollback-btn-{sha}`) is preserved via
          testidOverrides so no existing selector breaks. */}
      <ShipApproveCard
        testidPrefix={`loop-shipped-${ship.shortSha}`}
        status={phase === "idle" ? "shipped" : phase}
        onRollback={(e) => { e?.stopPropagation?.(); triggerRollback("click"); }}
        onRollbackPointerDown={(e) => {
          if (e.button !== undefined && e.button !== 0) return;
          e.stopPropagation();
          triggerRollback("pointerdown");
        }}
        onRetry={(e) => { e?.stopPropagation?.(); triggerRollback("click"); }}
        testidOverrides={{
          rollback: `loop-shipped-rollback-btn-${ship.shortSha}`,
          retry:    `loop-shipped-rollback-btn-${ship.shortSha}`,
          status:   `loop-shipped-rollback-status-${ship.shortSha}`,
        }}
      />
      {phase === "failed" && error && (
        <span
          data-testid="loop-shipped-rollback-error"
          style={{ color: "#f87171", fontSize: 10 }}
          title={error}
        >
          {error}
        </span>
      )}
      {/* Iter 362 · Bug B — themed in-app rollback confirmation modal.
          Replaces the previous native window.confirm() call. */}
      <RollbackConfirmModal
        open={confirmOpen}
        shortLabel={`shipped commit ${ship.shortSha}`}
        drift={driftInfo}
        confirmLabel={driftInfo ? "Roll back anyway" : undefined}
        onConfirm={() => performRollback(!!driftInfo)}
        onCancel={() => { setDriftInfo(null); setConfirmOpen(false); }}
      />
    </div>
    {showPreferredSource && <PreferredSourceButton dark />}
    </>
  );
}

/**
 * LoopLiveFeed — Iter 309 · Live Narration rewrite
 *
 * REPLACES the old iter 275/278/288/308 LoopLiveFeed which mixed:
 *   • real event tag/message rows
 *   • dimmed heartbeat "waiting" rows (Item A — REMOVED)
 *   • 10-second gap-fallback heuristic ("usually 25-40s…", Item B — REMOVED)
 *   • 24-line per-phase empty-state placeholder switch (Item C — SIMPLIFIED)
 *
 * NEW BEHAVIOUR:
 *   • Renders one line per `data.type === "narration"` event.
 *   • Icon + text, tone-coloured, fade-in on arrival, auto-scroll to
 *     latest.
 *   • Any narration with a `correlation_id` that has NOT yet been
 *     paired by a subsequent success/warning/danger narration on the
 *     SAME correlation_id shows a live-ticking elapsed timer next to
 *     it. Timer baseline is the event's server-side `ts_epoch`
 *     (numeric), NOT client `Date.now()` at receipt — so reconnect +
 *     gap replay show TRUE server-time elapsed, not reconnect-relative
 *     wall time.
 *   • Once the paired resolving event arrives, the timer is removed
 *     and the line is locked to its final icon/tone.
 *   • Non-narration events (state-transition frames like
 *     awaiting_confirmation / completed / failed) are intentionally
 *     NOT rendered here — those already surface via LoopStepBar,
 *     LoopStatusChip, PlanApprovalCard, ShipPendingCard, and the
 *     terminal fail/complete message bubble. Zero duplication.
 *
 * ZERO MOCKS INVARIANT (founder directive):
 *   • Timer intervals are the ONLY setInterval in this file (100ms
 *     tick to advance `now`). That interval reads real `ts_epoch`
 *     values from real server events — it does NOT simulate progress
 *     independently.
 *   • Empty-state placeholder disappears the moment the first real
 *     narration event lands.
 */
import React, {
  useCallback, useEffect, useMemo, useRef, useState,
} from "react";
import {
  Check, AlertTriangle, AlertOctagon, Loader2, ExternalLink,
  ChevronDown, ChevronUp, GitPullRequest, Info,
} from "lucide-react";
import { rollbackLoop, getLoopStatus } from "../lib/loopApi";
import RollbackConfirmModal from "./RollbackConfirmModal";
import { PreferredSourceButton } from "./PreferredSourceButton";
import { sanitizeErrorMessage } from "../lib/sanitizeError";
import { toCanonicalShipStatus } from "../lib/useShipState";
import { watchRollback } from "../lib/rollbackOutcome";
import ShipApproveCard from "./ShipApproveCard";
import ThinkingLoader from "./ThinkingLoader";

// ── Tone → icon + colour ────────────────────────────────────────────
const TONE_STYLES = {
  pending: {
    color: "#FF6608",
    Icon:  Loader2,
    spin:  true,
  },
  success: {
    color: "#22C55E",
    Icon:  Check,
    spin:  false,
  },
  warning: {
    color: "#F5A524",
    Icon:  AlertTriangle,
    spin:  false,
  },
  danger: {
    color: "#EF4444",
    Icon:  AlertOctagon,
    spin:  false,
  },
};

const MAX_LINES = 60;      // Bounded ring buffer for long loops.
const TICK_MS   = 100;     // Timer refresh cadence (client-side).

// Extract narration payload if this SSE event is a narration frame.
// Returns null for non-narration events.
export function extractNarration(ev) {
  const d = ev && ev.data;
  if (!d || d.type !== "narration") return null;
  return {
    tone:            String(d.tone || "pending"),
    step:            String(d.narration_step || ""),
    text:            String(d.narration_text || ev.message || ""),
    correlationId:   String(d.correlation_id || ""),
    tsEpoch:         typeof d.ts_epoch === "number" ? d.ts_epoch : null,
    // Fallback ordering key when ts_epoch is missing (defensive —
    // should never happen with the current backend contract).
    fallbackOrderTs: ev._rxAt || Date.now(),
  };
}

// ── Iter 329 · Fix B — terminal-tone resolver ───────────────────────
// Bug (confirmed live on ship commit 1f70444): when a loop reaches a
// terminal state — COMPLETED for ship-success OR aborted/cancelled/
// expired/failed — any narration line that was still `tone=pending`
// at that moment kept spinning + the elapsed timer kept ticking (or
// worse: crossed the 60s stall threshold and lit up "(stalled)" in
// red) because the backend never emitted the correlation_id-matching
// resolver frame for that intermediate line. The founder shipped
// successfully at the top-level status but the feed still visually
// showed "Writing… (stalled)" / "Running scan… (stalled)".
//
// Root cause class: SSE gap OR backend narration omission. This is
// NOT reliably fixable by "just emit the missing frame" from the
// backend — every phase in loop_engine would need audit + the SSE
// gap window can drop late frames anyway. The correct place to fix
// is here at the RENDER layer: once the loop is terminal, we know
// with certainty that no line is legitimately still in-progress, so
// every pending line MUST be flipped to a resolved tone.
//
// Resolution rule:
//   • Loop ended in `completed`  → pending → success (green tick)
//   • Loop ended in `failed`/`error` → pending → danger (red)
//   • Everything else terminal (`aborted`/`cancelled`/`expired`/
//     `paused_for_user` that never resumed) → pending → warning
//     (amber). We do NOT know if the phase was actually done — just
//     that it will never resolve for the user's current session.
//
// Fallback: if terminal=true but no event carries a recognisable
// `state`, we conservatively resolve to `success` — the least-worst
// UI choice; the alternative is leaving a stalled spinner up forever.

const TERMINAL_TONE_BY_STATE = {
  completed: "success",
  done:      "success",
  failed:    "danger",
  error:     "danger",
  aborted:   "warning",
  cancelled: "warning",
  canceled:  "warning",
  expired:   "warning",
  paused_for_user: "warning",
};

export function resolveTerminalTone(events) {
  // Walk newest → oldest, find the first event that carries a
  // meaningful `state` field. This is the loop's terminal verdict.
  for (let i = events.length - 1; i >= 0; i--) {
    const s = events[i] && events[i].state;
    if (!s) continue;
    return TERMINAL_TONE_BY_STATE[String(s).toLowerCase()] || "success";
  }
  return "success";
}

// Iter 331 — mid-run frontier resolver (same class as
// resolvePendingOnTerminal, but for a LIVE loop). The engine is
// strictly sequential: a narration from step N proves every step < N
// finished. Any line still "pending" for an earlier step is a stale
// spinner (missed SSE resolver frame or backend omission — founder
// screenshot: "Writing tests/test_smoke.py ↻ 44s" while the loop sat
// at the SHIP gate). Pure — safe in a memo.
//
// Session 6 · Item 4 (2026-07-31) — also derive the frontier from
// the RAW event stream's `phase` field, not just from narration
// steps. Real repro: LiveFeed showed "Writing README.md (stalled) —
// 1m 41s" while the Ship panel simultaneously showed "Ready to
// ship · manual confirmation required". The loop had emitted
// `state=paused_for_user, phase=ship, data.kind=awaiting_ship` but
// no matching NARRATION frame with step=ship — so the old frontier
// logic saw only execute narrations and never advanced. The events-
// derived frontier catches this case: seeing a `phase=ship` or
// `phase=paused_for_user` frame in the raw event stream is proof
// enough that execute finished, even without a narration.
const NARRATION_STEP_ORDER = { plan: 1, execute: 2, verify: 3, scan: 4, ship: 5 };

// Phase → frontier level. Matches NARRATION_STEP_ORDER so we can take
// max() across both sources. `paused_for_user` after execute means
// the engine reached ship / awaiting-confirmation → execute is done.
const PHASE_FRONTIER = {
  plan: 1,
  execute: 2,
  verify: 3,
  scan: 4,
  ship: 5,
  paused_for_user: 5,   // ship gate = execute definitely finished
  completed: 5,
  done: 5,
};

export function resolveStalePendingByFrontier(folded, events) {
  let frontier = 0;
  for (const line of folded) {
    const o = NARRATION_STEP_ORDER[line.step] || 0;
    if (o > frontier) frontier = o;
  }
  // Session 6 · Item 4 — also honour the raw event stream's phase.
  if (Array.isArray(events)) {
    for (const ev of events) {
      if (!ev) continue;
      const p = String(ev.phase || "").toLowerCase();
      const o = PHASE_FRONTIER[p] || 0;
      if (o > frontier) frontier = o;
    }
  }
  if (!frontier) return folded;
  return folded.map((line) => {
    const o = NARRATION_STEP_ORDER[line.step] || 0;
    return (line.tone === "pending" && o && o < frontier)
      ? { ...line, tone: "success", __resolvedByFrontier: true }
      : line;
  });
}

// Transform a folded narration list. If `terminal` is true, every
// still-pending line is rewritten to `terminalTone`. Pure — safe to
// call in a memo. The `__resolvedOnTerminal` marker is exported for
// test assertions + optional visual differentiation.
export function resolvePendingOnTerminal(folded, terminal, terminalTone) {
  if (!terminal) return folded;
  const tone = terminalTone || "success";
  return folded.map((line) => (
    line.tone === "pending"
      ? { ...line, tone, __resolvedOnTerminal: true }
      : line
  ));
}

// Fold a list of narration events into an ordered, deduplicated list.
// Later events on the same correlation_id RESOLVE the earlier pending
// one (i.e., we keep exactly one entry per correlation_id — the latest
// tone/text wins, but the ORIGINAL ts_epoch is preserved so the timer
// stays anchored to the true "started at" moment for display purposes
// while the timer itself is REMOVED once tone != "pending").
export function foldNarrations(events) {
  const byCorr = new Map();       // correlationId → entry (or synthetic id)
  const ordered = [];             // display order (arrival order of the
                                  // FIRST event per correlationId)
  for (const ev of events) {
    const n = extractNarration(ev);
    if (!n) continue;
    const key = n.correlationId || `__anon_${n.text}_${n.tsEpoch}`;
    const existing = byCorr.get(key);
    if (existing) {
      // Resolving event: update tone/text, keep original ts_epoch so
      // the finished line shows how long the pending phase actually
      // took (server-elapsed at moment of resolution).
      existing.tone = n.tone;
      existing.text = n.text;
      existing.resolvedTsEpoch = n.tsEpoch;
    } else {
      const entry = { key, ...n };
      byCorr.set(key, entry);
      ordered.push(entry);
    }
  }
  // Bound length — drop oldest.
  if (ordered.length > MAX_LINES) return ordered.slice(-MAX_LINES);
  return ordered;
}

function formatElapsed(sec) {
  if (sec < 10) return sec.toFixed(1) + "s";
  if (sec < 60) return Math.floor(sec) + "s";
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}m ${s}s`;
}

// ── Per-line row ────────────────────────────────────────────────────
function NarrationLine({ line, nowEpoch }) {
  const style = TONE_STYLES[line.tone] || TONE_STYLES.pending;
  const Icon  = style.Icon;

  // Timer is shown ONLY while tone === "pending" AND we have an
  // anchor ts_epoch AND we have current time. This is the ONE piece
  // of client-side wall-clock tick — but its BASELINE is the server
  // ts_epoch, NOT the receipt time. So on SSE reconnect + gap replay,
  // the timer correctly reflects server-side elapsed, not
  // reconnect-relative time (founder Part 1.4 requirement).
  const showTimer = line.tone === "pending" && line.tsEpoch && nowEpoch;
  const elapsedSec = showTimer
    ? Math.max(0, nowEpoch - line.tsEpoch)
    : 0;

  // ── Iter 324 · Fix C — stalled-narration indicator ──────────
  // Founder screenshot: two "Writing X" narrations stayed at
  // "23s · 23s" because the SUCCESS resolve frames never landed
  // (SSE gap OR backend never emitted the correlation_id-matching
  // "wrote X" narration). Now: when a pending narration exceeds
  // STALL_THRESHOLD_S (60 s), swap the icon colour to grey/red
  // hint + append "(stalled)" so the founder sees the pipeline
  // is not "still working" — it's stuck.
  const STALL_THRESHOLD_S = 60;
  const isStalled = showTimer && elapsedSec > STALL_THRESHOLD_S;
  const iconColor = isStalled ? "#ef4444" : style.color;
  const timerColor = isStalled ? "#ef4444" : "#9aa0a8";

  return (
    <div
      data-testid={`loop-narration-line-${line.key}`}
      data-tone={line.tone}
      data-stalled={isStalled ? "true" : "false"}
      style={{
        display: "flex", alignItems: "center", gap: 8,
        padding: "3px 0", lineHeight: 1.5,
        animation: "narration-fade-in 220ms ease-out",
      }}
    >
      {style.spin && !isStalled ? (
        <ThinkingLoader size={16} aria-label="step in progress" />
      ) : (
        <Icon
          size={12}
          strokeWidth={2.5}
          style={{
            color: iconColor,
            flexShrink: 0,
            animation: "none",
          }}
        />
      )}
      <span
        data-testid={`loop-narration-text-${line.key}`}
        style={{ flex: 1, color: line.tone === "pending" ? "#c9cbcf" : "#e6ebf3" }}
      >
        {line.text}
        {isStalled && (
          <span
            data-testid={`loop-narration-stalled-${line.key}`}
            style={{ marginLeft: 6, color: "#ef4444", fontSize: 10 }}
          >
            (stalled)
          </span>
        )}
      </span>
      {showTimer && (
        <span
          data-testid={`loop-narration-timer-${line.key}`}
          style={{
            fontFamily: "'JetBrains Mono', ui-monospace, monospace",
            fontSize: 10.5,
            color: timerColor,
            minWidth: 42,
            textAlign: "right",
          }}
        >
          {formatElapsed(elapsedSec)}
        </span>
      )}
    </div>
  );
}

// ── Component ───────────────────────────────────────────────────────
export default function LoopLiveFeed({ loopId, event, terminal, phase, projectId, onRollbackStarted }) {
  // Full history of raw SSE events we've seen. `foldNarrations` will
  // dedupe by correlation_id, so we can safely keep the full stream —
  // the bound is enforced downstream.
  const [events, setEvents] = useState([]);
  const [nowEpoch, setNowEpoch] = useState(() => Date.now() / 1000);
  // Iter 342 — founder request: collapsible feed body via a chevron
  // toggle pinned at the header's right corner.
  const [collapsed, setCollapsed] = useState(false);
  // Iter 339l — rollback progress ownership moved UP to ChatPanel:
  // the single toggled Ops History panel is now the only ops surface,
  // so ShippedRow's onRollbackStarted is forwarded to the parent
  // (which opens that panel and lifts activeLoopId into it).
  const scrollerRef = useRef(null);

  // Append each real event as it arrives.
  useEffect(() => {
    if (!event) return;
    setEvents((prev) => [...prev, { ...event, _rxAt: Date.now() }]);
  }, [event]);

  // Reset the buffer when the loop_id changes (e.g., new loop
  // kicked off in the same session).
  useEffect(() => {
    setEvents([]);
  }, [loopId]);

  // Timer tick — 100ms cadence keeps the elapsed reading smooth
  // without hammering render. Stops on terminal.
  useEffect(() => {
    if (terminal) return;
    const iv = setInterval(
      () => setNowEpoch(Date.now() / 1000),
      TICK_MS,
    );
    return () => clearInterval(iv);
  }, [terminal]);

  const folded = useMemo(
    () => resolveStalePendingByFrontier(foldNarrations(events), events),
    [events],
  );
  // Iter 329 · Fix B — resolve any still-pending narration lines when
  // the loop reaches a terminal state. See resolvePendingOnTerminal
  // above for the rule table + rationale.
  const terminalTone = useMemo(() => resolveTerminalTone(events), [events]);
  const displayLines = useMemo(
    () => resolvePendingOnTerminal(folded, terminal, terminalTone),
    [folded, terminal, terminalTone],
  );
  // Iter 329 · Task 2 — extract ship info for the inline Shipped row.
  const shipInfo = useMemo(() => extractShipInfo(events), [events]);
  const hasLines = displayLines.length > 0;

  // Auto-scroll to latest whenever a new narration lands.
  const scrollToBottom = useCallback(() => {
    const el = scrollerRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, []);
  useEffect(() => { scrollToBottom(); }, [displayLines.length, scrollToBottom]);

  if (!loopId) return null;

  // Item C — refined empty-state (single phase-aware line, not the
  // old 24-line switch). Phase interpolation keeps founder-visible
  // honesty ("which phase is starting") without branching complexity.
  const emptyLine = (() => {
    const p = (phase || "").toLowerCase();
    if (!p || p === "idle") return "~ Opening event stream…";
    if (p === "awaiting_confirmation")
      return "~ Plan ready — waiting for your approval…";
    if (p === "paused_for_user")
      return "~ Paused — waiting for your input…";
    if (p === "completed" || p === "done")
      return "~ Loop completed.";
    if (p === "failed" || p === "error" || p === "aborted" || p === "expired")
      return `~ Loop ended (${p}).`;
    // Standard running phases (planning / executing / verifying /
    // scanning / shipping / self_healing) → interpolate real phase.
    return `~ Opening ${p} stream…`;
  })();

  return (
    <div
      data-testid="loop-live-feed"
      data-state={hasLines ? "populated" : "pending"}
      style={{
        background: "#0F0F10",
        border:     "1px solid #ffffff14",
        borderRadius: 8,
        padding: "10px 12px",
        margin: "8px 0",
        fontFamily: "'JetBrains Mono', ui-monospace, monospace",
        fontSize: 11.5,
        color: "#c9cbcf",
        /* Iter 339c — maxHeight removed: OperationHistory below the
           scroller has its own bounded 190px pane; a hard 220px cap
           here made its rows overflow the card and overlap the step
           bar / composer (founder's prod screenshot). The narration
           scroller keeps its own 175px cap. */
        display: "flex", flexDirection: "column",
      }}
    >
      <div style={{
        display: "flex", alignItems: "center", gap: 6,
        fontSize: 10, letterSpacing: ".08em",
        color: "#9ca3af", marginBottom: 6,
        textTransform: "uppercase",
      }}>
        <span style={{
          width: 6, height: 6, borderRadius: "50%",
          background: terminal ? "#22c55e" : "#FF6608",
          boxShadow: terminal ? "none" : "0 0 8px #FF660888",
          animation: terminal ? "none" : "loop-pulse 1.4s ease-in-out infinite",
        }} />
        Loop {String(loopId).slice(0, 8)}  ·  live feed
        <span style={{ marginLeft: "auto", display: "inline-flex", alignItems: "center", gap: 8 }}>
          {hasLines && (
            <span style={{ color: "#94a3b8" }}>
              {displayLines.length} event{displayLines.length === 1 ? "" : "s"}
            </span>
          )}
          <button
            type="button"
            data-testid="loop-live-feed-collapse-toggle"
            aria-label={collapsed ? "Expand live feed" : "Collapse live feed"}
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((v) => !v)}
            style={{
              appearance: "none", background: "transparent",
              border: "1px solid #ffffff22", borderRadius: 5,
              color: "#9ca3af", cursor: "pointer",
              display: "inline-flex", alignItems: "center",
              padding: "1px 5px",
            }}
          >
            {collapsed
              ? <ChevronDown size={12} strokeWidth={2.5} />
              : <ChevronUp size={12} strokeWidth={2.5} />}
          </button>
        </span>
      </div>

      {!collapsed && (
      <div
        ref={scrollerRef}
        data-testid="loop-live-feed-scroller"
        style={{
          flex: 1, overflowY: "auto", minHeight: 24, maxHeight: 175,
        }}
      >
        {hasLines ? displayLines.map((line) => (
          <NarrationLine
            key={line.key}
            line={line}
            nowEpoch={nowEpoch}
          />
        )) : (
          <div
            data-testid="loop-live-feed-placeholder"
            style={{ color: "#9aa0a8", fontStyle: "italic", fontSize: 11 }}
          >
            {emptyLine}
          </div>
        )}
      </div>
      )}

      {/* Iter 329 · Task 2 · Fix A — persistent inline Shipped row
          on ship completion. Gate is `shipInfo` alone (not
          `shipInfo && terminal`). Rationale: extractShipInfo
          already requires state=completed + phase=ship +
          data.commit_sha; the server-side invariant (loop_engine.py
          2823-2944) guarantees commit_sha is populated ONLY after
          a real GitHub push, so shipInfo being truthy IS the
          terminal signal. The previous dual-gate coupled ShippedRow
          to the parent's `terminal` prop which could flicker false
          on unrelated re-renders (openLoopStream reset,
          heartbeats), unmounting the row and losing internal state
          (phase="confirming", timers). That was Bug X behind the
          confirm-click never firing on production.

          Feb 2026 · Rollback-visibility bug — the row USED to live
          INSIDE the `!collapsed` scroller, so when a founder
          collapsed the feed panel (chevron toggle in the header),
          the Shipped label + Rollback button vanished with it.
          Founder report: "rollback not showing after successfully
          shipping" on production. Moved OUTSIDE the collapse gate
          so ship-success + Rollback stay visible regardless of
          panel state — the whole point of a persistent row. */}
      {shipInfo && (
        <ShippedRow
          loopId={loopId}
          ship={shipInfo}
          onRollbackStarted={onRollbackStarted}
        />
      )}

      {/* Iter 339l — OperationHistory REMOVED from inside the feed.
          The composer-toolbar Ops History toggle (ChatPanel) is now
          the single ops surface — it renders with or without an
          active loop, so the toggle can never be a dead click. */}

      <style>{`
        @keyframes loop-pulse {
          0%,100% { opacity: 1;   transform: scale(1);   }
          50%     { opacity: 0.5; transform: scale(1.2); }
        }
        @keyframes narration-fade-in {
          from { opacity: 0; transform: translateY(2px); }
          to   { opacity: 1; transform: translateY(0);   }
        }
        @keyframes narration-spin {
          to { transform: rotate(360deg); }
        }
      `}</style>
    </div>
  );
}
