/**
 * CostActualLine — "Kharcha" after the work: estimate vs actual, from the
 * backend's task.brief_actual (services/task_brief.actual_vs_estimate).
 * Display only. Unknown values stay "NOT MEASURED" and are never shown as 0.
 * Renders nothing when the task has no brief_actual (TASK_BRIEF flag was off).
 */
import React from "react";

const NA = "NOT MEASURED";
const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const int = (v) => (num(v) === null ? null : Math.round(v).toLocaleString("en-US"));

export default function CostActualLine({ task, taskId }) {
  const a = task?.brief_actual;
  if (!a || typeof a !== "object" || Array.isArray(a)) return null;
  const est = int(a.estimate_tokens);
  const act = int(a.actual_tokens);
  const diff = num(a.diff_pct);
  const usd = num(a.actual_usd) !== null && a.actual_usd >= 0 ? `$${a.actual_usd.toFixed(4)}` : null;
  const measured = act !== null && a.actual_tokens !== NA;
  const within = a.within_cap === true ? "hadd ke andar" : a.within_cap === false ? "hadd se upar" : null;
  return (
    <div
      data-testid="cost-actual-line"
      data-task-id={taskId || undefined}
      style={{ marginTop: 6, fontSize: 11, color: "var(--text-dim)" }}
    >
      Kharcha: anumaan {est ?? "—"} tokens
      {measured ? (
        <>
          {" · "}asli {act} tokens
          {diff !== null && ` (${diff >= 0 ? "+" : ""}${diff.toFixed(1)}%)`}
          {usd && ` · ${usd}`}
          {within && ` · ${within}`}
        </>
      ) : (
        <>{" · "}asli kharcha naapa nahi gaya</>
      )}
    </div>
  );
}
