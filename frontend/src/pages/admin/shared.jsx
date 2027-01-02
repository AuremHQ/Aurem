// UI pieces shared by the admin console and its lazy-loaded tabs. They live
// outside Admin.jsx because a tab importing from Admin.jsx, which imports the
// tab, is a circular dependency.
import React from "react";

export const fmtMoney = (n) => `$${(n || 0).toFixed(2)}`;
// Iter 212m-96 — accept BOTH numeric epoch seconds AND ISO date strings.
// Backend returns ISO strings for newer users (Iter 211+) and Unix epoch
// numbers for legacy rows. Either way we normalize to epoch seconds.
export const ago = (v) => {
  if (v == null || v === "") return "—";
  let sec;
  if (typeof v === "number") {
    sec = v;
  } else {
    const t = new Date(v).getTime();
    if (isNaN(t)) return "—";
    sec = Math.floor(t / 1000);
  }
  const s = Math.floor(Date.now() / 1000 - sec);
  if (s < 0) return "—";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
};

export const STATUS_COLOR = {
  done: "var(--ok)",
  failed: "var(--danger)",
  running: "var(--accent-2)",
  queued: "var(--text-faint)",
  active: "var(--ok)",
  suspended: "var(--danger)",
};

export function Badge({ children, color }) {
  return (
    <span style={{
      display: "inline-block", padding: "2px 8px",
      fontSize: 10, letterSpacing: "0.05em",
      fontFamily: "'JetBrains Mono', monospace",
      background: "var(--bg-elev)",
      border: `1px solid ${color || "var(--border)"}`,
      borderRadius: 4, color: color || "var(--text-dim)",
    }}>
      {children}
    </span>
  );
}

export function Card({ children, style, ...rest }) {
  return (
    <div style={{
      background: "var(--panel-2)",
      border: "1px solid var(--border)",
      borderRadius: 4,
      ...style,
    }} {...rest}>
      {children}
    </div>
  );
}

export function MCard({ label, value, sub, accent }) {
  return (
    <Card style={{ padding: "14px 16px" }}>
      <div style={{ fontSize: 10, letterSpacing: "0.1em",
                     color: "var(--text-faint)", textTransform: "uppercase" }}>
        {label}
      </div>
      <div style={{ fontSize: 26, fontWeight: 600, marginTop: 6,
                     color: accent || "var(--text)",
                     fontFamily: "'JetBrains Mono', monospace" }}>
        {value}
      </div>
      {sub && <div style={{ fontSize: 11, marginTop: 4, color: "var(--text-faint)" }}>{sub}</div>}
    </Card>
  );
}

export function Table({ cols, rows, onRowClick }) {
  if (!rows || rows.length === 0) {
    return <div style={{ padding: 24, textAlign: "center", fontSize: 12, color: "var(--text-faint)" }}>
      No data yet.
    </div>;
  }
  return (
    <div className="aurem-table-wrap">
      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12, minWidth: 560 }}>
      <thead>
        <tr>{cols.map((c, i) => (
          <th key={i} style={{
            textAlign: "left", padding: "8px 12px", fontSize: 10,
            color: "var(--text-faint)", textTransform: "uppercase",
            letterSpacing: "0.1em", borderBottom: "1px solid var(--border)",
            background: "var(--bg-elev)", whiteSpace: "nowrap",
          }}>{c}</th>
        ))}</tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={i}
              onClick={onRowClick ? () => onRowClick(i) : undefined}
              style={{ cursor: onRowClick ? "pointer" : "default" }}
              onMouseEnter={(e) => onRowClick && (e.currentTarget.style.background = "var(--bg-elev)")}
              onMouseLeave={(e) => onRowClick && (e.currentTarget.style.background = "")}>
            {r.map((cell, j) => (
              <td key={j} style={{ padding: "10px 12px",
                                    borderBottom: "1px solid var(--border)",
                                    verticalAlign: "middle" }}>
                {cell}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
    </div>
  );
}
