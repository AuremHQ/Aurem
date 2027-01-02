/**
 * MessageBubble.jsx — Single chat message renderer.
 *
 * Owns:
 *   • Bubble layout (user / assistant), avatar, glass styling
 *   • Streaming cursor / activity / elapsed seconds
 *   • Inline HTML iframe preview (when assistant content has a fenced HTML block)
 *   • Hover-only action row (Copy / 👍 / 👎)
 *   • Maxx-mode footer chip
 *   • Ship-via-CTO dialog (ShipDialog) + auto-handoff progress (TaskProgressCard)
 *   • Watchdog status panel (WatchdogPanel)
 *
 * Iter 62: extracted from ChatPanel.jsx as part of the P1 split.
 */
import React, { useState, useEffect, useRef, useCallback } from "react";
import { hasVerifiedReview } from "../utils/interactionState";
import { InteractionStatus } from "./InteractionStatus";
import {
  User, Bot, Loader2, ShieldCheck, AlertTriangle, RefreshCw,
  Copy as CopyIcon, Check, ThumbsUp, ThumbsDown, Zap, X,
} from "lucide-react";
import { api } from "../lib/api";
import { toast } from "./Toast";
import { copyText } from "../lib/copyText";
import ShipDialog from "./ShipDialog";
import FileDiffPeek from "./FileDiffPeek";
import TaskProgressCard from "./TaskProgressCard";
import TaskLiveTape from "./TaskLiveTape";
import TaskManagementPanel, { hasChecklist } from "./TaskManagementPanel";
import ScopeConfirmCard from "./ScopeConfirmCard";import RenderedMessage from "./RenderedMessage";
import EditedFileBubble from "./EditedFileBubble";
import PaletteNudgeBubble from "./PaletteNudgeBubble";
import LoopProgressBubble, { isLoopProgressContent } from "./LoopProgressBubble"; // Iter 331
import CollapsibleReply from "./CollapsibleReply"; // Iter 339d/339m
import MermaidBlock from "./MermaidBlock";       // Iter 212m-61 /diagram
import PatRequiredCTA from "./PatRequiredCTA";
import SystemSignalBanner from "./SystemSignalBanner";
import UnlockProCTA, { shouldShowUnlockProCTA } from "./UnlockProCTA";
import StepCards from "./StepCards";   // Iter 212m-19 — live step cards
import RollbackConfirmModal from "./RollbackConfirmModal";
import SaveToGitHubModal from "./SaveToGitHubModal";
import { sanitizeApiErrorDetail } from "../lib/cleanErr";
import ReaAnalysisCard from "./ReaAnalysisCard";
import ThinkingLoader from "./ThinkingLoader";
import { brandProvider } from "../lib/providerLabel";
import { useFriendlyStatusPhrase } from "../hooks/useFriendlyStatusPhrase";
import { trackShipRenderFailed } from "../lib/analytics";
import { sanitizeErrorMessage } from "../lib/sanitizeError";
import { ROLLBACK_SLOW_MS, ROLLBACK_SLOW_TEXT } from "../lib/rollbackOutcome";

// ---- Round-2 PR (P0-1, K1 ship-button fallback) ---------------------------
// Detects the case extractHandoffBrief() rejects a fence (or finds none)
// while the assistant's prose still described a ship/approve action —
// see detectShipCtaFallback usage below. Exported for direct unit
// testing (same convention as stripHandoffFenceForDisplay).
const SHIP_FENCE_MARKER = /```aurem-handoff/i;
// 2026-10-25 bug fix — the previous pattern's `ship (it|this|the)`
// alternative had no word boundaries, so "ship the" matched as a
// literal substring prefix of "ship them"/"ship these" and "ship it"
// matched inside "relationship it". That false-positived on every
// Mode E audit/scan reply (backend/services/mode_e_auditor.py's own
// footer ends "...and I'll ship them via Mode C."), which has no
// fence and no button by design. Narrowed to the one unambiguous
// no-fence signal — the assistant explicitly claiming a clickable
// button exists ("click the ... button") — since vaguer phrasing
// ("ship it", "approve the fix" on its own) describes a future/
// descriptive action, not a current UI claim, and is exactly the
// kind of loose-prose match that produced this bug.
const SHIP_CTA_MENTION = /\bclick\b[^.]{0,40}\b(?:ship|approve)\b[^.]{0,20}\bbutton\b/i;


/**
 * Body for POST /cto/tasks/submit. `cost_ack` is sent ONLY when the customer
 * pressed "Haan" on the Kharcha card (shipTarget.cost_ack === true); any other
 * value (truthy strings, 1, undefined) never acknowledges the cost gate.
 */
export function buildShipSubmitPayload({ projectId, task, context, maxx, shipTarget }) {
  return {
    project_id: projectId,
    task,
    files: [],
    context,
    maxx_mode: !!maxx,
    repo: shipTarget.repo,
    branch: shipTarget.branch,
    create_branch: shipTarget.create_branch,
    base_branch: shipTarget.base_branch,
    ...(shipTarget.cost_ack === true ? { cost_ack: true } : {}),
  };
}
export function detectShipCtaFallback(content) {
  if (typeof content !== "string" || !content) {
    return { shouldFallback: false, hasFence: false };
  }
  const hasFence = SHIP_FENCE_MARKER.test(content);
  const mentionsCta = SHIP_CTA_MENTION.test(content);
  // 2026-09-08 — root-cause fix for the recurring "Approve button
  // didn't load" false-positive banner (live-reproduced: prompt
  // "clean up the code ... and ship it" on a file that was already
  // clean → model correctly concluded there was nothing to fix, but
  // still emitted the ```aurem-handoff fence with no mutation verb
  // inside it — a benign "no-op" conclusion, not a failed ship
  // attempt). A fence with NO mutation verb was never going to
  // become a real Approve button (extractHandoffBrief's own gate 5
  // rejects it too) — so it shouldn't be reported as a UI failure.
  // Only a fence that LOOKS like a genuine mutation attempt (has a
  // mutation verb) but still got rejected by a later, stricter gate
  // (fabricated citation, missing path, too long, etc.) is a real
  // "should have shipped but couldn't" case worth the error banner.
  const fenceMatch = content.match(/```aurem-handoff\s*\n([\s\S]*?)```/i);
  const fenceIsNonActionable = !!fenceMatch && !MUTATION_VERBS.test(fenceMatch[1]);
  const realHasFence = hasFence && !fenceIsNonActionable;
  return { shouldFallback: realHasFence || mentionsCta, hasFence: realHasFence };
}

// ---- Helpers (only used here) ----------------------------------------------

// Pull out HTML content from assistant message — either a ```html fence,
// a raw <html>…</html> blob, or a <!doctype html>…</html> doc. Returned
// markup is injected via iframe srcDoc with sandbox="allow-scripts".
function extractInlineHTML(text) {
  if (!text || typeof text !== "string") return null;
  const m1 = text.match(/```html\n([\s\S]*?)```/i);
  if (m1) return m1[1];
  const m2 = text.match(/<html[\s\S]*<\/html>/i);
  if (m2) return m2[0];
  const m3 = text.match(/<!doctype html[\s\S]*<\/html>/i);
  if (m3) return m3[0];
  return null;
}

// Detect a ```aurem-handoff fenced block — emitted by AUREM in HANDOFF MODE.
//
// Iter 84 + 85 tightening (defense-in-depth with the orchestrator prompt):
// the fence is ONLY for actionable code mutation work. We've seen the
// model leak it for follow-up reading instructions, permission-asking
// questions, vague advice without file paths, and most importantly
// fabricated citations (paths copied from semantic_search_repo that the
// model never actually opened). Each gate below targets a specific
// failure mode observed in production.
//
// Gates (in order, short-circuiting):
//   1. Length: 40 ≤ chars ≤ 1500. ≤ 12 non-empty lines.
//   2. Any '?' anywhere → reject.
//   3. Permission-asking phrases → reject.
//   4. Every non-empty line is a read-only verb / passive lookup → reject.
//   5. At least one mutation verb tied to file work (sharp list of 27).
//   6. At least one file-path token (slash + known extension).
//   7. Iter 85 — every file-path token in the fence MUST appear in the
//      `verifiedPaths` set provided by the backend (paths actually
//      `read_repo_file`'d this turn). Citations the model fabricated
//      from a semantic_search hit but never opened are rejected.
const MAX_BRIEF_CHARS = 1500;
const MAX_BRIEF_LINES = 12;

// Mutation verbs — sharp list of 27. Excludes soft verbs the model
// abuses in non-mutation senses (build / update / handle / expose /
// validate / render / configure / set up), AND excludes verbs that
// are usually conversational rather than file-changing
// (import / export / mount / swap / extract).
// 2026-08-28 · P0 hotfix — added revert/rollback/undo/restore so this
// stays in sync with the backend persona's mutation-verb whitelist
// (services/orchestrator.py AUREM_CTO_PERSONA). Without these, a
// backend-emitted revert fence gets rejected here and the Approve
// button never renders (the exact P0 symptom this was meant to fix).
export const MUTATION_VERBS = new RegExp(
  "\\b(create|add|fix|write|edit|rewrite|refactor|replace|implement" +
    "|scaffold|wire|install|patch|delete|remove|migrate|generate" +
    "|integrate|ship|introduce|inject|deprecate|rename|move|append" +
    "|prepend|register|revert|rollback|undo|restore)\\b",
  "i",
);

// Lines whose ACTION is read-only. Catches active read verbs AND
// passive lookups ("is located at", "can be found in", "appears to
// live at", "may reference"). Anchored to line start after optional
// list bullet / number so a mid-sentence "the bug is located at line 80
// of auth.py" inside a real ship brief is NOT mis-rejected.
const READ_ONLY_LINE = new RegExp(
  "^\\s*[-*•]?\\s*\\d*[.)]?\\s*" +
    "(read|inspect|check|review|examine|see how|see if|look at" +
    "|look into|take a look|have a look|glance at|investigate|verify" +
    "|confirm|explore|browse|find|search|locate|identify|understand" +
    "|may (be|reference|include|contain)" +
    "|might (be|reference|include|contain)" +
    "|could (be|include|contain)" +
    "|appears to|seems to" +
    "|is (located|defined|found|present) (in|at)" +
    "|can be found|lives (in|at))\\b",
  "i",
);

// Permission-asking phrases ORA leaks instead of just doing the work.
const PERMISSION_PHRASES = new RegExp(
  "\\b(would you like|should i\\b|shall i\\b|want me to|do you want" +
    "|let me know|if you'?d like|confirm if|tell me which" +
    "|which (one|file)|do you prefer|happy to (read|check|look)" +
    "|i can (read|check|look))\\b",
  "i",
);

// A real file-path token = a filename with a known extension, with
// an OPTIONAL nested-directory prefix (slash-separated).
//
// 2026-08-29 · W2-B (Overnight loop) — REAL BUG FIX. Previously this
// mandated at least one '/' in the token, so a repo-ROOT file
// (README.md, package.json, .env, Dockerfile, requirements.txt —
// every file with no directory prefix) could NEVER satisfy Gate 6,
// so extractHandoffBrief() rejected the fence and the Approve button
// never rendered for ANY fix confined to a root file. Decisive
// zero-LLM diagnostic (see /app/e2e-proof/W2-diag/) traced the
// backend end-to-end and proved it always returns real, non-empty
// content with a valid fence for this exact repro shape ("fix the
// README" — the very example used throughout this codebase's own
// test fixtures, e.g. tests/test_new_p0_2026_08_28_confirmation_
// mismatch_fix.py's FENCE_REPLY) — the bug was ALWAYS here, in the
// frontend gate, not upstream. The slash is now optional; a bare
// `README.md` still requires the real extension list below, so this
// doesn't loosen the gate against generic prose.
const FILE_PATH_TOKEN = new RegExp(
  "\\b(?:[\\w.\\-/@]+/)?[\\w\\-]+" +
    "\\.(py|pyi|js|jsx|ts|tsx|md|mdx|json|ya?ml|css|scss|sass|html?" +
    "|env|toml|sh|sql|graphql|prisma|svelte|vue|rs|go|java|kt|swift)\\b",
  "i",
);

// Pull EVERY file-path token out of the brief — used by Gate 7 to
// cross-check against `verifiedPaths`. The global flag matters here.
const FILE_PATH_TOKEN_GLOBAL = new RegExp(FILE_PATH_TOKEN.source, "gi");

function _normalisePath(p) {
  if (!p) return "";
  // Leading "./" and "/" are harmless; backend stores plain repo paths.
  return String(p).replace(/^\.?\/+/, "").trim();
}

// 2026-08-27 · P5 — the raw ```aurem-handoff fence is an internal
// agent-to-agent block: its ONLY job is to drive the Ship-via-CTO
// button above (via extractHandoffBrief). It was never meant to be
// visible prose, but nothing actually stripped it before m.content
// reached RenderedMessage, so it rendered verbatim as a fenced code
// block in the chat stream — a confirmed engine leak. Strip it for
// DISPLAY only; extractHandoffBrief still reads the untouched
// m.content so the Ship button logic is unaffected.
export function stripHandoffFenceForDisplay(content) {
  if (!content || typeof content !== "string") return content;
  const hadFence = SHIP_FENCE_MARKER.test(content);
  const stripped = content.replace(/```aurem-handoff\s*\n[\s\S]*?```/g, "").trim();
  // 2026-11-27 — the model sometimes emits one extra backtick after
  // the closing fence (a 4th backtick); the exact-match replace above
  // leaves it on screen as a stray "`". Trim one lone trailing
  // backtick, but only when a real fence was stripped, so ordinary
  // replies ending in code are untouched.
  const cleaned = hadFence ? stripped.replace(/`$/, "").trim() : stripped;
  // 2026-09-11 — real bug repro (TC-04, founder screenshot): when the
  // model's ENTIRE reply is JUST the internal aurem-handoff fence
  // (no surrounding prose at all), stripping it for display left
  // literally nothing behind — the bubble rendered with only its
  // badges/attribution line and a blank body, looking broken. The
  // Ship button below (driven by extractHandoffBrief on the
  // UNSTRIPPED m.content) still worked fine — this was purely a
  // "nothing to show in the bubble itself" display gap. If stripping
  // actually removed a real fence and left nothing behind, show a
  // short, honest one-liner instead of an empty body.
  if (hadFence && !cleaned) {
    return "Proposed a change — review it below.";
  }
  return cleaned;
}

function extractHandoffBrief(content, verifiedPaths) {
  if (!content || typeof content !== "string") return null;
  const m = content.match(/```aurem-handoff\s*\n([\s\S]*?)```/);
  if (!m) return null;
  const brief = m[1].trim();

  // Gate 1 — length / line caps.
  if (brief.length < 40) return null;
  if (brief.length > MAX_BRIEF_CHARS) return null;
  const lines = brief
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (lines.length === 0 || lines.length > MAX_BRIEF_LINES) return null;

  // Gate 2 — any question mark anywhere kills the brief.
  if (/\?/.test(brief)) return null;

  // Gate 3 — explicit permission-asking phrases.
  if (PERMISSION_PHRASES.test(brief)) return null;

  // Gate 4 — every non-empty line is read-only / passive lookup.
  const allReadOnly = lines.every((l) => READ_ONLY_LINE.test(l));
  if (allReadOnly) return null;

  // Gate 5 — at least one mutation verb tied to file work.
  if (!MUTATION_VERBS.test(brief)) return null;

  // Gate 6 — at least one concrete file-path token.
  if (!FILE_PATH_TOKEN.test(brief)) return null;

  // Gate 7 — fabricated-citation guard. Iter 85 (refined Iter 86, 212h).
  // The relaxed contract:
  //   • If `verifiedPaths` is empty/absent → skip the gate (version-skew).
  //   • Otherwise, the brief must contain AT LEAST ONE path that IS
  //     in verifiedPaths. That proves the model actually opened a
  //     real file this turn. The remaining paths may be new files
  //     the worker will CREATE (e.g. `backend/tests/test_foo.py`) —
  //     those can't be in verifiedPaths because they don't exist on
  //     disk yet. The original "ALL paths must match" rule killed
  //     this legitimate new-file-creation case.
  //   • Iter 212h — when ZERO brief paths match `verifiedPaths` BUT
  //     the brief is clearly about creating new files (looks for
  //     "new ", "create", "add" near the path tokens), let it through.
  //     This covers the "ORA just plans to add a fresh module"
  //     workflow where the model legitimately doesn't read anything
  //     because there's nothing to read yet.
  if (Array.isArray(verifiedPaths) && verifiedPaths.length > 0) {
    const seen = new Set(verifiedPaths.map(_normalisePath));
    const briefPaths = (brief.match(FILE_PATH_TOKEN_GLOBAL) || [])
      .map(_normalisePath)
      .filter(Boolean);
    if (briefPaths.length > 0) {
      const matched = briefPaths.filter((p) => seen.has(p));
      if (matched.length === 0) {
        // Iter 212h — allow the new-file-creation case before bailing.
        // We scan the brief for "new" / "create" / "add" near path
        // tokens. If the surrounding language strongly suggests every
        // path is being created (not referenced), pass the gate.
        const NEW_FILE_HINTS = /\b(new|create|created|creating|add|adding|added|write|writing|generate|generating)\b/i;
        const looksLikeAllNewFiles = NEW_FILE_HINTS.test(brief);
        if (!looksLikeAllNewFiles) {
          // Every path in the brief was fabricated → fence is junk.
          return null;
        }
        // Otherwise fall through and surface the brief — the worker
        // will create these files in the next turn.
      }
    }
  }

  return brief;
}

// Iter 212m-87 — extract file paths from a handoff brief for the
// Ship-via-CTO modal. Returns `[{ path, added }]` — `added` is a best-effort
// estimate based on the matching code block in the message, or 0 when
// we couldn't tie a code block to the path.
//
// 2026-02 — CRITICAL FIX (founder-confirmed, 3/3 reliable repro:
// "add a comment '<any text>' to package.json or a valid file"):
// a well-formed `aurem-handoff` brief is REQUIRED to contain plain-
// English instructions and NO code block ("the worker writes the
// code itself based on this brief" — that's the whole point of a
// brief, not a diff). Its prose naturally NAMES the target file
// (e.g. "In `frontend/src/index.js` add the comment...") — `FILE_RX`
// correctly matches that path token, but with NO code block to pair
// it with, `block` was always `undefined` and every path got
// returned anyway with `code: ""`. `FileDiffPeek` then diffed the
// REAL current file against that empty string and showed EVERY
// real line as deleted — a false, deterministic "destructive diff"
// on literally every correctly-formatted handoff naming an existing
// file, 100% independent of the EARLIER stray-code-block fix (which
// targets a completely different problem: a stray block appearing
// IN THE CHAT TEXT, not this hover-diff computation). There's
// nothing to preview when the worker hasn't written any code yet —
// only surface a peek chip for a path that has a REAL matched code
// block to diff against.
function extractShipFiles(content, brief) {
  if (!brief) return [];
  // 2026-12-29 ReDoS fix: the old nested-quantifier FILE_RX
  // backtracked catastrophically on a brief full of "a/a/a/…"
  // (model output is attacker-influenceable). Linear token scan +
  // extension check in code — same accepted path shapes.
  const PATH_EXTS = new Set(["jsx","tsx","yaml","toml","html","json","js","ts","py","yml","md","css","sh","env","sql","go","rs","java","kt","swift","rb","php","cs","cpp","hpp","c","h"]);
  const paths = Array.from(new Set((brief.match(/[A-Za-z0-9_./-]+/g) || [])
    .map((p) => p.replace(/[.-]+$/, ""))
    .filter((p) => {
      if (p.length >= 200) return false;
      const dot = p.lastIndexOf(".");
      return dot > 0 && PATH_EXTS.has(p.slice(dot + 1));
    })
    .slice(0, 12)));
  // 2026-02 — the generic fence regex matches ANY ```lang block,
  // including ```aurem-handoff itself (its own brief prose naturally
  // mentions the target filename, which would otherwise false-match
  // as "proposed code" for that path — the exact subtler bug this
  // fix's own first draft had). Explicitly exclude the handoff fence
  // by its language tag; only a REAL code fence counts as a preview.
  const codeBlocks = Array.from(content.matchAll(/```([\w-]*)\n([\s\S]*?)```/g))
    .filter((m) => (m[1] || "").trim().toLowerCase() !== "aurem-handoff")
    .map((m) => m[2] || "");
  return paths
    .map((p) => {
      const block = codeBlocks.find((b) =>
        b.slice(0, 200).includes(p.split("/").pop()) || b.slice(0, 200).includes(p),
      );
      if (!block) return null;   // plan-only brief, no code to preview yet
      const added = block.split("\n").filter((l) => l.trim()).length;
      return { path: p, added, removed: 0, code: block };
    })
    .filter(Boolean);
}

// ---- Sub-components --------------------------------------------------------

function ActionBtn({ testid, title, onClick, Icon, active, color }) {
  // Iter 212m-54 — feedback icons always carry their semantic color
  // on the outer border (red=dislike, green=like, yellow=copy) so
  // the affordance is obvious without hovering. Founder spec:
  // "change them in green red and yellow outers".
  const tint = color || "rgba(234,179,8,0.55)";   // default yellow for Copy
  return (
    <button
      type="button" data-testid={testid} title={title} onClick={onClick}
      style={{
        background: active ? tint.replace("0.55", "0.12") : "transparent",
        border: `1px solid ${tint}`,
        color: active ? tint : "var(--text-faint)",
        cursor: "pointer", padding: "4px 6px",
        borderRadius: 4, display: "inline-flex",
        transition: "color 120ms, border-color 120ms, background 120ms",
      }}
      onMouseEnter={(e) => {
        e.currentTarget.style.color = tint;
        e.currentTarget.style.background = tint.replace("0.55", "0.10");
      }}
      onMouseLeave={(e) => {
        if (!active) {
          e.currentTarget.style.color = "var(--text-faint)";
          e.currentTarget.style.background = "transparent";
        }
      }}
    >
      <Icon size={11} />
    </button>
  );
}

function WatchdogPanel({ idx, wd, onRegenerate }) {
  const [open, setOpen] = useState(!wd.passed);
  const score = wd.score ?? "?";
  let pill = { bg: "rgba(255,107,107,0.1)", color: "var(--danger)", border: "rgba(255,107,107,0.4)" };
  if (typeof wd.score === "number") {
    if (wd.score >= 8) pill = { bg: "rgba(109,212,161,0.1)", color: "var(--ok)", border: "rgba(109,212,161,0.4)" };
    else if (wd.score >= 7) pill = { bg: "rgba(255,197,96,0.1)", color: "var(--accent-2)", border: "rgba(255,197,96,0.4)" };
  }

  return (
    <div data-testid={`watchdog-${idx}`} style={{
      marginTop: 10,
      border: `1px solid ${pill.border}`,
      borderRadius: 4, background: pill.bg,
      padding: "10px 12px", fontSize: 12,
    }}>
      <div
        onClick={() => setOpen((v) => !v)}
        style={{
          display: "flex", alignItems: "center", gap: 8,
          cursor: "pointer", userSelect: "none",
        }}
      >
        {wd.passed
          ? <ShieldCheck size={13} style={{ color: pill.color }} />
          : <AlertTriangle size={13} style={{ color: pill.color }} />}
        <span style={{ color: pill.color, fontWeight: 600 }}>
          Watchdog · {wd.passed ? "passed" : "flagged"}
        </span>
        <span data-testid={`watchdog-score-${idx}`} style={{
          marginLeft: 4,
          padding: "2px 8px", borderRadius: 999,
          background: "rgba(0,0,0,0.25)",
          color: pill.color, fontWeight: 600,
          fontFamily: "'JetBrains Mono', monospace",
          fontSize: 10,
        }}>
          {score}/10
        </span>
        <span style={{ flex: 1 }} />
        <span style={{ color: "var(--text-faint)", fontSize: 10 }}>
          {open ? "click to hide" : "click to expand"}
        </span>
      </div>
      {open && (
        <div style={{ marginTop: 10, color: "var(--text-dim)", lineHeight: 1.6 }}>
          {wd.verdict && (
            <div style={{ marginBottom: 8, color: "var(--text)" }}>
              <em>{wd.verdict}</em>
            </div>
          )}
          {Array.isArray(wd.issues) && wd.issues.length > 0 && (
            <ul style={{ margin: 0, paddingLeft: 18, fontSize: 11 }}>
              {wd.issues.map((iss, i) => (
                <li key={i} style={{ marginBottom: 2 }}>{iss}</li>
              ))}
            </ul>
          )}
          {!wd.passed && (
            <button
              data-testid={`watchdog-regen-${idx}`}
              type="button"
              onClick={onRegenerate}
              className="btn-ghost"
              style={{ marginTop: 10, fontSize: 11, padding: "6px 10px" }}
            >
              <RefreshCw size={11} /> Regenerate
            </button>
          )}
        </div>
      )}
    </div>
  );
}

// ---- Main component --------------------------------------------------------

export default function MessageBubble({
  idx, dbTurnIndex, m, onRegenerate, onRetryFix, sessionId,
  activeProject, exhausted, onTaskCompleted,
  onOpenDeployTab, collapseDefault = false, onOpenLivePopup,
  onContinueTurn, onRetryFailedTurn, onConfirmScope, onCancelScope,
}) {
  const [copied, setCopied] = useState(false);
  const [vote, setVote] = useState(m.feedback?.vote || null);
  const [hover, setHover] = useState(false);
  const [shipState, setShipState] = useState({
    status: m.shipped_task_id ? "shipped" : "idle",  // restore from history
    taskId: m.shipped_task_id || null,
    error: null,
  });
  // 2026-09-11 — real QA repro (round 2): double-clicking "Approve
  // the fix" fast enough triggered TWO concurrent /cto/tasks/submit
  // requests ("attempt 1/3 failed", "attempt 2/3 failed" — external
  // API contention). Root cause: the existing guard at the top of
  // shipViaCTO() reads `shipState.status` from a CLOSURE snapshotted
  // at render time — React state updates are batched/async, so a
  // second click landing before the FIRST click's `setShipState({
  // status: "shipping" })` has actually committed+re-rendered still
  // sees the stale "idle" status and sails right through the guard.
  // A ref is synchronous and mutates immediately (no batching, no
  // stale-closure risk) — the bulletproof fix for this exact class
  // of double-click race. Backend-side de-dup already prevented a
  // duplicate COMMIT this time, but relying on that alone is risky
  // (extra load on the external LLM API, and a different timing
  // could still produce two real commits) — block it here instead.
  const shipInFlightRef = useRef(false);
  // Live task progress (polled while shipped task is in-flight)
  const [taskInfo, setTaskInfo] = useState(null);
  // 2026-09 audit — Rollback fire-and-forget bug. confirmRollbackShipped()
  // POSTed /rollback and showed a static "Rollback queued" toast with NO
  // follow-up: the ship-status poller above already stopped (task.status
  // reached a terminal state when the SHIP completed), so once rollback
  // was queued nothing ever re-checked rollback_status. Users saw
  // "queued" forever even though the backend (confirmed via a real prod
  // drill) can legitimately take minutes to land the revert commit.
  // rollbackPollTick increments to (re)trigger the poll effect below.
  const [rollbackPollTick, setRollbackPollTick] = useState(0);
  // 2026-08-28 · First-Experience Wave P2-B — themed confirm replaces
  // the last native window.confirm() pair in the primary "Approve the
  // fix" → rollback path (ShippedRow/OperationHistory were already
  // themed at Iter 362; ShipConfirmModal's separate rollback button
  // fixed same day).
  const [rbConfirmOpen, setRbConfirmOpen] = useState(false);

  // Iter 135 — Client-side fallback elapsed counter.
  // Backend emits `tick` SSE frames every 0.5-0.6s with the canonical
  // elapsed_s (see chat.py `_ticker` / `_maybe_ship_shortcut`). Before
  // the FIRST tick lands the bubble used to show "thinking…" with no
  // number, which made users think the system was hung. We now run a
  // local 100ms timer the moment `m.streaming` flips on. Display logic
  // uses `Math.max(local, backend)` so backend ticks remain
  // authoritative and the counter is always monotonic — never goes
  // backwards when backend updates jump ahead of local.
  const streamStartRef = useRef(null);
  const [localElapsedS, setLocalElapsedS] = useState(0);
  useEffect(() => {
    if (!m.streaming) {
      streamStartRef.current = null;
      setLocalElapsedS(0);
      return undefined;
    }
    if (streamStartRef.current === null) {
      streamStartRef.current = Date.now();
    }
    const id = setInterval(() => {
      if (streamStartRef.current !== null) {
        setLocalElapsedS((Date.now() - streamStartRef.current) / 1000);
      }
    }, 100);
    return () => clearInterval(id);
  }, [m.streaming]);

  const displayElapsedS = Math.max(
    typeof m.elapsedS === "number" ? m.elapsedS : 0,
    localElapsedS,
  );
  // 2026-08-22 — reassuring, slowly-progressing narrative used
  // instead of any raw "· Ns" ticking counter, wherever the bubble
  // has nothing concrete (steps/tokens) to show yet.
  const friendlyPhrase = useFriendlyStatusPhrase(!!m.streaming);

  // Iter 51 — when the server emits `task_handoff` mid-stream the parent
  // patches m.shipped_task_id but shipState was frozen at mount. Sync
  // when m.shipped_task_id changes so the poll loop actually fires.
  useEffect(() => {
    if (m.shipped_task_id && m.shipped_task_id !== shipState.taskId) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setShipState((s) => ({
        ...s, status: "shipped", taskId: m.shipped_task_id, error: null,
      }));
    }
  }, [m.shipped_task_id, shipState.taskId]);

  // Poll the CTO task while it's in progress, until done/failed
  // Iter 151 — Production logs showed runaway polling: 50+ GETs to
  // /cto/tasks/{id} in seconds across 4 stuck task IDs. Root causes:
  //   (a) TERMINAL set was too narrow — `error`, `blocked`, `rejected`,
  //       `cancelled` never stopped the loop;
  //   (b) the API call itself swallowed errors silently, so a 4xx/5xx
  //       just re-fired tick() every 2s forever;
  //   (c) no maximum-attempt safety cap.
  // We now (i) recognise all known terminal states, (ii) stop on any
  // hard error from the API, (iii) hard-cap at 30 minutes (900 polls).
  useEffect(() => {
    const tid = shipState.taskId;
    if (!tid) return;
    let cancelled = false;
    let attempts = 0;
    const MAX_ATTEMPTS = 900;          // 900 * 2s = 30 minutes
    const TERMINAL = new Set([
      "done", "failed", "error", "blocked", "rejected",
      "cancelled", "canceled", "completed", "timed_out",
    ]);
    async function tick() {
      if (cancelled) return;
      attempts += 1;
      if (attempts > MAX_ATTEMPTS) {
        // Give up — task is either stuck or backend is unreachable.
        // Either way, stop hammering the API.
        return;
      }
      try {
        const r = await api.get(`/cto/tasks/${tid}`);
        const t = r.data?.task || null;
        if (cancelled) return;
        if (!t) {
          // Task not found — terminal. Stop polling.
          return;
        }
        setTaskInfo(t);
        if (!TERMINAL.has(t.status)) {
          setTimeout(tick, 2000);
        } else {
          // Iter 53 — fire the post-commit wrap-up once. Parent dedupes
          // via a ref + the backend endpoint is itself idempotent, so a
          // second fire is harmless if the effect re-runs.
          if (onTaskCompleted) onTaskCompleted(tid);
        }
      } catch (err) {
        // 4xx → permission / missing task; 5xx → backend down. Either
        // way, hammering the same endpoint won't help. Stop.
        const code = err?.response?.status;
        if (code && code >= 400 && code < 500) {
          // Hard stop — task is inaccessible to us. No retry.
          return;
        }
        // 5xx or network — back off and try once more, then give up.
        if (attempts < 3) {
          setTimeout(tick, 5000);
        }
      }
    }
    tick();
    return () => { cancelled = true; };
  }, [shipState.taskId, onTaskCompleted]);

  // 2026-09 audit fix — poll rollback_status until it reaches a
  // terminal state, then surface a real toast (success or failure)
  // instead of leaving the user with a static "Rollback queued" that
  // never updates. Bounded at 10 minutes (200 * 3s) — the real prod
  // drill that surfaced this bug observed a ~5-6 minute revert lag,
  // so this leaves margin above the worst case actually measured.
  useEffect(() => {
    if (!rollbackPollTick) return;
    const tid = shipState.taskId;
    if (!tid) return;
    let cancelled = false;
    let attempts = 0;
    const MAX_ATTEMPTS = 200; // 200 * 3s = 10 minutes
    const started = Date.now();
    let warned = false;
    const warnIfSlow = () => {
      if (warned || Date.now() - started < ROLLBACK_SLOW_MS) return;
      warned = true;
      toast({ message: ROLLBACK_SLOW_TEXT, kind: "error" });
    };
    async function tick() {
      if (cancelled) return;
      attempts += 1;
      try {
        const r = await api.get(`/cto/tasks/${tid}`);
        const t = r.data?.task || null;
        if (cancelled || !t) return;
        setTaskInfo(t);
        if (t.rollback_status === "done") {
          toast({ message: "Rollback complete — commit reverted on GitHub", kind: "success" });
          return;
        }
        if (t.rollback_status === "failed") {
          toast({
            message: sanitizeErrorMessage(t.rollback_error, "Rollback failed — manual check needed"),
            kind: "error",
          });
          return;
        }
        warnIfSlow();
        if (attempts < MAX_ATTEMPTS) setTimeout(tick, 3000);
      } catch {
        warnIfSlow();
        if (attempts < MAX_ATTEMPTS) setTimeout(tick, 5000);
      }
    }
    tick();
    return () => { cancelled = true; };
  }, [rollbackPollTick, shipState.taskId]);

  async function rollbackShipped() {
    const tid = shipState.taskId;
    if (!tid) return;
    setRbConfirmOpen(true);
  }

  // 2026-09-11 — same double-click race class as shipInFlightRef
  // above, applied to the OTHER critical action (Rollback) for
  // consistency/defense-in-depth per the founder's own stated
  // principle: any critical action button needs a synchronous
  // in-flight guard, not just a state-based `disabled` prop.
  const rollbackInFlightRef = useRef(false);

  async function confirmRollbackShipped() {
    setRbConfirmOpen(false);
    const tid = shipState.taskId;
    if (!tid) return;
    if (rollbackInFlightRef.current) return;
    rollbackInFlightRef.current = true;
    try {
      await api.post(`/cto/tasks/${tid}/rollback`, { confirm: "ROLLBACK" });
      toast({ message: "Rollback queued — this can take a few minutes, we'll update you here", kind: "info" });
      setRollbackPollTick((n) => n + 1);
    } catch (e) {
      toast({
        message: sanitizeErrorMessage(e, "Rollback failed to start"),
        kind: "error",
      });
    } finally {
      rollbackInFlightRef.current = false;
    }
  }

  async function copyMessage() {
    if (!m.content) return;
    if (await copyText(m.content)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    }
  }

  async function sendVote(v) {
    if (!sessionId) return;
    const next = vote === v ? null : v; // toggle off if same
    setVote(next);
    if (!next) return;
    try {
      await api.post("/chat/feedback", {
        session_id: sessionId, turn_index: idx, vote: next,
      });
      toast({
        message: next === "up" ? "Thanks — noted 👍" : "Got it — we'll do better",
        kind: "info", duration: 1800,
      });
    } catch {
      /* ignore */
    }
  }

  const showActions = m.role === "assistant" && !m.streaming && m.provider !== "system" && !m.error;
  // Iter 339m — founder: EVERY message (user input + assistant reply)
  // collapses to a one-line preview except the LAST one — regardless
  // of length. Streaming / error bubbles stay expanded.
  const collapsedReply = collapseDefault && !m.streaming && !m.error
    && m.role === "assistant" && !isLoopProgressContent(m.content);
  const collapsedUserMsg = collapseDefault && m.role === "user"
    && typeof m.content === "string" && m.content.length > 0;
  const hideScopeBadge = collapsedReply || m.provider === "loop";
  const showUserCopy = m.role === "user" && !!m.content;
  // Detect ```aurem-handoff fence → render one-click Ship via CTO button
  // Iter 89: once a turn has been shipped (m.shipped_task_id present
  // from /chat/history), suppress the handoff brief entirely so the
  // Ship button can NEVER come back. The raw `​```aurem-handoff` fence
  // stays in m.content (we don't mutate past messages) so
  // extractHandoffBrief / extractShipFiles below can still read it —
  // but as of 2026-08-27 (P5) it's stripped at DISPLAY time via
  // stripHandoffFenceForDisplay() before reaching RenderedMessage, so
  // it never renders as visible fenced text (confirmed engine leak).
  //
  // This is the user-reported fix: previously the button reappeared
  // after refresh / re-login because extractHandoffBrief ran against
  // the raw content and didn't know the turn had already shipped.
  // 2026-10-25 — a Mode E (audit/scan) reply can echo scanned repo
  // content verbatim (finding descriptions, file snippets). Without
  // this gate, an attacker-controlled file containing a well-formed
  // ```aurem-handoff fence could get quoted into the report and
  // fabricate a REAL, clickable Approve button out of a scan result
  // — a prompt-injection path, not merely the cosmetic fallback-
  // banner bug this gate was first added for below.
  const isAuditMessage = m.provider === "mode-e-auditor" || m.mode === "E";
  const handoffBrief = showActions && !m.shipped_task_id && !m.ship_cancelled && !isAuditMessage
    ? extractHandoffBrief(m.content, m.verifiedPaths)
    : null;
  const canShip = !!(handoffBrief && activeProject?.project_id && !exhausted);

  // Round-2 PR (P0-1, K1) — extractHandoffBrief() legitimately returns
  // null both when there is no fence at all AND when a fence was
  // attempted but rejected by one of its 7 sanity gates. Either way,
  // ShipDialog silently renders nothing (ShipDialog.jsx:37). If the
  // assistant's prose actually described a ship/approve action, that
  // silent null reads as a broken app to the user. Detect that case
  // and render an explicit fallback instead — NEVER a silent null.
  //
  // 2026-08-28 · First-Experience Wave B7 — false-positive fix.
  // SHIP_CTA_MENTION matches generic prose like "...plan a change,
  // and ship it to GitHub..." when ORA is just DESCRIBING its own
  // capability (e.g. answering "what can you do before I connect a
  // repo?"), not proposing a real action. A ship/approve/revert can
  // never actually happen with no project connected, so the warning
  // is nonsensical there — gate on activeProject to match the same
  // precondition `canShip` already requires for a real ship.
  // 2026-10-25 — Mode E (audit/scan) replies never carry a real ship
  // fence by design (worker.py's _mode_d_e marks them with
  // provider: "mode-e-auditor" / mode: "E"), and their report footer
  // routinely describes what Mode C ship WILL do next ("I'll ship
  // them via Mode C."). That description is not a render failure, so
  // skip the check entirely for these messages rather than relying
  // only on the regex to never collide with future audit copy.
  const shipCtaCheck = (m.role === "assistant" && showActions
      && !m.shipped_task_id && !handoffBrief && !!activeProject?.project_id
      && !isAuditMessage)
    ? detectShipCtaFallback(m.content)
    : { shouldFallback: false, hasFence: false };
  const shipCtaFallback = shipCtaCheck.shouldFallback;
  const loggedShipFallbackRef = useRef(false);
  useEffect(() => {
    if (shipCtaFallback && !loggedShipFallbackRef.current) {
      loggedShipFallbackRef.current = true;
      trackShipRenderFailed({
        message_id: m.id || m.message_id || `turn-${idx}`,
        model: m.provider || m.model || "unknown",
        has_fence: shipCtaCheck.hasFence,
      });
    }
  }, [shipCtaFallback, shipCtaCheck.hasFence]);

  // Part B (2026-10) — "Save to GitHub" modal. Founder-reported
  // 2026-10-21 incident: "Approve the fix" pushed straight to the
  // base branch with no choice, no warning. Approve now OPENS this
  // modal instead of submitting directly — the real
  // /cto/tasks/submit POST only happens from `doSubmitShipTarget`
  // below, called by the modal's own "Save to GitHub" button, never
  // before the user explicitly confirms a repo+branch there.
  const [showSaveModal, setShowSaveModal] = useState(false);
  // 2026-10-24 — founder report: typing a branch name in this modal
  // kept losing focus after each word, forcing a re-click. Root cause:
  // `useModalA11y` (used by SaveToGitHubModal) re-runs its "move focus
  // into the modal" effect whenever its `onClose` prop changes
  // identity — and an inline `() => setShowSaveModal(false)` below got
  // a BRAND NEW function on every MessageBubble re-render (e.g. the
  // ~5s ship-phase countdown poll in ChatPanel.jsx), re-stealing focus
  // to the modal's first focusable element every time. `setShowSaveModal`
  // itself is already stable (React guarantees this for useState
  // setters), so an empty dep array is correct here.
  const handleSaveModalCancel = useCallback(() => setShowSaveModal(false), []);

  function openSaveToGithubModal() {
    if (!canShip || shipState.status === "shipping" || shipState.status === "shipped") return;
    // Iter 212m-87 — replaced window.confirm() with the v0 Ship via CTO
    // modal. Files + Vanguard status now render inline in a dark overlay.
    const files = extractShipFiles(m.content, handoffBrief);
    setShowSaveModal(true);
  }

  async function doSubmitShipTarget(shipTarget) {
    if (shipInFlightRef.current) {
      throw new Error("A save is already in progress.");
    }
    shipInFlightRef.current = true;
    setShipState({ status: "shipping", taskId: null, error: null });
    try {
      const r = await api.post("/cto/tasks/submit", buildShipSubmitPayload({
        projectId: activeProject.project_id,
        task: handoffBrief,
        context: `from chat session ${sessionId}, turn ${idx}`,
        maxx: !!m.maxxMode,
        shipTarget,
      }));
      // 2026-08-25 — ambiguity-gate: backend declined to create a
      // task because the brief was too vague to act on safely. Not a
      // save failure — resolve normally so the modal closes quietly
      // instead of showing a red error state for this.
      if (r.data?.needs_clarification) {
        setShipState({ status: "idle", taskId: null, error: null });
        toast({ message: r.data.message || "Please be more specific.", kind: "info" });
        return { needs_clarification: true };
      }
      const taskId = r.data?.task_id || null;
      setShipState({ status: "shipped", taskId, error: null });
      if (taskId) {
        try {
          window.dispatchEvent(new CustomEvent("ora-task-handoff", {
            detail: {
              task_id: taskId,
              project_id: activeProject?.project_id || "",
              source: "ship_via_cto_click",
            },
          }));
        } catch { /* CustomEvent unsupported */ }
      }
      if (taskId && sessionId) {
        try {
          await api.post("/chat/turn/shipped", {
            session_id: sessionId,
            turn_index: typeof dbTurnIndex === "number" ? dbTurnIndex : idx,
            task_id: taskId,
          });
        } catch { /* non-fatal */ }
      }
      toast({
        message: taskId ? `Task queued — ${taskId}` : "Task queued",
        kind: "success", duration: 3000,
      });
      // Iter 212m-88 — task_id feeds the inline TaskProgressCard/
      // TaskLiveTape (rendered by ShipDialog once shipState is
      // "shipped") for post-push polling + rollback affordance.
      return { task_id: taskId };
    } catch (e) {
      // 2026-10-27 — CRITICAL fix (live-reproduced page crash). The
      // backend's GitHub-failure detail is now a structured
      // `{code,message,retryable}` OBJECT (services/github_errors.py),
      // not always a string. `e?.response?.data?.detail || e?.message`
      // put that raw object straight into shipState.error, and
      // ShipApproveCard renders `{error || label}` directly as a React
      // child — "Objects are not valid as a React child" threw and the
      // route error boundary replaced the ENTIRE chat page. Also never
      // fall back to `e?.message` (e.g. axios's own "Request failed
      // with status code 502") — same infra-leak class the modal's own
      // sanitizer already guards against; reuse it here so both
      // surfaces agree.
      const msg = sanitizeApiErrorDetail(e, "Submit failed");
      setShipState({ status: "error", taskId: null, error: msg });
      // Re-throw (with the ORIGINAL error, not just `msg`) so the
      // modal's own catch can read e?.response?.data?.detail itself —
      // never a toast-only failure the modal can't see.
      throw e;
    } finally {
      // Reset so a genuine retry after a real failure isn't blocked
      // forever — only a double-click WITHIN one in-flight submit is
      // guarded against.
      shipInFlightRef.current = false;
    }
  }

  return (
    <div
      data-testid={`chat-msg-${m.role}-${idx}`}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        display: "flex", gap: 12, alignItems: "flex-start",
        flexDirection: m.role === "user" ? "row-reverse" : "row",
      }}
    >
      <div style={{
        width: 28, height: 28, borderRadius: 4,
        background: m.role === "user" ? "var(--accent-soft)" : "var(--panel-2)",
        border: "1px solid var(--border)",
        display: "flex", alignItems: "center", justifyContent: "center",
        color: m.role === "user" ? "var(--accent-2)" : "var(--text-dim)",
        flexShrink: 0,
      }}>
        {m.role === "user" ? <User size={14} /> : <Bot size={14} />}
      </div>
      <div style={{ maxWidth: m.role === "user" ? "70%" : "80%", position: "relative" }}>
        <div
          className={
            "glass-bubble " +
            (m.role === "user" ? "glass-bubble-user" : "glass-bubble-assistant")
          }
          style={{
            padding: "12px 16px",
            fontSize: 16, lineHeight: 1.65,
            color: m.error ? "var(--danger)" : "var(--text)",
            whiteSpace: "pre-wrap", wordBreak: "break-word",
          }}
        >
          {/* Floating copy button for USER bubbles — appears on hover only.
              2026-10 · redesign — icon swaps to a checkmark (not just a
              color/title change) so "copied" is unmistakable at a glance. */}
          {showUserCopy && (
            <button
              data-testid={`copy-user-${idx}`}
              onClick={copyMessage}
              title={copied ? "Copied!" : "Copy"}
              aria-label="Copy message"
              style={{
                position: "absolute",
                top: 6, left: 6,             // bubble is right-aligned for user, so left edge is "outside-inner"
                width: 24, height: 24,
                display: "inline-flex",
                alignItems: "center", justifyContent: "center",
                background: copied ? "rgba(34,197,94,0.14)" : "var(--panel-2)",
                border: `1px solid ${copied ? "rgba(34,197,94,0.5)" : "var(--border)"}`,
                borderRadius: 4,
                color: copied ? "var(--ok)" : "var(--text-dim)",
                cursor: "pointer",
                opacity: hover || copied ? 1 : 0,
                transition: "opacity 0.15s ease, background 0.15s ease, border-color 0.15s ease",
                pointerEvents: hover ? "auto" : "none",
                padding: 0,
              }}
            >
              {copied ? <Check size={12} /> : <CopyIcon size={12} />}
            </button>
          )}
          {/* Iter 148 — Monaco-powered code rendering for fenced blocks.
              User-typed messages don't get parsed (preserves raw text);
              assistant replies get full syntax highlighting + copy. */}
          {m.role === "assistant" ? (
            /* Iter 331 — loop-progress transcripts (live AND persisted
               history) collapse to a one-line summary; expand on click. */
            isLoopProgressContent(m.content) ? (
              <LoopProgressBubble text={m.content} streaming={!!m.streaming}>
                <RenderedMessage text={stripHandoffFenceForDisplay(m.content)} />
              </LoopProgressBubble>
            ) : collapsedReply ? (
              /* Iter 339d — older long replies collapse to a one-line
                 preview; click to expand / collapse. */
              <CollapsibleReply text={m.content}>
                <RenderedMessage text={stripHandoffFenceForDisplay(m.content)} />
              </CollapsibleReply>
            ) : (
              <RenderedMessage text={stripHandoffFenceForDisplay(m.content)} />
            )
          ) : collapsedUserMsg ? (
            /* Iter 339m — user inputs collapse to one line too. */
            <CollapsibleReply text={m.content}>
              {m.content}
            </CollapsibleReply>
          ) : (
            m.content
          )}
          {/* 2026-09-11 — real QA repro (TC-C): a failed send used to
              leave the user bubble looking exactly like a normal,
              delivered message. Now it's clearly marked so the user
              never wonders "did that actually go through?". */}
          {m.role === "user" && m.sendFailed && (
            <div
              data-testid={`send-failed-indicator-${idx}`}
              style={{
                marginTop: 6, fontSize: 12, color: "var(--danger)",
                display: "flex", alignItems: "center", gap: 4,
                justifyContent: "flex-end",
              }}
            >
              <AlertTriangle size={12} />
              Not delivered
            </div>
          )}
          {/* Iter 212m-61 — Mermaid diagram payload from /diagram. */}
          {m.role === "assistant" && m.diagram?.code && (
            <MermaidBlock
              code={m.diagram.code}
              title={m.diagram.title}
            />
          )}
          {/* Iter 388g — Inline diff-view bubbles. Attached to the
              shipped assistant message by ChatPanel's LiveTaskPopup
              `onDone` handler once the worker persists unified-diff
              hunks. Personal-Track users never see this — backend
              strips `edited_files` from /cto/tasks/{id} for that
              track before the popup can attach it here. */}
          {m.role === "assistant" && !m.streaming
            && Array.isArray(m.edited_files) && m.edited_files.length > 0 && (
            <div data-testid="ora-edited-files-list" style={{ marginTop: 10 }}>
              {m.edited_files.map((f, i) => (
                <EditedFileBubble key={`${i}-${f.path}`} file={f} />
              ))}
            </div>
          )}
          {/* Item 2 (2026-08-31) — contrast-guard palette nudges made
              this turn, shown inline as before/after swatches so the
              owner SEES a design fix, not just "done" in prose. */}
          {m.role === "assistant" && !m.streaming
            && Array.isArray(m.paletteNudges) && m.paletteNudges.length > 0 && (
            <div data-testid="palette-nudges-list" style={{ marginTop: 10 }}>
              {m.paletteNudges.map((n, i) => (
                <PaletteNudgeBubble key={i} nudge={n} />
              ))}
            </div>
          )}
          {/* 2026-08-22 — removed the persisted post-completion step
              trail (📖 Reading repo… ✍️ Writing files… ✅ Done). User
              feedback: this duplicated what the live LiveTaskPopup
              floating card (ChatPanel.jsx) already showed in real
              time while the turn was running, so keeping it baked
              into the final bubble was pure noise. The live-streaming
              step cards above (m.streaming && !m.content block) are
              unaffected — this only removed the AFTER-the-fact copy. */}
          {/* Iter 212m-59 — Blinking cursor at the tail of a streaming
              assistant message.  Makes the perceived speed match
              Cursor: the moment a single token lands the user sees a
              live `▎` that pulses, so even a 30-second reply feels
              alive.  Only renders while streaming AND there's content
              to anchor to (pre-content state already shows the
              thinking progress bar above). */}
          {m.role === "assistant" && m.streaming && m.content && (
            <span
              data-testid="streaming-cursor"
              aria-hidden="true"
              style={{
                display: "inline-block",
                width: 7, marginLeft: 1,
                color: "var(--accent-2, #e8a020)",
                /* Steady, no blink: hard on/off flicker read as a line
                   appearing/disappearing (user video 2026-12-30). */
              }}
            >▎</span>
          )}
          {/* Multi-file checklist parsed from ORA's message + DB-backed plan (pairs with Gap 3 + structural multi-file contract). */}
          {m.role === "assistant" && (hasChecklist(m.content) || m.shipped_task_id) && (
            <TaskManagementPanel text={m.content} taskId={m.shipped_task_id} />
          )}
          {/* Trust & Verification round — Enhancement 5. This turn
              stopped BEFORE any tool call to ask for scope
              confirmation — see routers/chat/worker.py's
              `_scope_confirmation_gate`. */}
          {m.role === "assistant" && m.awaitingScopeConfirmation && (
            <ScopeConfirmCard
              proposalId={m.scopeConfirmationProposalId}
              prompt={m.scopeConfirmationPrompt}
              disabled={!!m.streaming}
              executionReceipt={m.scopeExecution}
              onConfirm={onConfirmScope}
              onCancel={onCancelScope}
            />
          )}
          {/* Iter 206 — Inline "Add PAT" CTA when ORA hits a GitHub 401
              and asks the user for a Personal Access Token. Surfaces a
              one-click button that opens the per-project PAT setup
              modal so the user doesn't have to hunt for Project
              Settings. */}
          {m.role === "assistant" && !m.streaming && (
            <PatRequiredCTA text={m.content} />
          )}
          {/* Iter 209 — typed `system_signal` banners (Core 3).
              Backend's ToolExecutor emits structured signals when a
              tool fails; we render them here so the LLM never has to
              describe the error itself. */}
          {m.role === "assistant" && !m.streaming && (
            <SystemSignalBanner signals={m.system_signals} />
          )}
          {/* 2026-09-08 — Turn-Completion Contract. A turn may only
              end in SUCCESS / EXPLICIT FAILURE / EXPLICIT PARTIAL —
              never silent idle. This renders the two non-success
              states with their real, working recovery action
              (never text-only). Root fix for: "scan the whole repo
              and list every file" ending on "Let me grab the
              remaining directories..." with no list ever delivered
              and no error/continue shown. */}
          {m.role === "assistant" && !m.streaming && m.turnState === "partial" && m.continueAvailable && (
            <div
              data-testid="turn-partial-banner"
              style={{
                marginTop: 10, display: "flex", alignItems: "center",
                gap: 10, padding: "8px 12px", borderRadius: 6,
                border: "1px solid rgba(232,160,32,0.28)",
                background: "rgba(232,160,32,0.06)",
              }}
            >
              <span style={{ fontSize: 12, color: "var(--text-dim)" }}>
                {m.failureMode === "budget_exhausted"
                  ? "I ran out of steps before finishing — this is not a complete answer."
                  : m.failureMode === "output_truncated"
                  ? "This reply was cut off before the end — press Continue to get the rest."
                  : "I paused partway through — that was my next planned step, not a finished result."}
              </span>
              <button
                type="button"
                data-testid="turn-continue-btn"
                onClick={() => onContinueTurn?.()}
                style={{
                  marginLeft: "auto", flexShrink: 0,
                  fontSize: 12, fontWeight: 600, padding: "5px 12px",
                  borderRadius: 999, cursor: "pointer",
                  border: "1px solid rgba(232,160,32,0.55)",
                  background: "rgba(232,160,32,0.12)",
                  color: "#e8a020",
                }}
              >
                Continue
              </button>
            </div>
          )}
          {m.role === "assistant" && !m.streaming && m.turnState === "error" && (
            <div
              data-testid="turn-failure-banner"
              style={{
                marginTop: 10, display: "flex", alignItems: "center",
                gap: 10, padding: "8px 12px", borderRadius: 6,
                border: "1px solid rgba(239,68,68,0.3)",
                background: "rgba(239,68,68,0.06)",
              }}
            >
              <span style={{ fontSize: 12, color: "rgba(239,68,68,0.9)" }}>
                This failed{m.turnError ? ` — ${m.turnError}` : ""}.
                {m.failureMode === "provider_filtered"
                  ? " Try editing your message and resending."
                  : m.failureMode === "provider_rate_or_5xx"
                  ? " The provider was busy — safe to retry now."
                  : " Safe to retry."}
              </span>
              {m.failureMode !== "provider_filtered" && (
                <button
                  type="button"
                  data-testid="turn-retry-btn"
                  onClick={() => onRetryFailedTurn?.()}
                  style={{
                    marginLeft: "auto", flexShrink: 0,
                    fontSize: 12, fontWeight: 600, padding: "5px 12px",
                    borderRadius: 999, cursor: "pointer",
                    border: "1px solid rgba(239,68,68,0.5)",
                    background: "rgba(239,68,68,0.1)",
                    color: "rgba(239,68,68,0.95)",
                  }}
                >
                  Retry
                </button>
              )}
            </div>
          )}
          {/* 2026-09-08 — Turn-Completion Contract, Section 5: a turn
              cut short by a genuine mid-stream client drop is
              persisted with `interrupted: true` instead of being
              silently discarded (see stream.py's token-emission
              try/finally). On reload, render it as what it is —
              never as if it were a normal complete answer. */}
          {m.role === "assistant" && !m.streaming && m.interrupted && (
            <div
              data-testid="turn-interrupted-badge"
              style={{
                marginTop: 10, display: "flex", alignItems: "center",
                gap: 10, padding: "8px 12px", borderRadius: 6,
                border: "1px solid var(--border)",
                background: "var(--bg-elev)",
              }}
            >
              <span style={{ fontSize: 12, color: "var(--text-dim)" }}>
                ⚠ Connection dropped partway through this reply — showing what was received.
              </span>
              <button
                type="button"
                data-testid="turn-interrupted-retry-btn"
                onClick={() => onRetryFix?.()}
                style={{
                  marginLeft: "auto", flexShrink: 0,
                  fontSize: 12, fontWeight: 600, padding: "5px 12px",
                  borderRadius: 999, cursor: "pointer",
                  border: "1px solid var(--border)",
                  background: "transparent",
                  color: "var(--text-dim)",
                }}
              >
                Retry
              </button>
            </div>
          )}
          {/* Inline HTML preview directly inside the bubble (separate from side PreviewPanel) */}
          {m.role === "assistant" && !m.streaming && (() => {
            const html = extractInlineHTML(m.content);
            return html ? (
              <iframe
                data-testid={`inline-html-${idx}`}
                srcDoc={html}
                sandbox="allow-scripts"
                title="inline-preview"
                style={{
                  display: "block",
                  width: "100%",
                  height: 360,
                  marginTop: 12,
                  border: "1px solid var(--border)",
                  borderRadius: 4,
                  background: "white",
                }}
              />
            ) : null;
          })()}
          {m.streaming && !m.content && (
            <div data-testid="chat-thinking-wrap" style={{
              display: "inline-flex", flexDirection: "column",
              gap: 6, minWidth: 220,
            }}>
              {/* Iter 212m-59 — 3-dot typing indicator, the first
                  thing the user sees the instant they hit Send.
                  Renders only while step cards haven't taken over.
                  Uses ORA's brand orange (#e8a020) so it reads as
                  "ORA is thinking" without a single token of copy. */}
              {(!Array.isArray(m.steps) || m.steps.length === 0) && (
                <div
                  data-testid="typing-indicator"
                  aria-label="ORA is thinking"
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 5,
                    padding: "4px 2px",
                  }}
                >
                  {[0, 1, 2].map((i) => (
                    <span
                      key={i}
                      style={{
                        width: 6, height: 6, borderRadius: "50%",
                        background: "#e8a020",
                        animation: `ora-typing-bounce 1.05s ease-in-out ${i * 0.16}s infinite`,
                      }}
                    />
                  ))}
                </div>
              )}
              {/* Iter 212m-19 — Live step cards.
                  When the orchestrator (Iter 212m-18) is firing SSE
                  step events, `m.steps` is populated. Render the
                  stack of ✅/⏳ cards INSTEAD of the legacy generic
                  "thinking…" line so the user sees ORA's plan
                  executing in real time. The progress bar above
                  still drives the overall % so we don't lose that
                  signal. */}
              {Array.isArray(m.steps) && m.steps.length > 0 && (
                <StepCards steps={m.steps} streaming={!!m.streaming} />
              )}
              {/* Iter 136/141 — Top-of-bubble progress line.
                 Iter 141 replaces the asymptotic time-based dummy
                 with REAL milestone progress driven by SSE events:
                 meta=15%, mode=25%, thinking activity=30-50%,
                 first token=55%, tokens stream toward 95%, done=100%.
                 We fall back to the time curve ONLY if `progressPct`
                 isn't set yet (very first ~50ms before the meta
                 frame lands) so the bar never sits at 0. */}
              {(() => {
                const real = typeof m.progressPct === "number" ? m.progressPct : null;
                const t = displayElapsedS;
                const fallback = Math.min(15, (1 - Math.exp(-t / 2)) * 15);
                const pctRaw = real !== null ? real : fallback;
                const pct = Math.max(0, Math.min(100, pctRaw)) / 100;
                // Yellow (255,197,96) → Green (109,212,161)
                const r = Math.round(255 + (109 - 255) * pct);
                const g = Math.round(197 + (212 - 197) * pct);
                const b = Math.round(96 + (161 - 96) * pct);
                const colour = `rgb(${r}, ${g}, ${b})`;
                return (
                  <div
                    data-testid="chat-thinking-progress"
                    aria-label={`generating reply — ${Math.round(pct * 100)}%`}
                    style={{
                      width: "100%",
                      height: 3,
                      background: "rgba(255,255,255,0.06)",
                      borderRadius: 999,
                      overflow: "hidden",
                    }}
                  >
                    <div
                      style={{
                        width: `${pct * 100}%`,
                        height: "100%",
                        background: colour,
                        boxShadow: `0 0 6px ${colour}`,
                        transition: "width 350ms cubic-bezier(0.25, 0.46, 0.45, 0.94), background-color 350ms linear, box-shadow 350ms linear",
                      }}
                    />
                  </div>
                );
              })()}
              <span data-testid="chat-thinking" style={{
                display: Array.isArray(m.steps) && m.steps.length > 0
                  ? "none"   // Iter 212m-19 — step cards subsume this
                  : "inline-flex",
                alignItems: "center", gap: 8,
                color: "var(--text-faint)", fontStyle: "italic", fontSize: 13,
                fontFamily: "'JetBrains Mono', monospace",
              }}>
                <ThinkingLoader size={16} />
                {/* 2026-08-22 — dropped the raw "· 205.0s" ticking
                    counter and the literal "Retrying…"/"Reconnecting…"
                    labels (both make the system visibly look slow).
                    Now a reassuring narrative phrase that slowly
                    progresses instead — the smooth colour progress
                    bar above still carries the real % signal. */}
                <span>{friendlyPhrase}</span>
              </span>
              {/* 2026-09-08 — Turn-Completion Contract stream-idle
                  notice. Production repro: "waited 48s and only got 1
                  tool call through" was reported as a silent wait —
                  the tick-driven friendlyPhrase above already updates
                  every ~0.6s, but never escalated its TONE. Once the
                  backend's STREAM_SLOW_NOTICE_S threshold trips (see
                  stream.py), this shows explicitly rather than
                  leaving the user to guess whether anything is
                  actually still happening. */}
              {m.slowNotice && (
                <span
                  data-testid="stream-slow-notice"
                  style={{
                    fontSize: 11, color: "#e8a020",
                    fontFamily: "'JetBrains Mono', monospace",
                  }}
                >
                  This is running slower than usual…
                </span>
              )}
              {/* Iter 149 — Live tool invocation chips. Surfaces the
                  raw tool-call activity from the orchestrator (e.g.
                  "read_repo_file ✓", "search_repo …") so the user knows
                  EXACTLY what AUREM is touching while it streams.
                  Hidden when no tools have been called this turn. */}
              {Array.isArray(m.invocations) && m.invocations.length > 0 && (
                <div
                  data-testid="chat-invocations"
                  style={{
                    marginTop: 8,
                    display: "flex", flexWrap: "wrap", gap: 6,
                  }}
                >
                  {m.invocations.slice(-6).map((inv, i) => {
                    const name = inv.tool || inv.name || "tool";
                    const done = inv.status === "ok" || inv.ok === true || inv.completed;
                    const failed = inv.status === "error" || inv.ok === false;
                    return (
                      <span
                        key={i}
                        data-testid={`chat-invocation-${i}`}
                        title={inv.summary || inv.detail || name}
                        style={{
                          padding: "2px 8px",
                          fontSize: 10,
                          fontFamily: "'JetBrains Mono', monospace",
                          letterSpacing: "0.04em",
                          borderRadius: 999,
                          border: "1px solid " + (
                            failed ? "rgba(255,107,107,0.4)"
                              : done ? "rgba(109,212,161,0.3)"
                              : "var(--border)"
                          ),
                          background: failed ? "rgba(255,107,107,0.06)"
                            : done ? "rgba(109,212,161,0.06)"
                            : "rgba(255,255,255,0.03)",
                          color: failed ? "var(--danger)"
                            : done ? "var(--ok)"
                            : "var(--text-faint)",
                        }}
                      >
                        {failed ? "✗ " : done ? "✓ " : "▸ "}
                        {name}
                      </span>
                    );
                  })}
                </div>
              )}
            </div>
          )}
          {/* Duplicate chat-cursor removed 2026-12-30: it blinked at
              0.9s against streaming-cursor at 1.05s, so one/two orange
              bars flickered in and out of phase for every user. */}
          {m.provider && m.provider !== "system" && !m.streaming && m.maxxMode && (
            <div style={{
              marginTop: 8, fontSize: 10,
              fontFamily: "'JetBrains Mono', monospace",
              color: "var(--text-faint)", letterSpacing: "0.1em",
              display: "inline-flex", alignItems: "center", gap: 6,
            }}>
              <Zap size={10} style={{ color: "var(--accent-2)" }} /> maxx
            </div>
          )}
          {/* 2026-09-28 MASTER TASK Part A1 — removed the "agent chip"
              that showed "Claude wrote" / "DeepSeek wrote · Claude
              reviewed" directly to the user. This was Iter 161's
              writer/reviewer badge; it's exactly the model/provider
              leak the founder's Batch 2 privacy audit flagged.
              "double-checked by a second reviewer" (below) already
              tells the user what matters without naming the model. */}
          {!m.streaming && <InteractionStatus interaction={m.interaction} index={idx} />}
          {!m.streaming && m.content && (m.interaction?.version === 1 ? hasVerifiedReview(m.interaction) :
            (m.council || m.provider === "mode-b-council")) && (
            <div data-testid={`council-badge-${idx}`} style={{
              marginTop: 8, fontSize: 10,
              fontFamily: "'JetBrains Mono', monospace",
              color: "var(--accent-2)", letterSpacing: "0.1em",
              display: "inline-flex", alignItems: "center", gap: 6,
              padding: "2px 8px",
              border: "1px solid var(--accent-2)",
              borderRadius: 999,
              opacity: 0.85,
            }}>
              · double-checked by a second reviewer
            </div>
          )}
          {/* Iter 212m-171 — Scope Badge.  Shows the user which repo /
              branch this reply is scoped to, plus which council +
              model produced it.  Data flows from the SSE response:
              m.repo_owner / m.repo_name / m.branch (set by the
              orchestrator's bin_ctx echo) + m.council + m.provider. */}
          {!m.streaming && m.role === "assistant" && !hideScopeBadge &&
           m.provider !== "system" && (m.repo_owner || m.provider) && (
            <div data-testid={`scope-badge-${idx}`} style={{
              marginTop: 8, fontSize: 10,
              fontFamily: "'JetBrains Mono', monospace",
              color: "var(--text-faint)",
              display: "inline-flex", alignItems: "center", gap: 8,
              flexWrap: "wrap",
            }}>
              {m.repo_owner && m.repo_name && (
                <span style={{ color: "var(--accent-2)" }}>
                  ↳ {m.repo_owner}/{m.repo_name}
                  {m.branch && m.branch !== "main"
                    ? <span style={{ color: "var(--text-faint)" }}>@{m.branch}</span>
                    : null}
                </span>
              )}
              {/* 2026-08-28 · First-Experience Wave P2-D — dropped the
                  raw internal "Council A/B" letter (jargon with no
                  meaning to the user); the "double-checked by a
                  second reviewer" badge above already communicates
                  this. Provider name alone is informative, not
                  jargon. */}
              {m.provider && (
                <span>via {brandProvider(m.provider)}</span>
              )}
            </div>
          )}
        </div>

        {/* Action row for assistant bubbles — copy / 👍 / 👎 — visible on hover */}
        {showActions && (
          <div data-testid={`msg-actions-${idx}`} style={{
            display: "flex", gap: 4, marginTop: 6,
            paddingLeft: 4,
            opacity: hover ? 1 : 0,
            transition: "opacity 0.15s ease",
            pointerEvents: hover ? "auto" : "none",
          }}>
            <ActionBtn testid={`copy-${idx}`} title={copied ? "Copied!" : "Copy"} onClick={copyMessage} Icon={copied ? Check : CopyIcon} active={copied} color="rgba(234,179,8,0.55)" />
            <ActionBtn testid={`thumbs-up-${idx}`} title="Good reply" onClick={() => sendVote("up")} Icon={ThumbsUp} active={vote === "up"} color="rgba(109,212,161,0.55)" />
            <ActionBtn testid={`thumbs-down-${idx}`} title="Bad reply — we'll refine" onClick={() => sendVote("down")} Icon={ThumbsDown} active={vote === "down"} color="rgba(255,107,107,0.55)" />
          </div>
        )}

        {/* Iter 212m-91 — Cursor-like file-diff peek chips. Renders one
            small chip per file referenced in the handoff brief; hover
            fetches current GitHub content + side-by-side diff vs the
            proposed code block in this reply. */}
        {m.role === "assistant" && handoffBrief && activeProject?.project_id && (() => {
          const peekFiles = extractShipFiles(m.content, handoffBrief);
          if (peekFiles.length === 0) return null;
          return (
            <div data-testid={`file-peek-row-${idx}`} style={{
              display: "flex", flexWrap: "wrap", gap: 0,
              marginTop: 8, paddingLeft: 2,
            }}>
              {peekFiles.slice(0, 8).map((f) => (
                <FileDiffPeek
                  key={f.path}
                  path={f.path}
                  projectId={activeProject.project_id}
                  proposedCode={f.code}
                />
              ))}
            </div>
          );
        })()}

        {/* Ship via CTO row — only when an aurem-handoff brief is present */}
        {shipCtaFallback && (
          <div
            data-testid={`ship-cta-fallback-${idx}`}
            role="alert"
            style={{
              display: "flex", alignItems: "center", gap: 8,
              marginTop: 10, marginLeft: 4,
              padding: "8px 12px", fontSize: 11.5, color: "#fda4af",
              background: "rgba(239,68,68,0.08)",
              border: "1px solid rgba(239,68,68,0.25)",
              borderRadius: 8,
              flexWrap: "wrap",
            }}
          >
            <AlertTriangle size={13} strokeWidth={2.5} />
            {/* 2026-08-28 · NEW P0 Task 1d — "please ask me again" used
                to be a dead end: a text-only instruction with no
                button ("no instruction that leads nowhere" per
                founder). Now paired with a REAL, working, one-click
                retry (`onRetryFix` → resends the same last message
                via `send()`'s promptOverride) instead of asking the
                user to retype anything. */}
            <span>The approve button didn&apos;t load for that fix —</span>
            <button
              type="button"
              data-testid={`ship-cta-fallback-retry-${idx}`}
              onClick={() => onRetryFix?.()}
              style={{
                display: "inline-flex", alignItems: "center", gap: 4,
                padding: "3px 10px", fontSize: 11.5, fontWeight: 600,
                color: "#fef2f2", background: "rgba(239,68,68,0.55)",
                border: "1px solid rgba(239,68,68,0.7)",
                borderRadius: 999, cursor: "pointer",
              }}
            >
              <RefreshCw size={11} strokeWidth={2.5} />
              Retry this fix
            </button>
          </div>
        )}
        {/* 2026-09-12 — Bug 2 fix (critical-diff cancel bug). The user
            explicitly rejected this pending fix in a later message
            (or on a prior visit before refresh) — show that plainly
            instead of letting the Approve button silently vanish,
            which would read as a broken app. */}
        {m.role === "assistant" && m.ship_cancelled && !m.shipped_task_id && (
          <div
            data-testid={`ship-cancelled-note-${idx}`}
            style={{
              display: "inline-flex", alignItems: "center", gap: 6,
              margin: "8px 0 2px 4px", padding: "5px 11px",
              fontSize: 11.5, fontWeight: 600,
              color: "var(--text-dim)",
              background: "rgba(148,163,184,0.08)",
              border: "1px solid rgba(148,163,184,0.25)",
              borderRadius: 999,
            }}
            title="You cancelled this fix — nothing was applied to your repo."
          >
            <X size={12} strokeWidth={2.5} />
            Cancelled — this fix was not applied
          </div>
        )}
        <ShipDialog
          idx={idx}
          msg={m}
          handoffBrief={handoffBrief}
          canShip={canShip}
          exhausted={exhausted}
          shipState={shipState}
          taskInfo={taskInfo}
          activeProject={activeProject}
          onShip={openSaveToGithubModal}
          onRollback={rollbackShipped}
          onOpenDeployTab={onOpenDeployTab}
          onOpenLivePopup={onOpenLivePopup}
        />

        {/* 2026-10 — admin-only "/reverse-engineer <url>" chat skill
            (github.com/morluto/rea). Server-side gating already
            happened before this message existed (ChatPanel only
            calls /admin/rea/analyze for an admin/founder); this is
            purely the result card. */}
        {m.role === "assistant" && m.kind === "rea_job" && m.reaJobId && (
          <ReaAnalysisCard jobId={m.reaJobId} url={m.reaUrl} />
        )}

        {/* Iter 51 — Auto-handoff (Mode D→C, etc.) progress card.
            When the server fires `task_handoff` with no aurem-handoff
            fence, render TaskProgressCard inline so the user sees live
            worker progress in the same chat bubble. */}
        {m.role === "assistant"
          && m.shipped_task_id
          && !handoffBrief
          && !m.streaming && (
          <div data-testid={`auto-handoff-row-${idx}`} style={{
            marginTop: 10, paddingLeft: 4,
          }}>
            <TaskLiveTape
              taskId={shipState.taskId || m.shipped_task_id}
            />
            <TaskProgressCard
              taskId={shipState.taskId || m.shipped_task_id}
              task={taskInfo}
              project={activeProject}
              onRollback={rollbackShipped}
              onOpenLivePopup={onOpenLivePopup}
            />
          </div>
        )}

        {/* Iter 119 — Web citation chips (Tavily / Firecrawl / fetch_url).
            Shows the user where ORA actually fetched external info from.
            One-click verifiable; no chip means no web read this turn. */}
        {m.role === "assistant"
          && !m.streaming
          && Array.isArray(m.webSources)
          && m.webSources.length > 0 && (
          <div data-testid={`citation-chips-${idx}`} style={{
            marginTop: 10, display: "flex", flexWrap: "wrap", gap: 6,
            alignItems: "center", paddingLeft: 4,
          }}>
            <span style={{
              fontSize: 10, color: "var(--text-faint)",
              letterSpacing: ".06em", textTransform: "uppercase",
              marginRight: 4,
            }}>
              Web sources
            </span>
            {m.webSources.map((src, ci) => {
              let domain = "";
              try { domain = new URL(src.url).hostname.replace(/^www\./, ""); }
              catch { domain = src.url; }
              return (
                <a
                  key={ci}
                  data-testid={`citation-chip-${idx}-${ci}`}
                  href={src.url}
                  target="_blank"
                  rel="noopener noreferrer nofollow"
                  title={src.title || src.url}
                  style={{
                    display: "inline-flex", alignItems: "center", gap: 4,
                    padding: "3px 8px",
                    background: "var(--panel-2)",
                    border: "1px solid var(--border)",
                    borderRadius: 999,
                    fontSize: 11, lineHeight: 1.4,
                    color: "var(--text-dim)",
                    textDecoration: "none",
                    fontFamily: "ui-monospace, Menlo, monospace",
                    transition: "border-color .12s, color .12s",
                  }}
                  onMouseEnter={(e) => {
                    e.currentTarget.style.borderColor = "var(--accent)";
                    e.currentTarget.style.color = "var(--text)";
                  }}
                  onMouseLeave={(e) => {
                    e.currentTarget.style.borderColor = "var(--border)";
                    e.currentTarget.style.color = "var(--text-dim)";
                  }}
                >
                  <span style={{ fontSize: 10 }}>🌐</span>
                  <span>{domain}</span>
                </a>
              );
            })}
          </div>
        )}

        {/* 2026-09 · D2 — "Unlock Pro →" CTA on upgrade-offer /
            fix-quota-exceeded bubbles, or any reply carrying a real
            checkout_url. */}
        {shouldShowUnlockProCTA(m) && !m.streaming && (
          <UnlockProCTA m={m} idx={idx} />
        )}

        {/* Watchdog pending */}
        {m.role === "assistant" && m.watchdogPending && (
          <div data-testid={`watchdog-pending-${idx}`} style={{
            marginTop: 8, fontSize: 11,
            color: "var(--text-faint)",
            display: "flex", alignItems: "center", gap: 6,
          }}>
            <Loader2 size={11} style={{ animation: "spin 1s linear infinite" }} />
            Watchdog reviewing…
          </div>
        )}

        {/* Watchdog result */}
        {m.role === "assistant" && m.watchdog && m.watchdog.ok &&
          (m.interaction?.version !== 1 || hasVerifiedReview(m.interaction)) && (
          <WatchdogPanel idx={idx} wd={m.watchdog} onRegenerate={onRegenerate} />
        )}
        {m.role === "assistant" && m.watchdog && !m.watchdog.ok && (
          <div data-testid={`watchdog-error-${idx}`} style={{
            marginTop: 8, fontSize: 11, color: "var(--text-faint)",
            fontStyle: "italic",
          }}>
            {/* 2026-09-28 MASTER TASK Part A1 — was printing
                m.watchdog.error verbatim, which can carry a raw
                internal exception string (provider name, HTTP body,
                key-name) straight from the LLM layer. Second-reviewer
                availability is the only thing a user needs to know. */}
            Second review unavailable for this reply.
          </div>
        )}
      </div>
      <RollbackConfirmModal
        open={rbConfirmOpen}
        shortLabel={shipState.taskId ? `shipped commit for this fix` : "this shipped commit"}
        onConfirm={confirmRollbackShipped}
        onCancel={() => setRbConfirmOpen(false)}
      />
      <SaveToGitHubModal
        open={showSaveModal}
        activeProject={activeProject}
        onCancel={handleSaveModalCancel}
        onConfirm={doSubmitShipTarget}
      />
    </div>
  );
}
