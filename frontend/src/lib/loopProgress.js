/**
 * loopProgress.js — percent for the ChatPanel fix-loop progress bar,
 * derived from the loop phase. Extracted 2026-12-24 after /dashboard
 * crashed to the route error boundary with
 * `ReferenceError: progressPct is not defined`: ChatPanel rendered a
 * bare `progressPct` that was never declared, so LOOP mode + any
 * active loop phase took down the whole dashboard. Deriving the
 * percent from `loopPhase` (the state that already exists) removes
 * the undefined variable instead of adding parallel state to sync.
 */
const PHASE_PCT = {
  planning: 20,
  plan_pending: 20,
  awaiting_confirmation: 20,
  paused_for_user: 20,
  executing: 50,
  self_healing: 50,
  verifying: 75,
  scanning: 75,
  security: 75,
  shipping: 90,
  ship: 90,
  done: 100,
};

export function loopProgressPct(phase) {
  return PHASE_PCT[phase] ?? 0;
}
