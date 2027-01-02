/**
 * api.js — Single source for backend URL + auth helpers.
 *
 * 2026-11-21 — Aurem Deploy: API calls are same-origin. API_BASE is the
 * relative path "/api/aurem-dev" — no build-time backend URL is baked
 * into the bundle any more, so ONE build runs on staging and production
 * (and in the Emergent preview). Local dev keeps working: the Vite dev
 * server proxies /api to the backend (vite.config.js). The only remaining
 * build-time backend URLs are the server-side build scripts that must
 * fetch the backend while building (scripts/seo-prerender.mjs,
 * vite-plugins/aurem-prod-fixes.mjs) — those never reach the client bundle.
 */
import axios from "axios";

export const API_BASE = "/api/aurem-dev";
export const api = axios.create({
  baseURL: API_BASE,
  timeout: 60000,
});

// Attach JWT from localStorage on every request
api.interceptors.request.use((config) => {
  const token = localStorage.getItem("aurem_token");
  if (token) {
    config.headers = config.headers || {};
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Iter 212m-48 — auto-pick-up refreshed JWTs.
// The backend `/auth/me` endpoint now returns a freshly re-signed
// token on every call (TTL is 7d, but active users glide
// indefinitely while idle / leaked tokens die within the window).
// Any other endpoint that returns `{ token: "..." }` in the body is
// likewise treated as an authoritative re-issue.
//
// 2026-08-24 — Guard 22: also auto-refresh the cached `aurem_user`
// object whenever a response carries one. Root cause of a real
// customer-facing bug: `isLoopUnlockedSync()` (used to decide Loop
// Mode eligibility client-side) reads `localStorage.aurem_user` — a
// snapshot saved once at login, never live-refreshed anywhere. If a
// user's tier changed mid-session (e.g. Pro/Team unlock), the cached
// object stayed stale and Loop Mode silently never turned on until a
// manual logout/login. `/auth/me` (already called on app boot + on
// window focus) returns a fresh `user` object — this just makes sure
// that fresh copy actually reaches the cache every other reader uses,
// instead of being read once and discarded by whichever page called it.
api.interceptors.response.use((response) => {
  try {
    const t = response?.data?.token;
    if (typeof t === "string" && t.length > 20 && t.split(".").length === 3) {
      const current = localStorage.getItem("aurem_token");
      if (t !== current) localStorage.setItem("aurem_token", t);
    }
  } catch { /* never let interceptor errors break the call */ }
  try {
    const u = response?.data?.user;
    if (u && typeof u === "object" && u.user_id) {
      setUser(u);
    }
  } catch { /* never let interceptor errors break the call */ }
  return response;
}, (error) => {
  // Iter 364 · Phase 3 — surface 402 (token_limit_reached /
  // monthly_task_limit_reached / maxx_daily_cap_reached) as a
  // dedicated event the ChatPanel + TokenBanner can react to,
  // instead of letting the generic error handler show "something
  // went wrong". We do NOT swallow the rejection — callers still
  // see the raw axios error so they can decide their own UX.
  try {
    if (error?.response?.status === 402) {
      const detail = error.response.data?.detail || {};
      window.dispatchEvent(new CustomEvent("aurem:token-limit-reached", {
        detail: {
          kind:        detail.error || "token_limit_reached",
          message:     detail.message
                         || "Token limit reached — upgrade to continue.",
          upgrade_url: detail.upgrade_url || "/pricing",
        },
      }));
    }
    // 2026-02-11 · Gap Register #38 — surface mid-session 401s so a
    // revoked/expired JWT bounces the user to /login immediately
    // instead of leaving them staring at "failed" toasts until the
    // next mount catches the empty-token state. We SKIP the auth
    // endpoints themselves — a 401 there means "wrong credentials"
    // and each page renders its own inline error UX. We also skip
    // when there was no token in the first place (unauth'd public
    // page call) — logging out someone who was never logged in
    // would fire a spurious /login redirect on public routes.
    if (error?.response?.status === 401) {
      const url = String(error?.config?.url || "");
      const hadToken = !!localStorage.getItem("aurem_token");
      const isAuthEndpoint =
        url.includes("/auth/login")
        || url.includes("/auth/signup")
        || url.includes("/auth/verify")
        || url.includes("/auth/resend-verification")
        || url.includes("/auth/login/2fa-verify")
        || url.includes("/auth/google")
        || url.includes("/auth/change-password")
        || url.includes("/auth/forgot-password")
        || url.includes("/auth/reset-password");
      // 2026-09-09 — CRITICAL defense-in-depth (founder-reported:
      // "signs out automatically instead of connecting to a new
      // GitHub App"). A 401 from a GITHUB-linked endpoint can mean
      // "the user's linked GitHub OAuth/App token is stale/revoked"
      // — a third-party credential problem, NOT "your AUREM JWT is
      // dead". That distinction is now enforced server-side too
      // (routers/github_oauth.py returns 409, not 401, for a revoked
      // GitHub token) but this endpoint is excluded here as well so
      // no endpoint on this family can ever again force-logout the
      // whole browser (every open tab shares this localStorage key)
      // over a problem that has nothing to do with the AUREM session.
      const isThirdPartyTokenEndpoint =
        url.includes("/github/oauth/")
        || url.includes("/github/app/");
      if (hadToken && !isAuthEndpoint && !isThirdPartyTokenEndpoint) {
        window.dispatchEvent(new CustomEvent("aurem:session-expired", {
          detail: {
            url,
            message:
              error?.response?.data?.detail
                || "Your session expired. Please sign in again.",
          },
        }));
      }
    }
  } catch { /* interceptor must never itself throw */ }
  return Promise.reject(error);
});

// Health check (no /aurem-dev prefix — it's on /api/health)
export const healthApi = axios.create({
  baseURL: "/api",
  timeout: 10000,
});

// Iter 170 — Request dedup cache for `GET /cto/tasks/{id}`.
//
// MessageBubble (one per shipped turn) and LiveTaskPopup each spin up
// their own 1s/2s poll loops against the same task id. With ~3-4
// streaming bubbles in view + the floating popup that's been
// observed firing ~80 requests in 30 s for a single task — heavy on
// the DB and our preview-edge bandwidth for zero new info per call.
//
// We coalesce identical in-flight calls and replay the resolved
// response for up to 1.5 s. The pattern is intentionally narrow
// (`/cto/tasks/<id>` with no trailing path) so the dedup never
// touches `submit`, `rollback`, `/scan`, etc.
//
// Iter 212m-127 — Extended to also cover `/cto/projects/list` because
// production logs showed 16+ duplicate calls in 2 seconds during
// dashboard mount: Dashboard.jsx, TabBar.jsx, useActiveProject hook,
// useORAPanel, and SidebarBound each fire it independently. Project
// list changes rarely — a 2 s coalescing window is generous AND keeps
// the backend / Mongo from getting hammered on every page mount.
const _TASK_DETAIL_RX   = /^\/cto\/tasks\/[^/?]+\/?$/;
const _PROJECTS_LIST_RX = /^\/cto\/projects\/list\/?$/;
const _TASK_CACHE_TTL_MS     = 1500;
const _PROJECTS_CACHE_TTL_MS = 2000;
const _taskGetCache = new Map(); // cacheKey -> { ts, promise }

// P0 audit fix (claim #5) — fold config.params into the dedup key.
// axios serialises `params` into the query string at request time,
// so two calls to the same url with different params used to share
// one cache entry and the second caller got the first caller's
// response. Keys are sorted so {a:1,b:2} and {b:2,a:1} still
// coalesce; undefined values are skipped, matching axios (it drops
// them from the query string instead of sending `k=`).
function _dedupKey(url, config) {
  const params = config?.params;
  if (!params || typeof params !== "object") return url;
  const parts = [];
  for (const k of Object.keys(params).sort()) {
    const v = params[k];
    if (v === undefined) continue;
    parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(
      typeof v === "object" ? JSON.stringify(v) : String(v),
    )}`);
  }
  if (parts.length === 0) return url;
  return `${url}${url.includes("?") ? "&" : "?"}${parts.join("&")}`;
}

function _ttlFor(path) {
  if (_TASK_DETAIL_RX.test(path))   return _TASK_CACHE_TTL_MS;
  if (_PROJECTS_LIST_RX.test(path)) return _PROJECTS_CACHE_TTL_MS;
  return 0;
}

const _origApiGet = api.get.bind(api);
api.get = function dedupedGet(url, config) {
  if (typeof url === "string") {
    const path = url.split("?")[0];
    const ttl  = _ttlFor(path);
    if (ttl > 0) {
      // Key on full url incl. query so different `?fields=` calls don't collide.
      // P0 (claim #5) — config.params are folded into the key too
      // (see _dedupKey): without this, two calls with different
      // params shared one cache entry.
      const cacheKey = _dedupKey(url, config);
      const cached = _taskGetCache.get(cacheKey);
      const now = Date.now();
      if (cached && now - cached.ts < ttl) {
        return cached.promise;
      }
      const promise = _origApiGet(url, config).catch((err) => {
        // Evict on failure so the next caller actually retries.
        _taskGetCache.delete(cacheKey);
        throw err;
      });
      _taskGetCache.set(cacheKey, { ts: now, promise });
      return promise;
    }
  }
  return _origApiGet(url, config);
};

export function setToken(t) {
  if (t) localStorage.setItem("aurem_token", t);
  else localStorage.removeItem("aurem_token");
}

export function getToken() {
  return localStorage.getItem("aurem_token");
}

export function setUser(u) {
  if (u) localStorage.setItem("aurem_user", JSON.stringify(u));
  else localStorage.removeItem("aurem_user");
}

export function getUser() {
  try {
    const raw = localStorage.getItem("aurem_user");
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

// Iter 212m-157 — Single source of truth for the "admin / founder"
// gate.  Pages and sidebar links that surface Bug Hunt, Vanguard,
// Security Scan, and Health Scan must call this helper rather than
// re-implementing the flag check.  Returns true for:
//   • backend-flagged admins      (user.is_admin === true)
//   • backend-flagged founders    (user.is_founder === true)
//   • legacy founder tier         (user.tier === "founder")
// Anonymous (no user) → false.  Subscribers/free tier → false.
export function isAdminOrFounder(u) {
  const me = u !== undefined ? u : getUser();
  if (!me) return false;
  return !!(me.is_admin || me.is_founder || me.tier === "founder");
}

// AT3 — Admin Team sidebar access. Owner-ness is still the JWT-level
// `isAdminOrFounder()` flag above (unchanged, used everywhere else);
// this is the SEPARATE "is this an active admin_team_members row"
// check for team members who are NOT founders but were granted some
// admin screen access. Cached in localStorage so route-guard checks
// (AdminRoute) and the sidebar link don't flash/refetch on every nav.
const ADMIN_ACCESS_KEY = "aurem_admin_access";

export function getCachedAdminAccess() {
  try {
    const raw = localStorage.getItem(ADMIN_ACCESS_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function setCachedAdminAccess(data) {
  try {
    if (data) localStorage.setItem(ADMIN_ACCESS_KEY, JSON.stringify(data));
    else localStorage.removeItem(ADMIN_ACCESS_KEY);
  } catch { /* ignore */ }
}

/** Fetch + cache `{is_owner, role, screens}` for the signed-in user.
 * Never throws — a logged-out or non-team user simply gets
 * `{is_owner:false, role:null, screens:{}}` so callers can treat
 * "no admin access" as a normal, renderable state. */
export async function fetchMyAdminAccess() {
  const token = getToken();
  if (!token) {
    setCachedAdminAccess(null);
    return { is_owner: false, role: null, screens: {} };
  }
  try {
    const { data } = await api.get("/admin/team/my-access");
    const result = { is_owner: !!data.is_owner, role: data.role || null, screens: data.screens || {} };
    setCachedAdminAccess(result);
    return result;
  } catch {
    // Not a team member / not admin — normal, not an error state.
    const result = { is_owner: false, role: null, screens: {} };
    setCachedAdminAccess(result);
    return result;
  }
}

export function logout() {
  // Iter 307 — fire server-side revocation BEFORE we drop the token
  // locally. If the network call fails we still clear localStorage so
  // the user isn't stuck; the token stays valid until natural exp on
  // the server, capped at 7 days. This is a Best-effort revoke: the
  // primary safety guarantee is the localStorage wipe + 7-day TTL,
  // /auth/logout is the belt on top of the braces.
  const tok = localStorage.getItem("aurem_token");
  if (tok) {
    // Fire and forget. Never await — sign-out UX shouldn't hang on a
    // slow backend. Errors are swallowed intentionally; we're
    // clearing local state either way.
    try {
      fetch(`${API_BASE}/auth/logout`, {
        method:  "POST",
        headers: { Authorization: `Bearer ${tok}` },
        keepalive: true,
        signal: AbortSignal.timeout(10000),
      }).catch(() => { /* ignore */ });
    } catch { /* ignore */ }
  }
  setToken(null);
  setUser(null);
  setCachedAdminAccess(null);
  window.location.href = "/login";
}

/** Generate a stable session id for a chat thread. */
export function newSessionId() {
  if (typeof crypto !== "undefined" && crypto.randomUUID) {
    return crypto.randomUUID();
  }
  return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/** SSE-style stream over fetch (we POST JSON, so EventSource won't work).
 *
 * Iter 212m-194 — Advisor sidepanel bug fix.
 * `AskAdvisorReal.jsx` calls this with snake_case `project_id` and
 * `ora_panel: true`. Both were being silently dropped because the
 * destructure below only knew about camelCase `projectId` and didn't
 * accept `ora_panel` at all. The advisor's project context therefore
 * evaporated before the request left the browser — backend saw
 * `project_id: null`, refused to build a `bin_ctx`, and every repo
 * tool call returned `no_bin_ctx` even with a healthy repo connected
 * (and a green sidebar dot).
 *
 * Callers now pass ONLY the snake_case form (ChatPanel was converted
 * to match AskAdvisorReal.jsx), so the camelCase aliases were removed.
 * `ora_panel` is also destructured and forwarded so the
 * backend's advisor code path (chat.py line ~1368) can inject the
 * ORA_PANEL_TONE prompt.
 */
export async function streamChat({ prompt, session_id,
                                    max_tool_iters = 2,
                                    maxx_mode = false,
                                    project_id = null,
                                    ora_panel = false,
                                    screenshot_b64 = null,
                                    agent = "auto", mode = "swift",
                                    execution_mode = "prompt",  // Iter 212m-58
                                    simple_mode,
                                    f12_payload = null,
                                    onMeta, onMode, onToken, onWatchdog, onWatchdogPending,
                                    onOpsRedirect,
                                    onThinking, onTaskHandoff, onDone, onError,
                                    onStep,   // Iter 212m-19 — live step cards
                                    onCouncil, // Iter 212m-78 — recalled count
                                    onIntent,  // Iter 212m-149 — gateway tier classification
                                    onScopeConfirmation, // Trust & Verification round — Enhancement 5
                                    retry_of_request_id,  // INTERACTION_CONTRACT_V1 P1
                                    scope_confirmed_proposal_id,
                                    signal }) {
  const token = getToken();
  // 2026-09-12 — founder-reported (rapid Stop-clicks, confirmed
  // reproducible): this initial `fetch()` had no try/catch of its
  // own. If the AbortController fires while it's still in flight (a
  // 2nd/3rd rapid Stop click after the 1st already aborted), the
  // rejection propagated uncaught all the way to the caller —
  // "AbortError: signal is aborted without reason" in the console.
  // The reader loop below already treats an abort as expected, not a
  // failure (see its own catch further down); mirror that exact
  // convention here for the pre-stream window too, so every caller
  // of streamChat() gets this for free, not just one call site.
  let res;
  try {
    res = await fetch(`${API_BASE}/chat/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({
        prompt,
        session_id,
        max_tool_iters,
        maxx_mode,
        agent,
        mode,
        execution_mode,
        simple_mode,
        project_id,
        f12_payload,
        ora_panel,                       // Iter 212m-194 — was being dropped
        screenshot_b64,  // Iter 212m-212
        // INTERACTION_CONTRACT_V1 P1 — set only on a genuine retry;
        // omitted (undefined -> not serialized meaningfully, backend
        // treats missing/None identically) on a normal first send.
        ...(retry_of_request_id ? { retry_of_request_id } : {}),
        // Trust & Verification round — Enhancement 5. Set only when
        // resending after the user clicked "Confirm and proceed" on
        // a scope-confirmation card.
        ...(scope_confirmed_proposal_id ? { scope_confirmed_proposal_id } : {}),
      }),
      signal,
    });
  } catch (e) {
    const name = e?.name || "";
    const msg = (e?.message || "").toLowerCase();
    const isAbort = name === "AbortError" || msg.includes("aborted");
    if (!isAbort) onError?.(`Request failed: ${e?.message || e}`);
    return;
  }
  if (!res.ok || !res.body) {
    const txt = await res.text().catch(() => "");
    // Iter 388f — friendly 422 handling. When the backend rejects a
    // prompt for being too long, FastAPI returns a Pydantic 422 with
    // a JSON body. Surface a plain-English message instead of the
    // raw "HTTP 422: {detail:[{...}]}" blob so the composer error
    // toast is actually readable.
    if (res.status === 422) {
      let friendly = null;
      try {
        const body = JSON.parse(txt);
        const arr = Array.isArray(body?.detail) ? body.detail : null;
        const overflow = arr?.find((x) =>
          x?.type === "string_too_long" ||
          /too\s*long/i.test(x?.msg || "") ||
          /at most.*character/i.test(x?.msg || "")
        );
        if (overflow) {
          const cap = overflow.ctx?.max_length || 20000;
          const got = (overflow.input || prompt || "").length;
          friendly = `Message too long: ${got.toLocaleString()} chars / ` +
                     `${cap.toLocaleString()} max. Shorten it, or split ` +
                     `into multiple messages.`;
        }
      } catch { /* fall through */ }
      onError?.(friendly || `HTTP ${res.status}: ${txt || res.statusText}`);
      return;
    }
    // Iter 388l — Bug 15 fix. Cloudflare (520/521/522/523/524/525/
    // 526/527/530) and the ingress (502/503/504) return an HTML
    // error page as the response body, not JSON.  The old handler
    // passed that raw HTML into `onError(text)`, which the chat UI
    // then stored as assistant message content — a raw
    // `<html><body>...</body></html>` blob rendered inside the
    // bubble.  Detect HTML bodies and replace with a friendly text
    // message; NEVER surface raw HTML to the UI layer.
    const looksLikeHtml =
      typeof txt === "string" &&
      /^\s*(<!doctype\s+html|<html|<head|<body)/i.test(txt);
    if (looksLikeHtml) {
      const friendly =
        res.status >= 520 && res.status < 530
          ? "The server was briefly unavailable (Cloudflare origin error). Try again in a moment."
          : res.status === 502 || res.status === 503 || res.status === 504
          ? "The server is temporarily unavailable. Try again in a moment."
          : `Something went wrong (HTTP ${res.status}). Try again in a moment.`;
      onError?.(friendly);
      return;
    }
    // Overnight T6/P1d (2026-08-28) — plain-English bar: a structured
    // {detail: "..."} error body (401/403/404/409/429/5xx etc.) used
    // to fall through to the raw `HTTP ${status}: {"detail":"..."}`
    // wrapper below, even though the detail string itself is already
    // human-readable and a themed action panel (e.g. reconnect-GitHub)
    // renders right below it from the same detail text — the raw
    // "HTTP 403: {...}" prefix + JSON braces was pure noise stacked on
    // top of the good copy. Strip to the detail string when present.
    try {
      const body = JSON.parse(txt);
      if (typeof body?.detail === "string" && body.detail.trim()) {
        onError?.(body.detail);
        return;
      }
    } catch { /* not JSON — fall through to the raw wrapper below */ }
    onError?.(`HTTP ${res.status}: ${txt || res.statusText}`);
    return;
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  // Iter 212m-57 — wrap the read loop in a try/catch so an AbortError
  // (raised when the caller cancels the AbortController, e.g. via the
  // stuck-thinking watchdog or the user clicking Stop) is handled
  // silently instead of bubbling as an unhandled rejection labelled
  // "BodyStreamBuffer was aborted" in the console.
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const frames = buf.split("\n\n");
      buf = frames.pop() || "";
      for (const frame of frames) {
        const line = frame.split("\n").find((l) => l.startsWith("data:"));
        if (!line) continue;
        try {
          const payload = JSON.parse(line.slice(5).trim());
          // 2026-09-05 — critical fix: `meta` is used for TWO unrelated
          // things in this protocol — (a) a mid-stream "this frame is a
          // meta event" discriminator, ALWAYS the literal boolean
          // `true` (see routers/chat/stream.py `{"meta": True, ...}`),
          // and (b) an unrelated nested object on the terminal `done`
          // frame (checkout_url/quota hints, e.g. `{"done": true,
          // "meta": {}, ...}`). `{}` is truthy in JS, so the old loose
          // `if (payload.meta)` matched the done frame FIRST in this
          // if/else-if chain and swallowed it — onDone never fired,
          // `busy` never reset, and the send/stop button stayed stuck
          // on "Stop" on literally every turn (only recovered via the
          // 90s idle watchdog). Match the boolean discriminator
          // exactly so the two same-named-but-unrelated fields can't
          // collide.
          if (payload.meta === true) onMeta?.(payload);
          else if (payload.type === "mode") onMode?.(payload);
          else if (payload.type === "step") onStep?.(payload);   // Iter 212m-19
          else if (payload.type === "intent") onIntent?.(payload.intent || {});  // Iter 212m-149
          else if (payload.type === "council") onCouncil?.(payload.council_recalled || 0);  // Iter 212m-78
          else if (payload.type === "ops_redirect") onOpsRedirect?.(payload);
          else if (payload.type === "task_handoff") onTaskHandoff?.(payload);
          else if (payload.type === "scope_confirmation") onScopeConfirmation?.(payload);
          else if (payload.token) onToken?.(payload.token);
          else if (payload.thinking) onThinking?.(payload.elapsed_s || 0, payload.activity, payload.invocations || [], !!payload.slow_notice);
          else if (payload.watchdog_pending) onWatchdogPending?.();
          else if (payload.watchdog) onWatchdog?.(payload.watchdog);
          else if (payload.done) onDone?.(payload);
          else if (payload.error) onError?.(payload.error);
        } catch {
          /* swallow malformed frame */
        }
      }
    }
  } catch (e) {
    // AbortError (signal.abort) and the related TypeError that some
    // browsers surface when the body stream is force-closed are not
    // real failures — they're the user / watchdog cancelling. Any
    // other error is a true network / parse failure → onError.
    const name = e?.name || "";
    const msg  = (e?.message || "").toLowerCase();
    const isAbort =
      name === "AbortError" ||
      msg.includes("aborted") ||
      msg.includes("body stream") ||
      msg.includes("bodystreambuffer");
    if (!isAbort) {
      onError?.(`Stream read failed: ${e?.message || e}`);
    }
    // Try to release the reader cleanly so the browser doesn't log
    // "ReadableStreamDefaultReader is still being read" warnings.
    try { reader.cancel(); } catch { /* ignore */ }
  }
}
