/**
 * AuremDeployPanel.jsx — deploy a project through Aurem Deploy, from inside Ora.
 *
 * Props
 *   project { project_id, name }   the project this panel targets.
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
import { Rocket } from "lucide-react";
import { api } from "../lib/api";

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

function deployErrorMessage(e) {
  switch (e?.response?.status) {
    case 429: return "Too many deploy requests. Try again in a minute.";
    case 403: return "You don't have permission to deploy this project.";
    case 409: return "A deploy is already starting. Try again in a moment.";
    case 422: return "This project's repository can't be deployed with Aurem Deploy.";
    default: return "Couldn't start the deploy. Please try again.";
  }
}

export default function AuremDeployPanel({ project }) {
  const projectId = project?.project_id;
  const [info, setInfo] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [timedOut, setTimedOut] = useState(false);
  const runRef = useRef(0);        // bumps on project switch / unmount: stale answers are ignored
  const timerRef = useRef(null);
  const inFlightRef = useRef(false);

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
    setError("");
    setUnavailable(false);
    setTimedOut(false);
    setBusy(false);
    inFlightRef.current = false;
    if (!projectId) return undefined;
    (async () => {
      try {
        const r = await api.get(`/projects/${projectId}/deploys`);
        if (runRef.current !== run) return;
        const latest = r.data?.deploys?.[0];
        if (latest) {
          setInfo(latest);
          if (isActive(latest.status)) startPolling(latest.deploy_id, run);
        }
      } catch (e) {
        if (runRef.current !== run) return;
        if (e?.response?.status === 503) setUnavailable(true);
      }
    })();
    return () => {
      runRef.current += 1;
      stopPolling();
    };
  }, [projectId, startPolling, stopPolling]);

  async function deploy() {
    if (inFlightRef.current || unavailable || !projectId) return;
    inFlightRef.current = true;
    const run = runRef.current;
    setBusy(true);
    setError("");
    setTimedOut(false);
    try {
      const r = await api.post(`/projects/${projectId}/deploy`);
      if (runRef.current !== run) return;
      setInfo(r.data);
      if (isActive(r.data?.status) || r.data?.status === "unknown") startPolling(r.data.deploy_id, run);
    } catch (e) {
      if (runRef.current !== run) return;
      if (e?.response?.status === 503) setUnavailable(true);
      else setError(deployErrorMessage(e));
    } finally {
      inFlightRef.current = false;
      if (runRef.current === run) setBusy(false);
    }
  }

  const status = info?.status;
  const running = isActive(status);
  const steps = Array.isArray(info?.steps) ? info.steps : [];

  return (
    <div className="card" data-testid="aurem-deploy-panel" style={{ padding: 16, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, justifyContent: "space-between", flexWrap: "wrap" }}>
        <div>
          <div style={{ fontWeight: 600, fontSize: 14 }}>Deploy with Aurem Deploy</div>
          <div style={{ fontSize: 12, color: "var(--text-faint)" }}>
            Builds your repository and gives you a live link. Takes a few minutes.
          </div>
        </div>
        <button
          data-testid="aurem-deploy-button"
          className="btn-primary"
          onClick={deploy}
          disabled={busy || running || unavailable}
        >
          <Rocket size={14} style={{ marginRight: 6 }} />
          {busy ? "Starting…" : running ? "Deploying…" : "Deploy"}
        </button>
      </div>

      {unavailable && (
        <p data-testid="aurem-deploy-unavailable" style={{ fontSize: 12, marginTop: 10, color: "var(--text-faint)" }}>
          Deploying isn't available right now.
        </p>
      )}

      {error && (
        <p data-testid="aurem-deploy-error" role="alert" style={{ fontSize: 12, marginTop: 10, color: "var(--danger, #c0392b)" }}>
          {error}
        </p>
      )}

      {info && (
        <div style={{ marginTop: 12 }}>
          <div data-testid="aurem-deploy-status" style={{ fontSize: 13 }}>
            Status: <strong>{LABELS[status] || "Checking status…"}</strong>
          </div>
          {info.degraded && (
            <div data-testid="aurem-deploy-degraded" style={{ fontSize: 11, color: "var(--text-faint)" }}>
              Status is read from the deploy history (limited view).
            </div>
          )}
          {steps.length > 0 && (
            <ul style={{ margin: "8px 0 0", paddingLeft: 18, fontSize: 12 }}>
              {steps.map((s, i) => (
                <li key={i} data-testid="aurem-deploy-step">
                  {String(s?.name ?? "")} — {String(s?.status ?? "")}
                </li>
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

      {timedOut && (
        <p data-testid="aurem-deploy-timeout" style={{ fontSize: 12, marginTop: 10, color: "var(--text-faint)" }}>
          This is taking longer than usual. We stopped checking; reload this page later to see the result.
        </p>
      )}
    </div>
  );
}
