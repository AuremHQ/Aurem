/**
 * CostConfirmCard — "Kharcha" screen. Shown BEFORE any work starts when the
 * backend answers 409 cost_cap_confirm_needed. Numbers come from the server's
 * estimate; nothing here computes a price. Everything is rendered as text.
 */
import React from "react";

const n = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const int = (v) => (n(v) === null ? "—" : Math.round(v).toLocaleString("en-US"));
const usd = (v, d = 4) => (n(v) === null ? "—" : `$${v.toFixed(d)}`);

function sourceLabel(src) {
  if (src === "heuristic_not_measured") return "andaz, naapa nahi";
  const m = /^measured_median_of_(\d+)$/.exec(typeof src === "string" ? src : "");
  return m ? `pichhle ${m[1]} kaam ka median` : "andaz";
}

export default function CostConfirmCard({ gate, busy = false, onConfirm, onCancel }) {
  const g = gate && typeof gate === "object" ? gate : {};
  const e = g.estimate && typeof g.estimate === "object" ? g.estimate : {};
  const screen = typeof g.screen === "string" ? g.screen : "";
  const btn = { padding: "8px 14px", borderRadius: 8, cursor: busy ? "default" : "pointer" };
  return (
    <div
      data-testid="cost-confirm-card"
      role="alertdialog"
      aria-label="Kharcha"
      style={{
        padding: "10px 12px", borderRadius: 8, marginBottom: 10,
        border: "1px solid var(--border)", background: "var(--panel-2)", color: "var(--text)",
      }}
    >
      <div style={{ fontWeight: 700, marginBottom: 6 }}>Kaam shuru karne se pehle kharcha</div>
      <div data-testid="cost-confirm-numbers" style={{ lineHeight: 1.6 }}>
        <div>Anumaan: ~{int(e.tokens)} tokens (~{usd(e.usd)}) — {sourceLabel(e.source)}</div>
        <div>Hadd: {int(e.cap_tokens)} tokens ({usd(e.cap_usd)}). Isse upar kaam ruk jayega.</div>
        <div>Wallet se: {int(e.wallet_tokens)} tokens</div>
        {n(g.limit_usd) !== null && <div>Aapki confirm-hadd: {usd(g.limit_usd, 2)}</div>}
      </div>
      {screen && (
        <pre data-testid="cost-confirm-screen" style={{
          whiteSpace: "pre-wrap", margin: "8px 0 0", fontSize: 12, color: "var(--text-dim)",
        }}>{screen}</pre>
      )}
      <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 10 }}>
        <button type="button" data-testid="cost-confirm-no" onClick={onCancel} disabled={busy}
          style={{ ...btn, border: "1px solid var(--border)", background: "transparent", color: "var(--text-dim)" }}>
          Nahi
        </button>
        <button type="button" data-testid="cost-confirm-yes" onClick={onConfirm} disabled={busy}
          style={{ ...btn, border: "none", background: "#FF6608", color: "#0A0A0A", fontWeight: 700 }}>
          Haan, shuru karo
        </button>
      </div>
    </div>
  );
}
