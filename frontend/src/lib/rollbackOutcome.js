/**
 * rollbackOutcome.js — turn a loop rollback into one visible answer.
 *
 * The live event stream can't be relied on for this: a rollback that only
 * closes a pull request finishes inside the POST and emits nothing, so the
 * UI used to sit on "Rolling back…" forever. The POST reply and the stored
 * status are the truth.
 */
import { getLoopStatus } from "./loopApi";
import { sanitizeErrorMessage } from "./sanitizeError";

export const ROLLBACK_SLOW_MS = 60_000;
export const ROLLBACK_GIVE_UP_MS = 10 * 60_000;
const POLL_MS = 3000;

export const ROLLBACK_SLOW_TEXT =
  "Rollback not confirmed after 60 seconds. It may still be running — check your code before trying again.";

function failed(detail) {
  // The reason can be server-side exception text; only show it if it is safe.
  const why = detail ? sanitizeErrorMessage({ message: String(detail) }, "") : "";
  return { kind: "failed", text: why ? `Rollback failed — ${why}` : "Rollback failed." };
}
const done = () => ({ kind: "done", text: "Rolled back. Your previous version is restored." });

/** Calls `onOutcome` with done | failed, or slow first. Returns a cancel(). */
export function watchRollback(loopId, reply, onOutcome) {
  const status = String(reply?.rollback_status || "").toLowerCase();
  if (status === "done") { onOutcome(done()); return () => {}; }
  if (status === "failed" || reply?.ok === false) {
    onOutcome(failed(reply?.detail));
    return () => {};
  }
  let stopped = false;
  let timer = null;
  let toldSlow = false;
  const started = Date.now();
  const poll = async () => {
    let doc = null;
    try { doc = await getLoopStatus(loopId); } catch { /* try again */ }
    if (stopped) return;
    const now = String(doc?.rollback_status || "").toLowerCase();
    if (now === "done") return onOutcome(done());
    if (now === "failed") return onOutcome(failed(doc?.rollback_error));
    const waited = Date.now() - started;
    if (!toldSlow && waited >= ROLLBACK_SLOW_MS) {
      toldSlow = true;
      onOutcome({ kind: "slow", text: ROLLBACK_SLOW_TEXT });
    }
    if (waited < ROLLBACK_GIVE_UP_MS) timer = setTimeout(poll, POLL_MS);
  };
  timer = setTimeout(poll, POLL_MS);
  return () => { stopped = true; clearTimeout(timer); };
}
