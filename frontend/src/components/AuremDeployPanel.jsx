/**
 * AuremDeployPanel.jsx — deploy a project through Aurem Deploy, from inside Ora.
 *
 * Props
 *   project { project_id, name }   the project this panel targets.
 *   deployStatus { available, reason, hosted, linked, live_url }
 *     optional, from AuremDeployGate (GET /projects/{id}/deploy-status).
 *     When deploying is unavailable the panel still renders (previous
 *     deploys, secrets and domains stay visible) with Deploy Now
 *     disabled and the exact reason shown.
 *
 * The deployer API key never reaches the browser: this component only talks to
 * Ora's own backend (POST /projects/{id}/deploy, GET .../deploys, GET .../deploy/{id}).
 *
 * Safety rules enforced here (the backend enforces the same ones; this is the second wall):
 *   - everything that came from the deployer (step names, statuses) is rendered as
 *     React text, never as HTML;
 *   - the live URL becomes a link only if it is https on an expected domain;
 *   - polling has an interval and a maximum duration, stops on a terminal state,
 *     and stops on unmount / project switch.
 */
import React, { useState, useEffect, useRef, useCallback } from "react";
import { Rocket, Globe, Eye, EyeOff, ChevronDown, ChevronRight } from "lucide-react";
import { api } from "../lib/api";
import { ROLLBACK_SLOW_MS, ROLLBACK_SLOW_TEXT } from "../lib/rollbackOutcome";

export const POLL_MS = 3000;
export const MAX_POLL_MS = 10 * 60 * 1000;
// Mirrors the backend default (AUREM_DEPLOY_LIVE_URL_SUFFIXES).
const LIVE_URL_SUFFIXES = ["auremcto.com"];

const LABELS = {
  queued: "Queued",
  building: "Building",
  live: "Live",
  failed: "Failed",
};
const isActive = (s) => s === "queued" || s === "building";

// Status colours only — the panel's base colours stay untouched.
// Live/pass green, Failed red, unknown/skipped gray, in-progress amber.
export const DEPLOY_STATUS_COLORS = {
  live: "#16a34a",
  failed: "#dc2626",
  queued: "#d97706",
  building: "#d97706",
  unknown: "#6b7280",
};
export function deployStatusColor(status) {
  return DEPLOY_STATUS_COLORS[String(status || "unknown").toLowerCase()]
    || DEPLOY_STATUS_COLORS.unknown;
}
export function deployStepColor(status) {
  const s = String(status || "").toLowerCase();
  if (["pass", "passed", "ok", "success", "succeeded", "live", "done"].includes(s)) return "#16a34a";
  if (["fail", "failed", "error"].includes(s)) return "#dc2626";
  if (["running", "building", "queued", "pending"].includes(s)) return "#d97706";
  return "#6b7280"; // skipped / unknown / anything else
}

// One aligned three-column line for every deploy, any status/sha/time:
// left = status (coloured dot + name), middle = number (short sha),
// right = when it deployed. Same grid for the header, so all line up.
const HISTORY_GRID = {
  display: "grid",
  gridTemplateColumns: "minmax(72px, auto) minmax(56px, 1fr) minmax(0, auto)",
  alignItems: "center", gap: 8,
};

function DeployStepRow({ step, testId }) {
  const name = String(step?.name ?? "");
  const status = String(step?.status ?? "");
  return (
    <li data-testid={testId} style={{
      display: "grid", gridTemplateColumns: "minmax(0, 1fr) auto",
      alignItems: "center", gap: 8, padding: "3px 0",
      borderBottom: "1px solid var(--border)",
    }}>
      <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{name}</span>
      <span data-testid="aurem-deploy-step-status" style={{
        color: deployStepColor(status), fontWeight: 600, textAlign: "right",
      }}>{status}</span>
    </li>
  );
}

export function isSafeLiveUrl(value) {
  // eslint-disable-next-line no-control-regex
  if (typeof value !== "string" || !value || value.length > 2048 || /[\s\\\u0000-\u001f]/.test(value)) return false;
  let u;
  try {
    u = new URL(value);
  } catch {
    return false;
  }
  if (u.protocol !== "https:" || u.username || u.password || u.port) return false;
  const host = u.hostname.toLowerCase();
  return LIVE_URL_SUFFIXES.some((s) => host === s || host.endsWith("." + s));
}

/** Exact human reason deploying is unavailable, by server reason code. */
export function unavailableReasonText(reason) {
  switch (reason) {
    case "disabled":
      return "Deploying is switched off by an admin.";
    case "key_unreadable":
    case "not_configured":
      return "The Aurem Deploy API key is not connected. "
        + "An admin must reconnect it in Ora admin Deploy settings.";
    case "error":
      return "Couldn't reach Aurem Deploy. Please try again in a moment.";
    default:
      return "Deploying isn't available right now.";
  }
}

/**
 * History timestamps arrive as epoch seconds from some deploys and as
 * ISO strings from others. Render both; anything unparseable renders
 * as nothing rather than "Invalid Date".
 */
export function formatDeployDate(createdAt, timeZone) {
  if (createdAt === null || createdAt === undefined || createdAt === "") return "";
  let ms;
  if (typeof createdAt === "number" || /^\d+(\.\d+)?$/.test(String(createdAt).trim())) {
    const n = Number(createdAt);
    if (!Number.isFinite(n) || n <= 0) return "";
    ms = n < 1e11 ? n * 1000 : n; // epoch seconds vs epoch milliseconds
  } else {
    ms = Date.parse(String(createdAt));
  }
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "";
  // User ki current location ka timezone: browser local time, server
  // time nahi. Har user ko uske apne sheher ka time dikhega.
  const zone = timeZone || Intl.DateTimeFormat().resolvedOptions().timeZone;
  try {
    return d.toLocaleString(undefined, { timeZone: zone });
  } catch {
    return d.toLocaleString();
  }
}

export function formatDeployElapsed(ms) {
  const total = Math.max(0, Math.floor(Number(ms || 0) / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, "0");
  const ss = String(s).padStart(2, "0");
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function deployStartedMs(createdAt) {
  if (createdAt === null || createdAt === undefined || createdAt === "") return null;
  let ms;
  if (typeof createdAt === "number" || /^\d+(\.\d+)?$/.test(String(createdAt).trim())) {
    const n = Number(createdAt);
    if (!Number.isFinite(n) || n <= 0) return null;
    ms = n < 1e11 ? n * 1000 : n;
  } else ms = Date.parse(String(createdAt));
  return Number.isFinite(ms) && ms > 0 && ms <= Date.now() ? ms : null;
}

function deployErrorMessage(e) {
  // A deployer 403 reaches us as a 502 whose detail is the backend's
  // allowlisted/sanitized reason (org mismatch, GitHub App access, plan
  // limit). Show that exact reason instead of a generic "couldn't start";
  // any other server detail is never rendered.
  const detail = e?.response?.data?.detail;
  if (
    typeof detail === "string"
    && detail.startsWith("Aurem Deploy refused this request (HTTP 403):")
    && detail.length <= 320
    && !detail.includes("\n")
  ) return detail;
  switch (e?.response?.status) {
    case 429: return "Too many deploy requests. Try again in a minute.";
    case 403: return "You don't have permission to deploy this project.";
    case 409: return "A deploy is already starting. Try again in a moment.";
    case 422: return "This project's repository can't be deployed with Aurem Deploy.";
    default: return "Couldn't start the deploy. Please try again.";
  }
}

export default function AuremDeployPanel({ project, deployStatus, autoDeployRequest }) {
  const projectId = project?.project_id;
  const [info, setInfo] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // Reason learned from a 503 on this panel's own endpoints. The gate's
  // deployStatus reason (when it says unavailable) is more exact and
  // wins; a bare 503 only proves "unavailable", reason unknown.
  const [fetchUnavailableReason, setFetchUnavailableReason] = useState(null);
  const statusUnavailableReason = deployStatus && deployStatus.available === false
    ? (typeof deployStatus.reason === "string" && deployStatus.reason
      ? deployStatus.reason
      : "unknown")
    : null;
  const unavailableReason = statusUnavailableReason || fetchUnavailableReason;
  const unavailable = unavailableReason !== null;
  const [timedOut, setTimedOut] = useState(false);
  const [loadedFor, setLoadedFor] = useState(null);
  const [requestedDeployId, setRequestedDeployId] = useState(null);
  const [startFailed, setStartFailed] = useState(false);
  // Live deploy timer: starts with the deploy, ticks every second while
  // it runs, and freezes at the final time on success or fail.
  const [timerStartedAt, setTimerStartedAt] = useState(null);
  const [timerNow, setTimerNow] = useState(null);
  const [timerFinalMs, setTimerFinalMs] = useState(null);
  const handledRequestRef = useRef(null);
  const [history, setHistory] = useState([]);
  // Which previous deploy's details are open (one at a time, click toggles).
  const [openHistoryId, setOpenHistoryId] = useState(null);
  // Rollback gate: first click only asks, confirm click starts it.
  const [confirmRollback, setConfirmRollback] = useState(false);
  const [rollbackBusy, setRollbackBusy] = useState(false);
  const [rollbackMsg, setRollbackMsg] = useState("");
  const [rollbackRun, setRollbackRun] = useState(null); // {deployId, sha}
  const [rollbackSlow, setRollbackSlow] = useState(false);
  const [secretKeys, setSecretKeys] = useState([]);
  const [secretKeyInput, setSecretKeyInput] = useState("");
  const [secretValueInput, setSecretValueInput] = useState("");
  const [secretBusy, setSecretBusy] = useState(false);
  const [secretError, setSecretError] = useState("");
  const [showSecretValue, setShowSecretValue] = useState(false);
  const [editingSecretKey, setEditingSecretKey] = useState(null);
  const [editSecretValue, setEditSecretValue] = useState("");
  const [showEditSecretValue, setShowEditSecretValue] = useState(false);
  // One revealed saved value at a time, fetched only on an eye/Edit click
  // for that exact key and dropped from state when hidden/saved/removed.
  const [revealedSecret, setRevealedSecret] = useState(null);
  const [confirmRemoveKey, setConfirmRemoveKey] = useState(null);
  const [domains, setDomains] = useState([]);
  const [domainInput, setDomainInput] = useState("");
  const [domainBusy, setDomainBusy] = useState(false);
  const [domainError, setDomainError] = useState("");
  const runRef = useRef(0);        // bumps on project switch / unmount: stale answers are ignored
  const timerRef = useRef(null);
  const inFlightRef = useRef(false);

  const startTimer = useCallback((fromMs) => {
    const start = Number.isFinite(fromMs) && fromMs > 0 ? fromMs : Date.now();
    setTimerStartedAt(start);
    setTimerNow(Date.now());
    setTimerFinalMs(null);
  }, []);

  useEffect(() => {
    if (!timerStartedAt || timerFinalMs !== null) return undefined;
    const id = setInterval(() => setTimerNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [timerStartedAt, timerFinalMs]);

  // Freeze at the final time the moment the deploy ends.
  useEffect(() => {
    if (!timerStartedAt || timerFinalMs !== null) return;
    if (info?.status === "live" || info?.status === "failed" || startFailed) {
      setTimerFinalMs(Math.max(0, Date.now() - timerStartedAt));
    }
  }, [info?.status, startFailed, timerStartedAt, timerFinalMs]);

  const stopPolling = useCallback(() => {
    if (timerRef.current) clearTimeout(timerRef.current);
    timerRef.current = null;
  }, []);

  const startPolling = useCallback((deployId, run) => {
    stopPolling();
    const startedAt = Date.now();
    const tick = async () => {
      if (runRef.current !== run) return;
      if (Date.now() - startedAt > MAX_POLL_MS) {
        setTimedOut(true);
        return;
      }
      try {
        const r = await api.get(`/projects/${projectId}/deploy/${deployId}`);
        if (runRef.current !== run) return;
        setInfo(r.data);
        if (!isActive(r.data?.status) && r.data?.status !== "unknown") return; // terminal: stop
      } catch {
        if (runRef.current !== run) return; // a failed poll keeps the last state; try again
      }
      timerRef.current = setTimeout(tick, POLL_MS);
    };
    timerRef.current = setTimeout(tick, POLL_MS);
  }, [projectId, stopPolling]);

  useEffect(() => {
    runRef.current += 1;
    const run = runRef.current;
    stopPolling();
    setInfo(null);
    setRevealedSecret(null);
    setConfirmRemoveKey(null);
    setEditingSecretKey(null);
    setEditSecretValue("");
    setError("");
    setFetchUnavailableReason(null);
    setTimedOut(false);
    setLoadedFor(null);
    setRequestedDeployId(null);
    setStartFailed(false);
    setTimerStartedAt(null);
    setTimerNow(null);
    setTimerFinalMs(null);
    setBusy(false);
    setConfirmRollback(false);
    setRollbackBusy(false);
    setRollbackMsg("");
    setRollbackRun(null);
    inFlightRef.current = false;
    if (!projectId) return undefined;
    (async () => {
      try {
        const r = await api.get(`/projects/${projectId}/deploys`);
        if (runRef.current !== run) return;
        const rows = Array.isArray(r.data?.deploys) ? r.data.deploys : [];
        setHistory(rows);
        const latest = rows[0];
        if (latest) {
          setInfo(latest);
          if (isActive(latest.status)) {
            startTimer(deployStartedMs(latest.created_at));
            startPolling(latest.deploy_id, run);
          }
        }
      } catch (e) {
        if (runRef.current !== run) return;
        if (e?.response?.status === 503) setFetchUnavailableReason((prev) => prev || "unknown");
      }
      if (runRef.current === run) setLoadedFor(projectId);
      try {
        const r = await api.get(`/projects/${projectId}/domains`);
        if (runRef.current !== run) return;
        setDomains(Array.isArray(r.data?.domains) ? r.data.domains : []);
      } catch (e) {
        if (runRef.current !== run) return;
        if (e?.response?.status === 503) setFetchUnavailableReason((prev) => prev || "unknown");
        /* otherwise best-effort until first deploy links the project */
      }
      try {
        const r = await api.get(`/projects/${projectId}/secrets`);
        if (runRef.current !== run) return;
        setSecretKeys(Array.isArray(r.data?.keys) ? r.data.keys : []);
      } catch (e) {
        if (runRef.current !== run) return;
        if (e?.response?.status === 503) setFetchUnavailableReason((prev) => prev || "unknown");
        /* otherwise best-effort until the project is linked */
      }
    })();
    return () => {
      runRef.current += 1;
      stopPolling();
    };
  }, [projectId, startPolling, stopPolling, startTimer]);

  async function deploy() {
    if (inFlightRef.current || unavailable || !projectId) return;
    inFlightRef.current = true;
    const run = runRef.current;
    setBusy(true);
    setError("");
    setStartFailed(false);
    setRequestedDeployId(null);
    setTimedOut(false);
    startTimer();
    try {
      const r = await api.post(`/projects/${projectId}/deploy`);
      if (runRef.current !== run) return;
      setInfo(r.data);
      setRequestedDeployId(r.data?.deploy_id || null);
      if (isActive(r.data?.status) || r.data?.status === "unknown") startPolling(r.data.deploy_id, run);
    } catch (e) {
      if (runRef.current !== run) return;
      setStartFailed(true);
      if (e?.response?.status === 503) setFetchUnavailableReason((prev) => prev || "unknown");
      else setError(deployErrorMessage(e));
    } finally {
      inFlightRef.current = false;
      if (runRef.current === run) setBusy(false);
    }
  }

  // The preview Deploy button sends one request object per click.
  // Consume it exactly once, only for its own project, and only after
  // history loads — so an already-running deployment is followed to
  // its result instead of a duplicate being started. Every user and
  // enterprise on Aurem Deploy gets this same path; the backend
  // still enforces ownership, plan and availability on the POST.
  const deployRef = useRef(deploy);
  deployRef.current = deploy;
  useEffect(() => {
    const req = autoDeployRequest;
    if (!req || req.projectId !== projectId || loadedFor !== projectId) return;
    const key = `${projectId}:${req.id}`;
    if (handledRequestRef.current === key) return;
    handledRequestRef.current = key;
    if (unavailable) { setStartFailed(true); return; }
    if (isActive(info?.status) && info?.deploy_id) {
      setRequestedDeployId(info.deploy_id);
      startTimer(deployStartedMs(info.created_at));
      return;
    }
    deployRef.current();
    // info is read once history has loaded (loadedFor gate above).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoDeployRequest, projectId, loadedFor, unavailable]);


  // Rollback = asal pipeline: server purane Live number par fresh deploy
  // chalata hai. Yahan se sirf confirmation ke baad request jati hai;
  // server history se from/to dobara prove karta hai.
  async function rollbackLatest(fromSha, toSha) {
    if (rollbackBusy || unavailable || !projectId || !fromSha || !toSha) return;
    setRollbackBusy(true);
    setRollbackMsg("");
    setRollbackRun(null);
    setRollbackSlow(false);
    setError("");
    setStartFailed(false);
    startTimer();
    try {
      const r = await api.post(`/projects/${projectId}/rollback`,
        { confirm: true, from_sha: fromSha, to_sha: toSha });
      setConfirmRollback(false);
      setInfo(r.data);
      setRequestedDeployId(r.data?.deploy_id || null);
      setRollbackRun({ deployId: r.data?.deploy_id, sha: String(toSha).slice(0, 7) });
      if (isActive(r.data?.status) || r.data?.status === "unknown") {
        startPolling(r.data.deploy_id, runRef.current);
      }
    } catch (e) {
      setConfirmRollback(false);
      setRollbackMsg(e?.response?.status === 409
        ? "Rollback failed — deploy history changed. Refresh and try again."
        : "Rollback failed. Try again?");
    } finally {
      setRollbackBusy(false);
    }
  }

  // "Started" is not an answer: follow the rollback deploy to its end, and
  // say so plainly if there is still no end after 60 seconds.
  const rollbackStatus = rollbackRun && info?.deploy_id === rollbackRun.deployId
    ? info.status : null;
  const rollbackPending = !!rollbackRun
    && (!rollbackStatus || isActive(rollbackStatus) || rollbackStatus === "unknown");
  useEffect(() => {
    if (!rollbackRun) return undefined;
    const t = setTimeout(() => setRollbackSlow(true), ROLLBACK_SLOW_MS);
    return () => clearTimeout(t);
  }, [rollbackRun]);
  let rollbackText = rollbackMsg;
  if (rollbackRun) {
    if (rollbackPending) {
      rollbackText = rollbackSlow ? ROLLBACK_SLOW_TEXT
        : `Rollback started — going back to ${rollbackRun.sha}.`;
    } else {
      rollbackText = rollbackStatus === "live"
        ? `Rolled back — ${rollbackRun.sha} is live again.`
        : "Rollback failed. See the deploy steps for the reason.";
    }
  }

  // One write path for add + edit: saving an existing name replaces its
  // value server-side, so Edit is the same POST with the name locked.
  async function postSecret(key, value) {
    setSecretBusy(true);
    setSecretError("");
    try {
      const r = await api.post(`/projects/${projectId}/secrets`, { key, value });
      setSecretKeys(Array.isArray(r.data?.keys) ? r.data.keys : []);
      return true;
    } catch (e) {
      setSecretError(e?.response?.status === 422
        ? "Secret name must start with a letter or _ and use only letters, digits and _."
        : "Couldn't save that secret. Please try again.");
      return false;
    } finally {
      setSecretBusy(false);
    }
  }

  async function saveSecret() {
    const key = secretKeyInput.trim();
    if (!key || !secretValueInput || secretBusy || unavailable || !projectId) return;
    if (await postSecret(key, secretValueInput)) {
      setSecretKeyInput("");
      setSecretValueInput("");
      setShowSecretValue(false);
    }
  }

  async function saveEditedSecret() {
    if (!editingSecretKey || !editSecretValue || secretBusy || unavailable || !projectId) return;
    if (await postSecret(editingSecretKey, editSecretValue)) {
      if (revealedSecret?.key === editingSecretKey) setRevealedSecret(null);
      setEditingSecretKey(null);
      setEditSecretValue("");
      setShowEditSecretValue(false);
    }
  }

  async function revealSecret(key) {
    // Owner-only server route; value comes back for this one key only,
    // with no-store, and is never logged or kept after hiding.
    const r = await api.post(`/projects/${projectId}/secrets/${encodeURIComponent(key)}/reveal`);
    return typeof r.data?.value === "string" ? r.data.value : null;
  }

  async function toggleRevealSecret(key) {
    if (!key || secretBusy || unavailable || !projectId) return;
    if (revealedSecret?.key === key) { setRevealedSecret(null); return; }
    setSecretBusy(true);
    setSecretError("");
    try {
      const value = await revealSecret(key);
      if (value === null) setSecretError("Couldn't show that secret. Please try again.");
      else setRevealedSecret({ key, value });
    } catch {
      setSecretError("Couldn't show that secret. Please try again.");
    } finally {
      setSecretBusy(false);
    }
  }

  async function startEditSecret(key) {
    // Edit loads the real saved token into the editor so the user edits
    // the actual value; the Edit button then becomes Save (below).
    if (!key || secretBusy || unavailable || !projectId) return;
    setConfirmRemoveKey(null);
    setSecretBusy(true);
    setSecretError("");
    try {
      const value = revealedSecret?.key === key ? revealedSecret.value : await revealSecret(key);
      if (value === null) { setSecretError("Couldn't load that secret. Please try again."); return; }
      setEditingSecretKey(key);
      setEditSecretValue(value);
      setShowEditSecretValue(false);
    } catch {
      setSecretError("Couldn't load that secret. Please try again.");
    } finally {
      setSecretBusy(false);
    }
  }

  async function removeSecret(key) {
    if (!key || secretBusy || !projectId) return;
    setSecretBusy(true);
    setSecretError("");
    try {
      const r = await api.delete(`/projects/${projectId}/secrets/${encodeURIComponent(key)}`);
      setSecretKeys(Array.isArray(r.data?.keys) ? r.data.keys : []);
      setConfirmRemoveKey(null);
      if (revealedSecret?.key === key) setRevealedSecret(null);
      if (editingSecretKey === key) { setEditingSecretKey(null); setEditSecretValue(""); }
    } catch {
      setSecretError("Couldn't remove that secret. Please try again.");
    } finally {
      setSecretBusy(false);
    }
  }

  async function addDomain() {
    const domain = domainInput.trim().toLowerCase();
    if (!domain || domainBusy || unavailable || !projectId) return;
    setDomainBusy(true);
    setDomainError("");
    try {
      const r = await api.post(`/projects/${projectId}/domains`, { domain });
      if (r.data?.domain) setDomains((prev) => [...prev.filter((d) => d.domain !== r.data.domain.domain), r.data.domain]);
      setDomainInput("");
    } catch (e) {
      setDomainError(e?.response?.status === 409
        ? "That domain is unavailable."
        : e?.response?.status === 422
          ? "Enter a domain like app.example.com."
          : "Couldn't add that domain. Please try again.");
    } finally {
      setDomainBusy(false);
    }
  }

  async function verifyDomain(domainId) {
    if (!domainId || domainBusy || !projectId) return;
    setDomainBusy(true);
    setDomainError("");
    try {
      const r = await api.post(`/projects/${projectId}/domains/${domainId}/verify`);
      if (r.data?.domain) {
        setDomains((prev) => prev.map((d) => (d.id === domainId ? { ...d, ...r.data.domain, verified: !!r.data.verified } : d)));
      }
      if (!r.data?.verified) setDomainError("TXT record not found yet. Add the records below, wait a few minutes, then verify again.");
    } catch {
      setDomainError("Couldn't verify that domain. Please try again.");
    } finally {
      setDomainBusy(false);
    }
  }

  const status = info?.status;
  const running = isActive(status);
  const timerMs = timerFinalMs !== null
    ? timerFinalMs
    : (timerStartedAt ? Math.max(0, (timerNow || timerStartedAt) - timerStartedAt) : null);
  const steps = Array.isArray(info?.steps) ? info.steps : [];
  // Latest deploy ka rollback target: uske baad wala pehla alag Live number.
  const latestDeploy = history[0] || null;
  const rollbackTarget = latestDeploy?.status === "live" && latestDeploy?.sha
    ? history.slice(1).find((d) => d.status === "live" && d.sha && d.sha !== latestDeploy.sha)
    : null;

  return (
    <div className="card" data-testid="aurem-deploy-panel" style={{ padding: 16, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, justifyContent: "space-between", flexWrap: "wrap" }}>
        <div>
          <div style={{ fontWeight: 600, fontSize: 14 }}>Deploy with Aurem Deploy</div>
          <div data-testid="aurem-deploy-api-connected" style={{ fontSize: 12, color: "var(--text-faint)" }}>
            {unavailable
              ? "This project is hosted on Aurem Deploy. Deploying is paused "
                + "right now — your previous deploys, secrets and domains are still below."
              : "API connected — this project is hosted on Aurem Deploy. Builds your "
                + "repository and gives you a live link. Takes a few minutes."}
          </div>
        </div>
        <button
          data-testid="aurem-deploy-button"
          className="btn-primary"
          onClick={deploy}
          disabled={busy || running || unavailable}
        >
          <Rocket size={14} style={{ marginRight: 6 }} />
          {busy ? "Starting…" : running ? "Deploying…" : "Deploy Now"}
        </button>
      </div>

      {unavailable && (
        <p data-testid="aurem-deploy-unavailable" style={{ fontSize: 12, marginTop: 10, color: "var(--text-faint)" }}>
          {unavailableReasonText(unavailableReason)}
        </p>
      )}

      {error && (
        <p data-testid="aurem-deploy-error" role="alert" style={{ fontSize: 12, marginTop: 10, color: "var(--danger, #c0392b)" }}>
          {error}
        </p>
      )}

      {((requestedDeployId && info?.deploy_id === requestedDeployId
          && (status === "live" || status === "failed")) || startFailed) && (
        <div data-testid="aurem-deploy-result" role="status"
          style={{ fontSize: 13, marginTop: 10 }}>
          {status === "live" && !startFailed
            ? "Deployment successfully finished."
            : "Deployment failed. Try again?"}
          {!(status === "live" && !startFailed) && (
            <button type="button" className="btn-ghost"
              data-testid="aurem-deploy-try-again"
              style={{ marginLeft: 8, padding: "2px 10px", fontSize: 12 }}
              disabled={busy || running || unavailable}
              onClick={deploy}>
              Try again
            </button>
          )}
        </div>
      )}

      {!info && timerMs !== null && (
        <div data-testid="aurem-deploy-timer" aria-label="Deploy time" style={{
          marginTop: 12, fontSize: 13, fontWeight: 600, color: "#d97706",
          fontFamily: "'JetBrains Mono', monospace", textAlign: "right",
        }}>⏱ {formatDeployElapsed(timerMs)}</div>
      )}

      {info && (
        <div style={{ marginTop: 12 }}>
          <div data-testid="aurem-deploy-status" style={{
            fontSize: 13, display: "flex", alignItems: "center",
            justifyContent: "space-between", gap: 8,
          }}>
            <span>Status: <strong style={{ color: deployStatusColor(status) }}>
              {LABELS[status] || "Checking status…"}
            </strong></span>
            {timerMs !== null && (
              <span data-testid="aurem-deploy-timer" aria-label="Deploy time" style={{
                fontFamily: "'JetBrains Mono', monospace", fontWeight: 600,
                color: timerFinalMs !== null ? deployStatusColor(status) : "#d97706",
                whiteSpace: "nowrap",
              }}>⏱ {formatDeployElapsed(timerMs)}</span>
            )}
          </div>
          {info.degraded && (
            <div data-testid="aurem-deploy-degraded" style={{ fontSize: 11, color: "var(--text-faint)" }}>
              Status is read from the deploy history (limited view).
            </div>
          )}
          {steps.length > 0 && (
            <ul style={{ margin: "8px 0 0", padding: 0, listStyle: "none", fontSize: 12 }}>
              {steps.map((s, i) => (
                <DeployStepRow key={i} step={s} testId="aurem-deploy-step" />
              ))}
            </ul>
          )}
          {status === "live" && isSafeLiveUrl(info.live_url) && (
            <a
              data-testid="aurem-deploy-live-url"
              href={info.live_url}
              target="_blank"
              rel="noopener noreferrer"
              style={{ display: "inline-block", marginTop: 8, fontSize: 13 }}
            >
              Open your live site
            </a>
          )}
        </div>
      )}


      {rollbackText && (
        <p data-testid="aurem-deploy-rollback-result" role="status"
          style={{ fontSize: 13, marginTop: 10 }}>{rollbackText}</p>
      )}

      <div data-testid="aurem-deploy-history" style={{ marginTop: 16, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
        <div style={{ fontWeight: 600, fontSize: 13 }}>Previous deploys</div>
        {history.length > 0 && (
          <div aria-hidden="true" style={{
            ...HISTORY_GRID, fontSize: 11, color: "var(--text-faint)",
            gridTemplateColumns: "minmax(72px, auto) minmax(56px, 1fr) minmax(0, auto) auto",
            marginTop: 8, paddingBottom: 4, borderBottom: "1px solid var(--border)",
          }}>
            <span>Status</span>
            <span style={{ textAlign: "center" }}>Number</span>
            <span style={{ textAlign: "right" }}>Time</span>
            <span style={{ width: 14 }} />
          </div>
        )}
        {history.length === 0 ? (
          <p style={{ fontSize: 12, color: "var(--text-faint)", margin: "4px 0 0" }}>
            No deploys yet — hit Deploy Now above.
          </p>
        ) : history.map((d, i) => {
          const rowId = d.deploy_id || `row-${i}`;
          const open = openHistoryId === rowId;
          return (
          <div key={rowId} data-testid="aurem-deploy-history-row"
            style={{ fontSize: 12, marginTop: 8 }}>
            <button type="button" data-testid="aurem-deploy-history-toggle"
              aria-expanded={open}
              aria-label={`${LABELS[d.status] || String(d.status || "unknown")} deploy details`}
              onClick={() => setOpenHistoryId(open ? null : rowId)}
              style={{
                width: "100%", padding: "4px 0", background: "none", border: "none",
                cursor: "pointer", color: "inherit", font: "inherit", textAlign: "left",
              }}>
              <span data-testid="aurem-deploy-history-columns" style={{
                ...HISTORY_GRID,
                gridTemplateColumns: "minmax(72px, auto) minmax(56px, 1fr) minmax(0, auto) auto",
              }}>
                <span data-testid="aurem-deploy-history-status" style={{
                  color: deployStatusColor(d.status), fontWeight: 600,
                  display: "inline-flex", alignItems: "center", gap: 6, whiteSpace: "nowrap",
                }}>
                  <span aria-hidden="true" style={{
                    width: 8, height: 8, borderRadius: "50%", flex: "0 0 auto",
                    background: deployStatusColor(d.status),
                  }} />
                  {LABELS[d.status] || String(d.status || "unknown")}
                </span>
                <code data-testid="aurem-deploy-history-sha" style={{
                  textAlign: "center", overflow: "hidden",
                  textOverflow: "ellipsis", whiteSpace: "nowrap",
                }}>{d.sha ? String(d.sha).slice(0, 7) : "—"}</code>
                <span data-testid="aurem-deploy-history-time" style={{
                  textAlign: "right", color: "var(--text-faint)", whiteSpace: "nowrap",
                }}>{formatDeployDate(d.created_at)}</span>
                <span aria-hidden="true" style={{
                  display: "inline-flex", color: "var(--text-faint)",
                }}>{open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}</span>
              </span>
            </button>
            {open && (
              <div data-testid="aurem-deploy-history-details" style={{
                margin: "2px 0 6px", padding: "6px 8px",
                border: "1px solid var(--border)", borderRadius: 6,
              }}>
                <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                  <code style={{ overflowWrap: "anywhere" }}>{d.sha ? String(d.sha) : "—"}</code>
                  <span style={{ color: "var(--text-faint)" }}>{formatDeployDate(d.created_at)}</span>
                </div>
                {Array.isArray(d.steps) && d.steps.length > 0 ? (
                  <ul style={{ margin: "6px 0 0", padding: 0, listStyle: "none" }}>
                    {d.steps.map((s, j) => (
                      <DeployStepRow key={j} step={s} testId="aurem-deploy-history-step" />
                    ))}
                  </ul>
                ) : (
                  <p style={{ color: "var(--text-faint)", margin: "4px 0 0" }}>No step log recorded.</p>
                )}
                {i === 0 && rollbackTarget && (
                  <div style={{ marginTop: 8, borderTop: "1px solid var(--border)", paddingTop: 8 }}>
                    {!confirmRollback ? (
                      <button type="button" className="btn-ghost"
                        data-testid="aurem-deploy-rollback"
                        style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                        disabled={rollbackBusy || running || unavailable}
                        onClick={() => setConfirmRollback(true)}>
                        Rollback to {String(rollbackTarget.sha).slice(0, 7)}
                      </button>
                    ) : (
                      <div data-testid="aurem-deploy-rollback-confirm" role="alertdialog"
                        aria-label="Confirm rollback" style={{
                          display: "grid", gridTemplateColumns: "minmax(0, 1fr) auto auto",
                          alignItems: "center", gap: 8, fontSize: 12,
                        }}>
                        <span>Roll back from <code>{String(d.sha).slice(0, 7)}</code> to
                          previous live <code>{String(rollbackTarget.sha).slice(0, 7)}</code>?
                          Your live site will change.</span>
                        <button type="button" className="btn-ghost"
                          data-testid="aurem-deploy-rollback-cancel"
                          style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                          disabled={rollbackBusy}
                          onClick={() => setConfirmRollback(false)}>
                          Cancel
                        </button>
                        <button type="button" className="btn-ghost"
                          data-testid="aurem-deploy-rollback-yes"
                          style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                          disabled={rollbackBusy}
                          onClick={() => rollbackLatest(d.sha, rollbackTarget.sha)}>
                          {rollbackBusy ? "Rolling back…" : "Yes, rollback"}
                        </button>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
          );
        })}
      </div>

      <div data-testid="aurem-deploy-secrets" style={{ marginTop: 16, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
        <div style={{ fontWeight: 600, fontSize: 13 }}>Secrets</div>
        <p style={{ fontSize: 12, color: "var(--text-faint)", margin: "4px 0 10px" }}>
          Environment variables for this project. Values stay hidden — tap
          the eye to show your saved token, or Edit to change the real value.
          Saving replaces it everywhere the project uses it.
        </p>
        {secretKeys.map((k) => (
          <div key={k}>
            {/* One grid for every row: name truncates in its own column, so
                dots/Edit/Remove land in the same place for any name length. */}
            <div data-testid="aurem-deploy-secret-row" style={{
              display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, auto) auto auto auto",
              alignItems: "center", gap: 8, fontSize: 12, padding: "6px 0",
              borderBottom: "1px solid var(--border)",
            }}>
              <code title={String(k)} style={{
                overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap",
              }}>{String(k)}</code>
              {revealedSecret?.key === k ? (
                <code data-testid="aurem-deploy-secret-revealed" title={revealedSecret.value} style={{
                  overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", maxWidth: 160,
                }}>{revealedSecret.value}</code>
              ) : (
                <span aria-hidden="true" style={{ color: "var(--text-faint)", letterSpacing: 2 }}>••••••</span>
              )}
              <button type="button" data-testid="aurem-deploy-secret-eye"
                aria-label={revealedSecret?.key === k ? `Hide ${String(k)}` : `Show ${String(k)}`}
                disabled={secretBusy || unavailable}
                onClick={() => toggleRevealSecret(k)}
                style={{
                  display: "flex", alignItems: "center", padding: 6,
                  background: "none", border: "none", cursor: "pointer",
                  color: "var(--text-faint)",
                }}>
                {revealedSecret?.key === k ? <EyeOff size={15} /> : <Eye size={15} />}
              </button>
              <button type="button" className="btn-ghost" data-testid="aurem-deploy-secret-edit"
                style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                disabled={secretBusy || unavailable || (editingSecretKey === k && !editSecretValue)}
                onClick={() => (editingSecretKey === k ? saveEditedSecret() : startEditSecret(k))}>
                {editingSecretKey === k ? "Save" : "Edit"}
              </button>
              <button type="button" className="btn-ghost" data-testid="aurem-deploy-secret-delete"
                style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                disabled={secretBusy} onClick={() => setConfirmRemoveKey(k)}>
                Remove
              </button>
            </div>
            {confirmRemoveKey === k && (
              <div data-testid="aurem-deploy-secret-remove-confirm" role="alertdialog"
                aria-label={`Remove ${String(k)}?`} style={{
                  display: "grid", gridTemplateColumns: "minmax(0, 1fr) auto auto",
                  alignItems: "center", gap: 8, padding: "8px 0", fontSize: 12,
                }}>
                <span>Remove <code>{String(k)}</code>? The project will stop
                  receiving this token. This cannot be undone.</span>
                <button type="button" className="btn-ghost" data-testid="aurem-deploy-secret-remove-cancel"
                  style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                  disabled={secretBusy} onClick={() => setConfirmRemoveKey(null)}>
                  Cancel
                </button>
                <button type="button" className="btn-ghost" data-testid="aurem-deploy-secret-remove-yes"
                  style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                  disabled={secretBusy} onClick={() => removeSecret(k)}>
                  Remove permanently
                </button>
              </div>
            )}
            {editingSecretKey === k && (
              <div style={{
                display: "grid", gridTemplateColumns: "minmax(0, 1fr) auto",
                alignItems: "center", gap: 8, padding: "8px 0",
              }}>
                <span style={{ position: "relative", display: "block", minWidth: 0 }}>
                  <input data-testid="aurem-deploy-secret-edit-value" className="input"
                    type={showEditSecretValue ? "text" : "password"} autoComplete="off"
                    value={editSecretValue} onChange={(e) => setEditSecretValue(e.target.value)}
                    placeholder={`Value for ${String(k)}`}
                    style={{ width: "100%", boxSizing: "border-box", paddingRight: 36 }} />
                  <button type="button" data-testid="aurem-deploy-secret-edit-eye"
                    aria-label={showEditSecretValue ? "Hide value" : "Show value"}
                    onClick={() => setShowEditSecretValue((v) => !v)}
                    style={{
                      position: "absolute", right: 4, top: "50%", transform: "translateY(-50%)",
                      display: "flex", alignItems: "center", padding: 6,
                      background: "none", border: "none", cursor: "pointer",
                      color: "var(--text-faint)",
                    }}>
                    {showEditSecretValue ? <EyeOff size={15} /> : <Eye size={15} />}
                  </button>
                </span>
                <button type="button" className="btn-ghost" data-testid="aurem-deploy-secret-edit-cancel"
                  style={{ padding: "4px 10px", fontSize: 11, minHeight: 28 }}
                  disabled={secretBusy}
                  onClick={() => { setEditingSecretKey(null); setEditSecretValue(""); }}>
                  Cancel
                </button>
              </div>
            )}
          </div>
        ))}
        <div style={{
          display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr) auto",
          alignItems: "center", gap: 8, marginTop: 10,
        }}>
          <input data-testid="aurem-deploy-secret-key" className="input" value={secretKeyInput}
            onChange={(e) => setSecretKeyInput(e.target.value)}
            placeholder="SECRET_NAME" style={{ minWidth: 0, boxSizing: "border-box" }} />
          <span style={{ position: "relative", display: "block", minWidth: 0 }}>
            <input data-testid="aurem-deploy-secret-value" className="input"
              type={showSecretValue ? "text" : "password"} autoComplete="off"
              value={secretValueInput} onChange={(e) => setSecretValueInput(e.target.value)}
              placeholder="value"
              style={{ width: "100%", boxSizing: "border-box", paddingRight: 36 }} />
            <button type="button" data-testid="aurem-deploy-secret-value-eye"
              aria-label={showSecretValue ? "Hide value" : "Show value"}
              onClick={() => setShowSecretValue((v) => !v)}
              style={{
                position: "absolute", right: 4, top: "50%", transform: "translateY(-50%)",
                display: "flex", alignItems: "center", padding: 6,
                background: "none", border: "none", cursor: "pointer",
                color: "var(--text-faint)",
              }}>
              {showSecretValue ? <EyeOff size={15} /> : <Eye size={15} />}
            </button>
          </span>
          <button type="button" className="btn-ghost" data-testid="aurem-deploy-secret-save"
            disabled={secretBusy || unavailable || !secretKeyInput.trim() || !secretValueInput}
            onClick={saveSecret}>
            Save secret
          </button>
        </div>
        {secretError && (
          <p data-testid="aurem-deploy-secret-error" role="alert" style={{ fontSize: 12, marginTop: 8, color: "var(--danger, #c0392b)" }}>
            {secretError}
          </p>
        )}
      </div>

      <div data-testid="aurem-deploy-domains" style={{ marginTop: 16, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
        <div style={{ fontWeight: 600, fontSize: 13, display: "flex", alignItems: "center", gap: 6 }}>
          <Globe size={13} /> Custom domain
        </div>
        <p style={{ fontSize: 12, color: "var(--text-faint)", margin: "4px 0 10px" }}>
          Use your own domain for this project. Add it, copy the DNS records
          into your DNS provider, then verify. HTTPS is automatic.
        </p>
        {domains.filter((d) => d.source === "custom").map((d) => (
          <div key={d.id || d.domain} data-testid="aurem-deploy-domain" style={{ fontSize: 12, marginBottom: 10 }}>
            <strong>{String(d.domain)}</strong>{" "}
            <span style={{ color: "var(--text-faint)" }}>{d.verified ? "verified — live" : "pending verification"}</span>
            {!d.verified && d.id && (
              <button type="button" className="btn-ghost" data-testid="aurem-deploy-domain-verify"
                style={{ marginLeft: 8, padding: "2px 8px", fontSize: 11 }}
                disabled={domainBusy} onClick={() => verifyDomain(d.id)}>
                Verify
              </button>
            )}
            {!d.verified && Array.isArray(d.dns_records) && d.dns_records.length > 0 && (
              <ul style={{ margin: "6px 0 0", paddingLeft: 18, fontFamily: "'JetBrains Mono', monospace", fontSize: 11 }}>
                {d.dns_records.map((r, i) => (
                  <li key={i}>{String(r.type)} {String(r.host)} {String(r.value)}</li>
                ))}
              </ul>
            )}
          </div>
        ))}
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <input data-testid="aurem-deploy-domain-input" className="input" value={domainInput}
            onChange={(e) => setDomainInput(e.target.value)}
            placeholder="app.example.com" style={{ flex: "1 1 220px" }} />
          <button type="button" className="btn-ghost" data-testid="aurem-deploy-domain-add"
            disabled={domainBusy || unavailable || !domainInput.trim()} onClick={addDomain}>
            Add custom domain
          </button>
        </div>
        {domainError && (
          <p data-testid="aurem-deploy-domain-error" role="alert" style={{ fontSize: 12, marginTop: 8, color: "var(--danger, #c0392b)" }}>
            {domainError}
          </p>
        )}
      </div>

      {timedOut && (
        <p data-testid="aurem-deploy-timeout" style={{ fontSize: 12, marginTop: 10, color: "var(--text-faint)" }}>
          This is taking longer than usual. We stopped checking; reload this page later to see the result.
        </p>
      )}
    </div>
  );
}
