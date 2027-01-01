// Health tiles shown on the admin Overview and Architecture tabs.
import React, { useState, useEffect, useCallback } from "react";
import { api } from "../../lib/api";
import { TimeoutState } from "../../components/ui-states/UiStates.jsx";
import { Badge, Card } from "./shared";

// Session G · Item 3 — Cron-death dashboard tile.
// Reads `supervised_tasks: {supervised_count, alive[], dead[]}` from
// the public `/api/health` payload (same field the founder can curl).
// Green + count when all crons alive; red + list of dead names when
// any long-lived cron silently terminated since pod boot. Guard 20
// already opens an incident row for each — this tile just surfaces
// the postmortem list at a glance instead of requiring a curl.
export function SupervisedTasksTile() {
  const [d, setD] = useState(null);
  const [timedOut, setTimedOut] = useState(false);
  const load = useCallback(() => {
    setTimedOut(false);
    fetch(`/api/health`, {
      signal: AbortSignal.timeout(5000),
    })
      .then((r) => r.json())
      .then((j) => setD(j.supervised_tasks || null))
      .catch((e) => {
        if (e?.name === "TimeoutError") setTimedOut(true);
      });
  }, []);
  useEffect(() => {
    load();
    // Refresh every 30s so a fresh death appears without a page reload.
    const id = setInterval(load, 30000);
    return () => clearInterval(id);
  }, [load]);
  if (timedOut && !d) return <TimeoutState referenceId="supervised-tasks" onCheckStatus={load} />;
  if (!d) return null;
  const dead = d.dead || [];
  const alive = d.alive || [];
  const total = d.supervised_count ?? (alive.length + dead.length);
  const hasDead = dead.length > 0;
  return (
    <div data-testid="supervised-tasks-tile" style={{ marginTop: 22 }}>
      <h3 style={{ fontSize: 12, letterSpacing: "0.1em",
        textTransform: "uppercase", color: "var(--text-faint)",
        margin: "0 0 8px" }}>Supervised background tasks</h3>
      <Card style={{ padding: 16 }}>
        <div style={{ display: "flex", alignItems: "baseline", gap: 14,
                       flexWrap: "wrap" }}>
          <div
            data-testid="supervised-tasks-status"
            style={{ fontSize: 22, fontWeight: 700,
              color: hasDead ? "var(--danger)" : "var(--ok)",
              fontFamily: "'JetBrains Mono', monospace",
              textTransform: "uppercase" }}
          >
            {alive.length}/{total} alive
          </div>
          <div style={{ fontSize: 11, color: "var(--text-faint)",
                          lineHeight: 1.8 }}>
            {hasDead
              ? `${dead.length} cron${dead.length === 1 ? "" : "s"} silently terminated since boot — Guard 20 incident row opened for each.`
              : "every long-lived cron is running normally."}
          </div>
        </div>
        {hasDead && (
          <div data-testid="supervised-tasks-dead-list"
                style={{ marginTop: 12, display: "flex",
                          flexDirection: "column", gap: 6 }}>
            {dead.map((row) => (
              <div key={row.name}
                    data-testid={`supervised-task-dead-${row.name}`}
                    style={{ display: "flex", alignItems: "center",
                              gap: 10, flexWrap: "wrap", fontSize: 12,
                              fontFamily: "'JetBrains Mono', monospace" }}>
                <Badge color="var(--danger)">DEAD</Badge>
                <b style={{ color: "var(--danger)" }}>{row.name}</b>
                <span style={{ color: "var(--text-faint)" }}>
                  {row.reason === "exception"
                    ? `${row.exc_type || "Exception"}: ${row.exc_msg || ""}`
                    : row.reason === "silent_completion"
                    ? "silent completion (cron returned without looping)"
                    : row.reason}
                </span>
                {row.died_at_iso && (
                  <span style={{ color: "var(--text-faint)",
                                    fontSize: 10 }}>
                    · died {row.died_at_iso}
                  </span>
                )}
              </div>
            ))}
          </div>
        )}
        {!hasDead && alive.length > 0 && (
          <div style={{ marginTop: 10, display: "flex", flexWrap: "wrap",
                          gap: 6 }}>
            {alive.map((name) => (
              <Badge key={name} color="var(--ok)"
                      data-testid={`supervised-task-alive-${name}`}>
                {name}
              </Badge>
            ))}
          </div>
        )}
      </Card>
    </div>
  );
}

// Iter 350 — Loop intent-gate observability tile. Exported for tests.
export function IntentGateTile() {
  const [d, setD] = useState(null);
  useEffect(() => {
    api.get("/loop/intent-stats?hours=24").then((r) => setD(r.data)).catch(() => {});
  }, []);
  if (!d) return null;
  const t = d.totals || {};
  const maxBar = Math.max(1, ...(d.hourly || []).map(
    (h) => (h.chat_redirect || 0) + (h.loop_triggered || 0)));
  return (
    <div data-testid="intent-gate-tile" style={{ marginBottom: 18 }}>
      <h3 style={{ fontSize: 12, letterSpacing: "0.1em",
        textTransform: "uppercase", color: "var(--text-faint)",
        margin: "0 0 8px" }}>Loop Intent Gate · last 24h</h3>
      <Card style={{ padding: 16 }}>
        <div style={{ display: "flex", alignItems: "baseline", gap: 14, flexWrap: "wrap" }}>
          <div data-testid="intent-gate-redirect-rate"
            style={{ fontSize: 26, fontWeight: 700,
                     color: "var(--ok)",
                     fontFamily: "'JetBrains Mono', monospace" }}>
            {d.redirect_rate == null ? "—" : `${Math.round(d.redirect_rate * 100)}%`}
          </div>
          <div style={{ fontSize: 11, color: "var(--text-faint)", lineHeight: 1.8 }}>
            <span data-testid="intent-gate-totals">
              chat redirects {t.chat_redirect ?? 0} · loops triggered {t.loop_triggered ?? 0}
              {" · "}
              <span style={{ color: (t.timeout_failed || 0) > 0 ? "var(--danger)" : "inherit" }}>
                plan timeouts {t.timeout_failed ?? 0}
              </span>
            </span>
          </div>
          <div style={{ marginLeft: "auto", display: "flex", gap: 2, alignItems: "flex-end", height: 22 }}>
            {(d.hourly || []).map((h, i) => {
              const total = (h.chat_redirect || 0) + (h.loop_triggered || 0);
              return (
                <div key={i}
                  title={`${h.hour_key}Z — chat ${h.chat_redirect || 0} · loop ${h.loop_triggered || 0} · timeout ${h.timeout_failed || 0}`}
                  style={{
                    width: 5,
                    height: Math.max(2, Math.round((total / maxBar) * 22)),
                    background: (h.timeout_failed || 0) > 0 ? "var(--danger)"
                              : total === 0 ? "var(--text-faint)"
                              : "var(--ok)",
                    opacity: total === 0 ? 0.25 : 0.9,
                  }} />
              );
            })}
          </div>
        </div>
      </Card>
    </div>
  );
}

// Iter 331 · PRD #3-e — ORA learning-health tile. Exported for tests.
export function LearningHealthTile() {
  const [d, setD] = useState(null);
  useEffect(() => {
    api.get("/admin/learning-health").then((r) => setD(r.data)).catch(() => {});
  }, []);
  if (!d) return null;
  const color = d.status === "green" ? "var(--ok)"
              : d.status === "empty" ? "var(--text-faint)"
              : "var(--danger)";
  const brain = d.brain || {};
  const patterns = d.patterns || {};
  const council = d.council_logs || {};
  const canary = d.canary || {};
  return (
    <div data-testid="learning-health-tile" style={{ marginBottom: 18 }}>
      <h3 style={{ fontSize: 12, letterSpacing: "0.1em",
        textTransform: "uppercase", color: "var(--text-faint)",
        margin: "0 0 8px" }}>ORA Learning Health</h3>
      <Card style={{ padding: 16 }}>
        <div style={{ display: "flex", alignItems: "baseline", gap: 14, flexWrap: "wrap" }}>
          <div
            data-testid="learning-health-status"
            style={{ fontSize: 22, fontWeight: 700, color,
                     fontFamily: "'JetBrains Mono', monospace",
                     textTransform: "uppercase" }}
          >
            {d.status}
          </div>
          <div style={{ fontSize: 11, color: "var(--text-faint)", lineHeight: 1.8 }}>
            <span data-testid="learning-health-brain">
              brains {brain.count ?? 0}
              {brain.age_hours != null
                ? ` · last write ${brain.age_hours}h ago (${brain.project_id || "—"})`
                : " · never written"}
            </span>
            {" · "}
            <span data-testid="learning-health-patterns">
              patterns {patterns.count ?? 0}
            </span>
            {" · "}
            <span data-testid="learning-health-council">
              council logs {council.count ?? 0} ({council.last_24h ?? 0} in 24h)
            </span>
          </div>
          <div style={{ marginLeft: "auto", display: "flex", gap: 8, flexWrap: "wrap" }}>
            <Badge color={canary.enabled ? "var(--ok)" : "var(--text-faint)"}>
              canary · {canary.enabled ? "ON" : "OFF"}
              {canary.last_run ? " · ran" : " · no runs yet"}
            </Badge>
            <Badge color={d.eval_cron_enabled ? "var(--ok)" : "var(--text-faint)"}>
              eval cron · {d.eval_cron_enabled ? "ON" : "OFF"}
            </Badge>
            {d.learning_disabled_flag && (
              <Badge color="var(--danger)">ORA_LEARNING_DISABLED=1</Badge>
            )}
          </div>
        </div>
      </Card>
    </div>
  );
}
