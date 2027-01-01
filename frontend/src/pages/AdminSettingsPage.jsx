/**
 * pages/AdminSettingsPage.jsx — Admin "Settings" tab.
 *
 * 2026-08-27 · Admin Compact M6 — extracted verbatim from Admin.jsx's
 * inline SettingsPage() plus its 4 private config sub-cards
 * (StripeApiKeyCard, StripePriceIdsCard, GitHubAppConfigCard,
 * ThinkingHintsConfigCard) — together the single largest chunk in the
 * admin panel (~1000 lines) — so this tab code-splits into its own
 * chunk instead of always shipping in the main bundle. Behavior is
 * unchanged; only the module boundary moved.
 */
import React, { useState, useEffect } from "react";
import { Brain, Cpu } from "lucide-react";
import { api } from "../lib/api";
import { toast } from "../components/Toast";
import { ErrorState, SuccessState, WarningState } from "../components/ui-states/UiStates.jsx";
import AuremAdminPanel from "../components/AuremAdminPanel";
import AdminThinkingHints from "../components/AdminThinkingHints";
import TwoFactorCard from "../components/TwoFactorCard";
import { sanitizeErrorMessage } from "../lib/sanitizeError";
import { Card, Badge } from "./admin/shared";

export default function AdminSettingsPage() {
  const [s, setS] = useState(null);
  const [busy, setBusy] = useState(false);
  const [upgrading, setUpgrading] = useState(null);  // tier id while in flight
  useEffect(() => {
    api.get("/admin/settings").then((r) => setS(r.data)).catch(() => {});
    // After Stripe redirect, poll status once
    const params = new URLSearchParams(window.location.search);
    const sid = params.get("session_id");
    if (sid) {
      api.get(`/payments/status/${sid}`).then((r) => {
        if (r.data.payment_status === "paid") {
          toast({ message: `Upgraded to ${r.data.tier} ✓`, kind: "success" });
        } else {
          toast({ message: `Payment ${r.data.payment_status}`, kind: "info" });
        }
        window.history.replaceState({}, "", "/admin");
      }).catch(() => {});
    }
  }, []);

  function upgrade(tier) {
    setUpgrading(tier);
    api.post("/payments/checkout", {
      tier,
      origin_url: window.location.origin,
    })
      .then((r) => { window.location.href = r.data.url; })
      .catch((e) => {
        toast({ message: e?.response?.data?.detail || "Could not start checkout", kind: "error" });
        setUpgrading(null);
      });
  }

  if (!s) return <div style={{ padding: 24, color: "var(--text-faint)" }}>Loading…</div>;

  async function save() {
    setBusy(true);
    try {
      await api.post("/admin/settings", s);
      toast({ message: "Settings saved", kind: "success" });
    } catch (e) {
      toast({ message: e?.response?.data?.detail || "Save failed", kind: "error" });
    } finally { setBusy(false); }
  }

  return (
    <div style={{ padding: 24, maxWidth: 960 }}>
      <h3 style={{ fontSize: 13, margin: "0 0 14px" }}>Upgrade your plan</h3>

      {/* Monthly (4 tiers: Free is display-only, Starter/Pro/Team are clickable) */}
      <div style={{ fontSize: 11, color: "var(--text-faint)",
                     textTransform: "uppercase", letterSpacing: ".08em",
                     margin: "0 0 8px" }}>Monthly</div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)",
                     gap: 10, marginBottom: 18 }}>
        {[
          { id: "free",    label: "Free",    price: "$0/mo",  clickable: false },
          { id: "starter", label: "Starter", price: "$9/mo",  clickable: true  },
          { id: "pro",     label: "Pro",     price: "$19/mo", clickable: true  },
          { id: "team",    label: "Team",    price: "$49/mo", clickable: true  },
        ].map((p) => (
          <Card key={p.id} style={{ padding: 14 }}>
            <div style={{ fontSize: 14, fontWeight: 600 }}>{p.label}</div>
            <div style={{ fontSize: 11, color: "var(--text-faint)",
                          marginBottom: 10 }}>{p.price}</div>
            {p.clickable ? (
              <button
                data-testid={`upgrade-${p.id}`}
                onClick={() => upgrade(p.id)}
                disabled={upgrading === p.id}
                className="btn-primary"
                style={{ width: "100%" }}>
                {upgrading === p.id ? "redirecting…" : `Upgrade → ${p.label}`}
              </button>
            ) : (
              <button
                disabled
                className="btn-primary"
                style={{ width: "100%", opacity: 0.4, cursor: "not-allowed" }}>
                Current baseline
              </button>
            )}
          </Card>
        ))}
      </div>

      {/* Annual (3 tiers, 20% discount) */}
      <div style={{ fontSize: 11, color: "var(--text-faint)",
                     textTransform: "uppercase", letterSpacing: ".08em",
                     margin: "0 0 8px" }}>Annual · 20% off</div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)",
                     gap: 10, marginBottom: 20 }}>
        {[
          { id: "starter_annual", label: "Starter", price: "$86.40/yr"  },
          { id: "pro_annual",     label: "Pro",     price: "$182.40/yr" },
          { id: "team_annual",    label: "Team",    price: "$470.40/yr" },
        ].map((p) => (
          <Card key={p.id} style={{ padding: 14 }}>
            <div style={{ fontSize: 14, fontWeight: 600 }}>{p.label}</div>
            <div style={{ fontSize: 11, color: "var(--text-faint)",
                          marginBottom: 10 }}>{p.price}</div>
            <button
              data-testid={`upgrade-${p.id}`}
              onClick={() => upgrade(p.id)}
              disabled={upgrading === p.id}
              className="btn-primary"
              style={{ width: "100%" }}>
              {upgrading === p.id ? "redirecting…" : `Upgrade → ${p.label} annual`}
            </button>
          </Card>
        ))}
      </div>

      <h3 style={{ fontSize: 13, margin: "20px 0 14px" }}>Token limits per plan</h3>
      {["free", "starter", "pro", "team"].map((plan) => (
        <div key={plan} style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 10 }}>
          <span style={{ width: 80, textTransform: "capitalize", fontSize: 12 }}>{plan}</span>
          <input
            data-testid={`admin-limit-${plan}`}
            type="number" className="input"
            value={s.token_limits?.[plan] || 0}
            onChange={(e) => setS({
              ...s, token_limits: { ...s.token_limits, [plan]: +e.target.value }
            })} />
        </div>
      ))}
      <h3 style={{ fontSize: 13, margin: "20px 0 14px" }}>Pricing ($/mo)</h3>
      {["free", "starter", "pro", "team"].map((plan) => (
        <div key={plan} style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 10 }}>
          <span style={{ width: 80, textTransform: "capitalize", fontSize: 12 }}>{plan}</span>
          <input
            data-testid={`admin-price-${plan}`}
            type="number" className="input"
            value={s.pricing?.[plan] || 0}
            onChange={(e) => setS({
              ...s, pricing: { ...s.pricing, [plan]: +e.target.value }
            })} />
        </div>
      ))}
      <button
        data-testid="admin-settings-save"
        onClick={save} disabled={busy}
        className="btn-primary" style={{ marginTop: 14 }}>
        {busy ? "Saving…" : "Save settings"}
      </button>

      {/* Iter 212m-20 — Admin 2FA enrollment card. Place this BEFORE
          the Stripe card so a brand-new admin is nudged toward the
          security best practice first. */}
      <TwoFactorCard />

      {/* R3 P1-1 (overnight round) — personal /ora quick-access PIN,
          additive to the shared ORA_QUICK_PIN env secret. Lets a
          second admin/founder log in at /ora with their OWN PIN
          instead of a secret they all share. */}
      <PersonalOraPinCard />

      {/* Iter 191 — Stripe API key card with edit/save + live ping
          (green/red status light, account info, error reason). */}
      <StripeApiKeyCard />
      <StripePriceIdsCard />
      <GitHubAppConfigCard />

      {/* 2026-08-27 — Admin self-serve LLM provider settings. Any
          model/vendor (Qwen, Qwen-VL, Gemini, OpenAI...) becomes a
          data entry here — zero code, zero deploy, zero restart.
          Feeds ORA Chat's chat/vision roles; falls back to env
          (LLM_BASE_URL/LLM_API_KEY/LLM_MODEL) when nothing's active. */}
      <LlmSettingsCard />

      {/* 2026-09-10 — founder-reported bug: the Admin ORA Chat's
          daily token cap was a hardcoded env var with no way to edit
          it here, unrelated to the $ balance shown in that chat's
          header — hitting it while $ balance was fine looked like a
          bug. Editable now, same "wins over env var, no restart"
          pattern as the provider configs above. */}
      <OraChatLimitsCard />

      {/* 2026-09-10 — ORA Chat "Video generation" mode (Deepgram
          Aura-2 TTS + RunPod MuseTalk lip-sync). Deepgram/RunPod keys
          live in Mongo (Fernet-encrypted, same store as the LLM
          provider configs), never in backend/.env — paste once here,
          the pipeline picks them up immediately. */}
      <VideoPipelineKeysCard />

      {/* Iter 158 — thinking-hint manager (tier-aware upsell pills
          shown next to the chat spinner). Full CRUD + global toggle
          + delay slider. */}
      <ThinkingHintsConfigCard />
      <AdminThinkingHints />

      {/* Iter 195 — ORA Council moved into Settings (was its own
          sidebar tab). Council settings live alongside other admin
          tunables (Stripe key, thinking hints) so configuration
          surfaces are in one place. */}
      <div style={{ marginTop: 28, paddingTop: 20,
                     borderTop: "1px solid var(--line, rgba(255,255,255,0.06))" }}>
        <h3 style={{ fontSize: 13, margin: "0 0 14px",
                      display: "flex", alignItems: "center", gap: 8 }}>
          <Brain size={14} style={{ color: "var(--accent, #ff8a2a)" }} />
          ORA Council
        </h3>
        <AuremAdminPanel />
      </div>
    </div>
  );
}

// ─── Iter 191 — Stripe API key card ──────────────────────────────────
// Live status indicator (green = key verified via Account.retrieve,
// red = the exact reason returned by Stripe). Edit/Save flow validates
// the new key BEFORE persisting so a broken key can never overwrite a
// working one.
function StripeApiKeyCard() {
  const [data, setData] = useState(null);
  const [editing, setEditing] = useState(false);
  const [newKey, setNewKey] = useState("");
  const [saving, setSaving] = useState(false);

  async function refresh() {
    try {
      const r = await api.get("/admin/stripe-config");
      setData(r.data);
    } catch (e) {
      setData({ configured: false, status: "error",
                error: e?.response?.data?.detail || "Could not load Stripe config" });
    }
  }

  useEffect(() => { refresh(); }, []);

  async function save() {
    if (!newKey.trim()) return;
    setSaving(true);
    try {
      await api.post("/admin/stripe-config", { api_key: newKey.trim() });
      toast({ message: "Stripe key validated & saved ✓", kind: "success" });
      setNewKey("");
      setEditing(false);
      await refresh();
    } catch (e) {
      toast({
        message: e?.response?.data?.detail || "Validation failed",
        kind: "error",
      });
    } finally { setSaving(false); }
  }

  if (!data) {
    return (
      <Card style={{ padding: 18, marginTop: 24 }}>
        <div style={{ color: "var(--text-faint)", fontSize: 12 }}>
          Loading Stripe status…
        </div>
      </Card>
    );
  }

  const ok = data.status === "ok";
  const dot = ok ? "#22c55e" : "#ef4444";
  const dotShadow = ok ? "rgba(34,197,94,0.35)" : "rgba(239,68,68,0.35)";
  const acct = data.account || {};

  return (
    <Card style={{ padding: 18, marginTop: 24 }} data-testid="admin-stripe-card">
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between",
                    marginBottom: 12, gap: 10 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <span
            data-testid="admin-stripe-status-dot"
            style={{
              width: 12, height: 12, borderRadius: "50%",
              background: dot,
              boxShadow: `0 0 0 4px ${dotShadow}, 0 0 12px ${dot}`,
              animation: ok ? "pulseDot 2.4s ease-in-out infinite" : "none",
              flexShrink: 0,
            }}
          />
          <h3 style={{ fontSize: 13, margin: 0 }}>Stripe API key</h3>
          {data.mode && data.mode !== "unknown" && (
            <Badge color={data.mode === "live" ? "var(--ok)" : "var(--warn)"}>
              {data.mode}
            </Badge>
          )}
          {data.source && (
            <span style={{ fontSize: 10, color: "var(--text-faint)",
                            fontFamily: "'JetBrains Mono', monospace",
                            textTransform: "uppercase", letterSpacing: "0.06em" }}>
              source: {data.source}
            </span>
          )}
        </div>
        {!editing && (
          <button
            data-testid="admin-stripe-edit"
            className="btn-secondary"
            style={{ fontSize: 12, padding: "6px 14px" }}
            onClick={() => { setNewKey(""); setEditing(true); }}
          >
            Edit
          </button>
        )}
      </div>

      {!editing && (
        <>
          {ok ? (
            <div data-testid="admin-stripe-ok"
                 style={{
                   padding: "10px 12px", marginBottom: 8,
                   background: "rgba(34,197,94,0.06)",
                   border: "1px solid rgba(34,197,94,0.18)",
                   borderRadius: 8,
                   fontSize: 12, color: "#86efac",
                   fontFamily: "'JetBrains Mono', monospace",
                 }}>
              ● Connected — sk_{data.mode}_…{data.last4}
            </div>
          ) : (
            <div data-testid="admin-stripe-err"
                 style={{
                   padding: "10px 12px", marginBottom: 8,
                   background: "rgba(239,68,68,0.06)",
                   border: "1px solid rgba(239,68,68,0.2)",
                   borderRadius: 8,
                   fontSize: 12, color: "#fca5a5",
                   lineHeight: 1.5,
                 }}>
              <div style={{ fontWeight: 600, marginBottom: 4 }}>● Not working</div>
              <div style={{ fontFamily: "'JetBrains Mono', monospace", fontSize: 11 }}>
                {data.error || "Unknown error"}
              </div>
            </div>
          )}

          {ok && (
            <div style={{ display: "grid", gridTemplateColumns: "120px 1fr",
                          gap: "6px 14px", fontSize: 11,
                          color: "var(--text-faint)",
                          fontFamily: "'JetBrains Mono', monospace",
                          marginTop: 4 }}>
              <span>Account</span><span style={{ color: "var(--text)" }}>{acct.id || "—"}</span>
              <span>Business</span><span style={{ color: "var(--text)" }}>{acct.business_name || "—"}</span>
              <span>Email</span><span style={{ color: "var(--text)" }}>{acct.email || "—"}</span>
              <span>Country</span><span style={{ color: "var(--text)" }}>{acct.country || "—"}</span>
              <span>Charges</span>
              <span style={{ color: acct.charges_enabled ? "var(--ok)" : "var(--danger)" }}>
                {acct.charges_enabled ? "enabled" : "disabled"}
              </span>
              <span>Payouts</span>
              <span style={{ color: acct.payouts_enabled ? "var(--ok)" : "var(--danger)" }}>
                {acct.payouts_enabled ? "enabled" : "disabled"}
              </span>
            </div>
          )}
        </>
      )}

      {editing && (
        <div style={{ marginTop: 8 }}>
          <label style={{ fontSize: 11, color: "var(--text-faint)",
                          display: "block", marginBottom: 6,
                          fontFamily: "'JetBrains Mono', monospace",
                          textTransform: "uppercase", letterSpacing: "0.08em" }}>
            Paste new key (sk_live_… or sk_test_…)
          </label>
          <input
            data-testid="admin-stripe-key-input"
            className="input"
            type="password"
            value={newKey}
            onChange={(e) => setNewKey(e.target.value)}
            placeholder="sk_live_……"
            autoFocus
            style={{ width: "100%", fontFamily: "'JetBrains Mono', monospace",
                     fontSize: 12 }}
          />
          <div style={{ marginTop: 10, display: "flex", gap: 8 }}>
            <button
              data-testid="admin-stripe-save"
              className="btn-primary"
              onClick={save}
              disabled={saving || !newKey.trim()}
              style={{ fontSize: 12 }}>
              {saving ? "Validating with Stripe…" : "Save"}
            </button>
            <button
              data-testid="admin-stripe-cancel"
              className="btn-secondary"
              onClick={() => { setEditing(false); setNewKey(""); }}
              disabled={saving}
              style={{ fontSize: 12 }}>
              Cancel
            </button>
          </div>
          <div style={{ marginTop: 10, fontSize: 10, color: "var(--text-faint)",
                        lineHeight: 1.5 }}>
            Key is validated via a live <code>Account.retrieve()</code> call
            before saving. If Stripe rejects it, nothing is persisted and the
            old key keeps working.
          </div>
        </div>
      )}

      <style>{`
        @keyframes pulseDot {
          0%, 100% { box-shadow: 0 0 0 4px ${dotShadow}, 0 0 12px ${dot}; }
          50%      { box-shadow: 0 0 0 8px ${dotShadow}, 0 0 18px ${dot}; }
        }
      `}</style>
    </Card>
  );
}

// ─── Session-fork · 2026-02-09 — Stripe Price IDs card ────────────────
// Multi-worker split-brain fix. All 6 price IDs live in Mongo
// (admin_settings._id="stripe_price_ids") and are hydrated into every
// worker at boot. This UI is the ONLY correct place to rotate prices —
// env-panel edits require a full pod recycle and race between workers.
const PRICE_PLAN_LABELS = [
  { id: "starter",        label: "Starter",         interval: "month" },
  { id: "pro",            label: "Pro",             interval: "month" },
  { id: "team",           label: "Team",            interval: "month" },
  { id: "starter_annual", label: "Starter Annual",  interval: "year"  },
  { id: "pro_annual",     label: "Pro Annual",      interval: "year"  },
  { id: "team_annual",    label: "Team Annual",     interval: "year"  },
];

function StripePriceIdsCard() {
  const [data, setData] = useState(null);
  const [editing, setEditing] = useState(false);
  const [inputs, setInputs] = useState({});
  const [saving, setSaving] = useState(false);

  async function refresh() {
    try {
      const r = await api.get("/admin/stripe-prices");
      setData(r.data);
    } catch (e) {
      setData({ plans: {},
                error: e?.response?.data?.detail || "Could not load Stripe prices" });
    }
  }
  useEffect(() => { refresh(); }, []);

  function startEdit() {
    // Pre-populate empty so a paste replaces cleanly.
    setInputs(Object.fromEntries(PRICE_PLAN_LABELS.map(p => [p.id, ""])));
    setEditing(true);
  }

  async function save() {
    const trimmed = Object.fromEntries(
      Object.entries(inputs).map(([k, v]) => [k, (v || "").trim()])
    );
    const anyProvided = Object.values(trimmed).some(v => v);
    if (!anyProvided) {
      toast({ message: "Paste at least one price ID first", kind: "warning" });
      return;
    }
    setSaving(true);
    try {
      const r = await api.post("/admin/stripe-prices", trimmed);
      toast({ message: `Saved ${r.data.saved} price ID(s) ✓`, kind: "success" });
      setEditing(false);
      setInputs({});
      await refresh();
    } catch (e) {
      toast({
        message: e?.response?.data?.detail || "Save failed",
        kind: "error",
      });
    } finally { setSaving(false); }
  }

  if (!data) {
    return (
      <Card style={{ padding: 18, marginTop: 24 }}>
        <div style={{ color: "var(--text-faint)", fontSize: 12 }}>
          Loading Stripe price IDs…
        </div>
      </Card>
    );
  }

  const plans = data.plans || {};
  const anyDbOverride = Object.values(plans).some(p => p.source === "db_override");
  const anyBroken = Object.values(plans).some(p => !p.valid);

  return (
    <div data-testid="admin-stripe-prices-card">
    <Card style={{ padding: 18, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between",
                    marginBottom: 12, gap: 10 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <span style={{
            width: 12, height: 12, borderRadius: "50%",
            background: anyBroken ? "#ef4444" : "#22c55e",
            boxShadow: anyBroken
              ? "0 0 0 4px rgba(239,68,68,0.35), 0 0 12px #ef4444"
              : "0 0 0 4px rgba(34,197,94,0.35), 0 0 12px #22c55e",
            flexShrink: 0,
          }} />
          <h3 style={{ fontSize: 13, margin: 0 }}>Stripe Price IDs</h3>
          <Badge color={anyDbOverride ? "var(--ok)" : "var(--warn)"}>
            {anyDbOverride ? "db override" : "env fallback"}
          </Badge>
        </div>
        {!editing && (
          <button
            data-testid="admin-stripe-prices-edit"
            className="btn-secondary"
            style={{ fontSize: 12, padding: "6px 14px" }}
            onClick={startEdit}>
            Edit
          </button>
        )}
      </div>

      {!editing && (
        <>
          <div style={{ padding: "8px 12px", marginBottom: 10,
                        background: "rgba(255,138,42,0.06)",
                        border: "1px solid rgba(255,138,42,0.18)",
                        borderRadius: 8, fontSize: 11,
                        color: "var(--text-faint)", lineHeight: 1.5 }}>
            Store all 6 price IDs here (in Mongo) instead of env vars. This
            eliminates the multi-worker split-brain where different uvicorn
            workers could serve different price IDs after an env-panel edit.
            Values are hot-swapped into every worker on Save + hydrated at boot.
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "160px 100px 90px 1fr",
                        gap: "6px 14px", fontSize: 11,
                        fontFamily: "'JetBrains Mono', monospace" }}>
            <span style={{ color: "var(--text-faint)" }}>PLAN</span>
            <span style={{ color: "var(--text-faint)" }}>SOURCE</span>
            <span style={{ color: "var(--text-faint)" }}>STATUS</span>
            <span style={{ color: "var(--text-faint)" }}>DETAIL</span>
            {PRICE_PLAN_LABELS.map(({ id, label, interval }) => {
              const info = plans[id] || {};
              const src = info.source || "none";
              const valid = info.valid;
              return (
                <React.Fragment key={id}>
                  <span style={{ color: "var(--text)" }}
                        data-testid={`admin-price-plan-${id}`}>
                    {label} <span style={{ color: "var(--text-faint)" }}>· {interval}</span>
                  </span>
                  <span style={{
                    color: src === "db_override" ? "#86efac"
                         : src === "env"         ? "#fbbf24"
                         : "#fca5a5",
                    fontSize: 10, textTransform: "uppercase" }}>
                    {src}
                  </span>
                  <span data-testid={`admin-price-valid-${id}`}
                        style={{ color: valid ? "#86efac" : "#fca5a5" }}>
                    {valid ? "● valid" : "● broken"}
                  </span>
                  <span style={{ color: "var(--text-faint)" }}>
                    {info.last6 ? `…${info.last6}` : "—"}
                    {info.interval && info.interval !== interval && (
                      <span style={{ color: "#fca5a5", marginLeft: 6 }}>
                        (interval={info.interval}, expected {interval})
                      </span>
                    )}
                    {info.error && (
                      <span style={{ color: "#fca5a5", marginLeft: 6 }}>
                        {info.error}
                      </span>
                    )}
                  </span>
                </React.Fragment>
              );
            })}
          </div>
          {data.updated_by && (
            <div style={{ marginTop: 10, fontSize: 10, color: "var(--text-faint)",
                          fontFamily: "'JetBrains Mono', monospace" }}>
              Last updated by {data.updated_by} at{" "}
              {new Date((data.last_updated || 0) * 1000).toISOString()}
            </div>
          )}
        </>
      )}

      {editing && (
        <div style={{ marginTop: 8 }}>
          <div style={{ padding: "8px 12px", marginBottom: 12,
                        background: "rgba(59,130,246,0.06)",
                        border: "1px solid rgba(59,130,246,0.2)",
                        borderRadius: 8, fontSize: 11,
                        color: "#93c5fd", lineHeight: 1.5 }}>
            Paste all 6 LIVE-mode price IDs from Stripe Dashboard → Products.
            Each is validated (recurring + correct interval) before persistence.
            Empty fields fall back to the corresponding STRIPE_*_PRICE_ID env var.
          </div>
          {PRICE_PLAN_LABELS.map(({ id, label, interval }) => (
            <div key={id} style={{ display: "flex", alignItems: "center",
                                    gap: 10, marginBottom: 8 }}>
              <label style={{ width: 160, fontSize: 11,
                              color: "var(--text-faint)",
                              fontFamily: "'JetBrains Mono', monospace",
                              textTransform: "uppercase",
                              letterSpacing: "0.06em" }}>
                {label} · {interval}
              </label>
              <input
                data-testid={`admin-price-input-${id}`}
                className="input"
                value={inputs[id] || ""}
                onChange={(e) => setInputs({ ...inputs, [id]: e.target.value })}
                placeholder={`price_… (${interval}ly)`}
                style={{ flex: 1, fontFamily: "'JetBrains Mono', monospace",
                         fontSize: 12 }} />
            </div>
          ))}
          <div style={{ marginTop: 12, display: "flex", gap: 8 }}>
            <button
              data-testid="admin-stripe-prices-save"
              className="btn-primary"
              onClick={save}
              disabled={saving}
              style={{ fontSize: 12 }}>
              {saving ? "Validating each with Stripe…" : "Save & Hot-swap"}
            </button>
            <button
              data-testid="admin-stripe-prices-cancel"
              className="btn-secondary"
              onClick={() => { setEditing(false); setInputs({}); }}
              disabled={saving}
              style={{ fontSize: 12 }}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </Card>
    </div>
  );
}

// ─── LLM provider configs ─────────────────────────────────────────────
// CRUD over /admin/llm/configs (label, role, base_url, model, api_key,
// params), with one active entry per role and a per-entry test action.
function LlmSettingsCard() {
  const emptyForm = { label: "", role: "chat", base_url: "", model: "", api_key: "", params: "" };
  const [configs, setConfigs] = useState(null);
  const [adding, setAdding] = useState(false);
  const [editingId, setEditingId] = useState(null);
  const [form, setForm] = useState(emptyForm);
  const [saving, setSaving] = useState(false);
  const [testResults, setTestResults] = useState({});   // config_id -> {ok, latency_ms, error}
  const [testingId, setTestingId] = useState(null);
  const [feedback, setFeedback] = useState(null);
  const [pendingDelete, setPendingDelete] = useState(null);

  async function refresh() {
    try {
      const r = await api.get("/admin/llm/configs");
      setConfigs(r.data.configs || []);
    } catch (e) {
      setConfigs([]);
      setFeedback({ kind: "error", title: "Could not load LLM configs", message: e?.response?.data?.detail || undefined, retry: true });
    }
  }
  useEffect(() => { refresh(); }, []);

  function startAdd() {
    setForm(emptyForm);
    setEditingId(null);
    setAdding(true);
  }
  function startEdit(cfg) {
    setForm({
      label: cfg.label, role: cfg.role, base_url: cfg.base_url, model: cfg.model,
      api_key: "", // never pre-filled — blank = keep current key
      params: cfg.params && Object.keys(cfg.params).length ? JSON.stringify(cfg.params) : "",
    });
    setEditingId(cfg.config_id);
    setAdding(true);
  }
  function cancelForm() {
    setAdding(false);
    setEditingId(null);
    setForm(emptyForm);
  }

  function validate() {
    if (!form.label.trim()) return "Label is required.";
    if (!form.base_url.trim() || !/^https?:\/\//.test(form.base_url.trim())) {
      return "Base URL must be a valid http(s) URL.";
    }
    if (!form.model.trim()) return "Model is required.";
    if (!editingId && !form.api_key.trim()) return "API key is required for a new config.";
    if (form.params.trim()) {
      try { JSON.parse(form.params); } catch { return "Params must be valid JSON (or left blank)."; }
    }
    return null;
  }

  async function save() {
    const err = validate();
    if (err) { setFeedback({ kind: "error", title: "Config not saved", message: err }); return; }
    setSaving(true);
    try {
      const payload = {
        label: form.label.trim(), role: form.role, base_url: form.base_url.trim(),
        model: form.model.trim(),
        params: form.params.trim() ? JSON.parse(form.params) : undefined,
      };
      if (editingId) {
        if (form.api_key.trim()) payload.api_key = form.api_key.trim();
        await api.put(`/admin/llm/configs/${editingId}`, payload);
        setFeedback({ kind: "success", title: "Config updated" });
      } else {
        payload.api_key = form.api_key.trim();
        await api.post("/admin/llm/configs", payload);
        setFeedback({ kind: "success", title: "Config added" });
      }
      cancelForm();
      await refresh();
    } catch (e) {
      setFeedback({ kind: "error", title: "Save failed", message: e?.response?.data?.detail || undefined });
    } finally { setSaving(false); }
  }

  function askRemove(cfg) { setPendingDelete(cfg); }
  async function confirmRemove() {
    const cfg = pendingDelete;
    setPendingDelete(null);
    if (!cfg) return;
    try {
      await api.delete(`/admin/llm/configs/${cfg.config_id}`);
      setFeedback({ kind: "success", title: "Config deleted" });
      await refresh();
    } catch (e) {
      setFeedback({ kind: "error", title: "Delete failed", message: e?.response?.data?.detail || undefined });
    }
  }

  async function setActive(cfg) {
    try {
      await api.post(`/admin/llm/configs/${cfg.config_id}/set-active`, { role: cfg.role });
      setFeedback({ kind: "success", title: `${cfg.label} is now active for "${cfg.role}"` });
      await refresh();
    } catch (e) {
      setFeedback({ kind: "error", title: "Could not set active", message: e?.response?.data?.detail || undefined });
    }
  }

  async function testConfig(cfg) {
    setTestingId(cfg.config_id);
    try {
      const r = await api.post(`/admin/llm/configs/${cfg.config_id}/test`);
      setTestResults((m) => ({ ...m, [cfg.config_id]: r.data }));
      toast({
        message: r.data.ok ? `OK · ${r.data.latency_ms}ms` : `Failed: ${r.data.error}`,
        kind: r.data.ok ? "success" : "error",
      });
    } catch (e) {
      const detail = e?.response?.data?.detail || "Test failed";
      setTestResults((m) => ({ ...m, [cfg.config_id]: { ok: false, error: detail } }));
      toast({ message: detail, kind: "error" });
    } finally { setTestingId(null); }
  }

  return (
    <div data-testid="admin-llm-settings-card">
    <Card style={{ padding: 18, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center",
                    justifyContent: "space-between", marginBottom: 12, gap: 10 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <Cpu size={14} style={{ color: "var(--accent, #ff8a2a)" }} />
          <h3 style={{ fontSize: 13, margin: 0 }}>Models &amp; LLM</h3>
          <Badge color="var(--text-faint)">{(configs || []).length} configured</Badge>
        </div>
        {!adding && (
          <button data-testid="admin-llm-add-btn" className="btn-secondary"
                  style={{ fontSize: 12, padding: "6px 14px" }} onClick={startAdd}>
            Add provider
          </button>
        )}
      </div>

      <div style={{ padding: "8px 12px", marginBottom: 10,
                    background: "rgba(255,138,42,0.06)",
                    border: "1px solid rgba(255,138,42,0.18)",
                    borderRadius: 8, fontSize: 11,
                    color: "var(--text-faint)", lineHeight: 1.5 }}>
        Powers ORA Chat's <strong>chat</strong> and <strong>vision</strong> roles.
        A config marked active for a role wins over the LLM_BASE_URL /
        LLM_API_KEY env vars — no code change, no restart. Keys are
        encrypted at rest and never shown again after saving.
      </div>

      {feedback && feedback.kind === "success" && (
        <SuccessState title={feedback.title} />
      )}
      {feedback && feedback.kind === "error" && (
        <ErrorState title={feedback.title} message={feedback.message || undefined} onRetry={feedback.retry ? refresh : undefined} />
      )}
      {pendingDelete && (
        <WarningState
          title={`Delete "${pendingDelete.label}"?`}
          consequences="This can't be undone."
          confirmLabel="Delete"
          onConfirm={confirmRemove}
          onCancel={() => setPendingDelete(null)}
        />
      )}
      {configs === null && (
        <div style={{ color: "var(--text-faint)", fontSize: 12 }}>Loading…</div>
      )}
      {configs !== null && configs.length === 0 && !adding && (
        <div style={{ color: "var(--text-faint)", fontSize: 12 }}>
          No providers configured — ORA Chat is running on env vars (or mock mode).
        </div>
      )}

      {(configs || []).map((cfg) => {
        const test = testResults[cfg.config_id];
        return (
          <div key={cfg.config_id} data-testid={`admin-llm-row-${cfg.config_id}`}
               style={{ display: "flex", alignItems: "center", gap: 10,
                         padding: "10px 0", borderTop: "1px solid var(--line, rgba(255,255,255,0.06))",
                         flexWrap: "wrap" }}>
            <div style={{ flex: 1, minWidth: 200 }}>
              <div style={{ fontSize: 12, fontWeight: 600 }}>
                {cfg.label}
                {cfg.is_active_per_role.length > 0 && (
                  <span style={{ marginLeft: 8 }}>
                    {cfg.is_active_per_role.map((r) => (
                      <Badge key={r} color="var(--ok)">active · {r}</Badge>
                    ))}
                  </span>
                )}
              </div>
              <div style={{ fontSize: 10.5, color: "var(--text-faint)",
                              fontFamily: "'JetBrains Mono', monospace", marginTop: 2 }}>
                {cfg.model} · {cfg.role} · key {cfg.key_hint}
              </div>
              {test && (
                <div data-testid={`admin-llm-test-result-${cfg.config_id}`}
                     style={{ fontSize: 10.5, marginTop: 3,
                               color: test.ok ? "#86efac" : "#fca5a5" }}>
                  {test.ok ? `● OK · ${test.latency_ms}ms` : `● ${test.error}`}
                </div>
              )}
            </div>
            <button data-testid={`admin-llm-test-btn-${cfg.config_id}`}
                    className="btn-secondary" style={{ fontSize: 11, padding: "5px 10px" }}
                    disabled={testingId === cfg.config_id}
                    onClick={() => testConfig(cfg)}>
              {testingId === cfg.config_id ? "Testing…" : "Test"}
            </button>
            {!cfg.is_active_per_role.includes(cfg.role) && (
              <button data-testid={`admin-llm-activate-btn-${cfg.config_id}`}
                      className="btn-secondary" style={{ fontSize: 11, padding: "5px 10px" }}
                      onClick={() => setActive(cfg)}>
                Set active
              </button>
            )}
            <button data-testid={`admin-llm-edit-btn-${cfg.config_id}`}
                    className="btn-secondary" style={{ fontSize: 11, padding: "5px 10px" }}
                    onClick={() => startEdit(cfg)}>
              Edit
            </button>
            <button data-testid={`admin-llm-delete-btn-${cfg.config_id}`}
                    className="btn-secondary" style={{ fontSize: 11, padding: "5px 10px", color: "#fca5a5" }}
                    onClick={() => askRemove(cfg)}>
              Delete
            </button>
          </div>
        );
      })}

      {adding && (
        <div data-testid="admin-llm-form" style={{ marginTop: 14, padding: 14,
                    background: "rgba(255,255,255,0.03)", borderRadius: 8 }}>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
            <label style={{ fontSize: 11, color: "var(--text-faint)" }}>
              Label
              <input data-testid="admin-llm-form-label" value={form.label}
                     onChange={(e) => setForm((f) => ({ ...f, label: e.target.value }))}
                     placeholder="Qwen main" className="input" style={{ width: "100%", marginTop: 4 }} />
            </label>
            <label style={{ fontSize: 11, color: "var(--text-faint)" }}>
              Role
              <select data-testid="admin-llm-form-role" value={form.role}
                      onChange={(e) => setForm((f) => ({ ...f, role: e.target.value }))}
                      className="input" style={{ width: "100%", marginTop: 4 }}>
                <option value="chat">chat</option>
                <option value="vision">vision</option>
                <option value="any">any (both)</option>
              </select>
            </label>
            <label style={{ fontSize: 11, color: "var(--text-faint)", gridColumn: "1 / -1" }}>
              Base URL
              <input data-testid="admin-llm-form-base-url" value={form.base_url}
                     onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
                     placeholder="https://dashscope.aliyuncs.com/compatible-mode/v1"
                     className="input" style={{ width: "100%", marginTop: 4 }} />
            </label>
            <label style={{ fontSize: 11, color: "var(--text-faint)" }}>
              Model
              <input data-testid="admin-llm-form-model" value={form.model}
                     onChange={(e) => setForm((f) => ({ ...f, model: e.target.value }))}
                     placeholder="qwen3.8-27b" className="input" style={{ width: "100%", marginTop: 4 }} />
            </label>
            <label style={{ fontSize: 11, color: "var(--text-faint)" }}>
              API key {editingId && <em>(blank = keep current)</em>}
              <input data-testid="admin-llm-form-api-key" type="password" value={form.api_key}
                     onChange={(e) => setForm((f) => ({ ...f, api_key: e.target.value }))}
                     placeholder={editingId ? "•••• (keep current)" : "sk-..."}
                     className="input" style={{ width: "100%", marginTop: 4 }} />
            </label>
            <label style={{ fontSize: 11, color: "var(--text-faint)", gridColumn: "1 / -1" }}>
              Params (optional JSON — temperature, max_tokens, top_p...)
              <input data-testid="admin-llm-form-params" value={form.params}
                     onChange={(e) => setForm((f) => ({ ...f, params: e.target.value }))}
                     placeholder='{"temperature": 0.7}' className="input" style={{ width: "100%", marginTop: 4 }} />
            </label>
          </div>
          <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
            <button data-testid="admin-llm-form-save" className="btn-primary"
                    style={{ fontSize: 12, padding: "6px 14px" }} disabled={saving} onClick={save}>
              {saving ? "Saving…" : "Save"}
            </button>
            <button data-testid="admin-llm-form-cancel" className="btn-secondary"
                    style={{ fontSize: 12, padding: "6px 14px" }} onClick={cancelForm}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </Card>
    </div>
  );
}

function OraChatLimitsCard() {
  const [limits, setLimits] = useState(null);
  const [form, setForm] = useState({ rate_limit_per_hour: "", daily_token_cap: "" });
  const [saving, setSaving] = useState(false);

  async function refresh() {
    try {
      const r = await api.get("/admin/llm/ora-chat-limits");
      setLimits(r.data);
      setForm({
        rate_limit_per_hour: String(r.data.rate_limit_per_hour),
        daily_token_cap: String(r.data.daily_token_cap),
      });
    } catch (e) {
      toast({ message: e?.response?.data?.detail || "Could not load ORA Chat limits", kind: "error" });
    }
  }
  useEffect(() => { refresh(); }, []);

  async function save() {
    setSaving(true);
    try {
      const r = await api.put("/admin/llm/ora-chat-limits", {
        rate_limit_per_hour: Number(form.rate_limit_per_hour),
        daily_token_cap: Number(form.daily_token_cap),
      });
      setLimits(r.data);
      toast({ message: "ORA Chat limits saved — takes effect immediately, no restart.", kind: "success" });
    } catch (e) {
      toast({ message: e?.response?.data?.detail || "Could not save ORA Chat limits", kind: "error" });
    } finally {
      setSaving(false);
    }
  }

  if (limits === null) return null;

  return (
    <Card data-testid="ora-chat-limits-card" style={{ padding: 18, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 12 }}>
        <Brain size={14} style={{ color: "var(--accent, #ff8a2a)" }} />
        <h3 style={{ fontSize: 13, margin: 0 }}>ORA Chat limits</h3>
      </div>
      <div style={{ fontSize: 12, color: "var(--text-faint)", marginBottom: 14, lineHeight: 1.5 }}>
        Caps how much the <strong>Admin ORA Chat</strong> (the chat panel in this
        admin area) can be used per admin — a separate, token-count limit,
        <strong> unrelated to your $ balance</strong> shown in that chat's header.
        Hitting this shows "Stream error: daily_token_cap" even with $ left.
        Set either field to <code>0</code> for unlimited. Saves instantly, no restart.
      </div>
      <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
        <div style={{ minWidth: 180 }}>
          <label style={{ display: "block", fontSize: 11, color: "var(--text-faint)",
                          textTransform: "uppercase", letterSpacing: "0.06em", marginBottom: 4 }}>
            Messages / hour
          </label>
          <input
            data-testid="ora-chat-limits-rate-input"
            className="input"
            type="number" min="0"
            value={form.rate_limit_per_hour}
            onChange={(e) => setForm({ ...form, rate_limit_per_hour: e.target.value })}
            style={{ width: "100%" }} />
        </div>
        <div style={{ minWidth: 180 }}>
          <label style={{ display: "block", fontSize: 11, color: "var(--text-faint)",
                          textTransform: "uppercase", letterSpacing: "0.06em", marginBottom: 4 }}>
            Daily token cap
          </label>
          <input
            data-testid="ora-chat-limits-cap-input"
            className="input"
            type="number" min="0"
            value={form.daily_token_cap}
            onChange={(e) => setForm({ ...form, daily_token_cap: e.target.value })}
            style={{ width: "100%" }} />
        </div>
      </div>
      <button
        data-testid="ora-chat-limits-save-btn"
        className="btn-primary"
        onClick={save}
        disabled={saving}
        style={{ marginTop: 14, fontSize: 12 }}>
        {saving ? "Saving…" : "Save"}
      </button>
    </Card>
  );
}

function VideoPipelineKeysCard() {
  const [data, setData] = useState(null);
  const [editing, setEditing] = useState(false);
  const [deepgramInput, setDeepgramInput] = useState("");
  const [falInput, setFalInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [removingFal, setRemovingFal] = useState(false);
  const [saveResult, setSaveResult] = useState(null);

  async function refresh() {
    try {
      const r = await api.get("/admin/video/secrets");
      setData(r.data);
    } catch (e) {
      setData({ error: e?.response?.data?.detail || "Could not load video generation keys" });
    }
  }
  useEffect(() => { refresh(); }, []);

  function startEdit() {
    setDeepgramInput("");   // never pre-fill secrets
    setFalInput("");        // never pre-fill secrets
    setSaveResult(null);
    setEditing(true);
  }

  async function save() {
    const deepgram = deepgramInput.trim();
    const fal = falInput.trim();
    if (!deepgram && !fal) {
      toast({ message: "Paste a Deepgram and/or fal.ai key to save.", kind: "warning" });
      return;
    }
    setSaving(true);
    setSaveResult(null);
    try {
      const body = {};
      if (deepgram) body.deepgram_api_key = deepgram;
      if (fal) body.fal_api_key = fal;
      await api.put("/admin/video/secrets", body);
      const msg = "Saved — the video pipeline picks this up on the next generate, no restart.";
      toast({ message: msg, kind: "success" });
      setSaveResult({ ok: true, message: msg });
      setEditing(false);
      setDeepgramInput("");
      setFalInput("");
      await refresh();
    } catch (e) {
      const d = e?.response?.data?.detail;
      const msg = typeof d === "string" ? d : "Save failed.";
      toast({ message: msg, kind: "error" });
      setSaveResult({ ok: false, message: `Save failed: ${msg}` });
    } finally { setSaving(false); }
  }

  async function removeFalKey() {
    setRemovingFal(true);
    try {
      await api.delete("/admin/video/secrets/fal-key");
      toast({ message: "fal.ai key removed — lip-sync now falls back to your Universal Key.", kind: "success" });
      await refresh();
    } catch (e) {
      toast({ message: e?.response?.data?.detail || "Could not remove key.", kind: "error" });
    } finally { setRemovingFal(false); }
  }

  if (!data) {
    return (
      <Card style={{ padding: 18, marginTop: 16 }}>
        <div style={{ color: "var(--text-faint)", fontSize: 12 }}>Loading video generation keys…</div>
      </Card>
    );
  }

  const ready = data.deepgram_configured;

  return (
    <div data-testid="video-pipeline-keys-card">
    <Card style={{ padding: 18, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 12, gap: 10 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <Cpu size={14} style={{ color: "var(--accent, #ff8a2a)" }} />
          <h3 style={{ fontSize: 13, margin: 0 }}>Video generation keys</h3>
          <Badge color={ready ? "var(--ok)" : "var(--warn)"}>
            {ready ? "ready" : "not configured"}
          </Badge>
        </div>
        {!editing && (
          <button data-testid="video-pipeline-keys-edit" className="btn-secondary"
                  style={{ fontSize: 12, padding: "6px 14px" }} onClick={startEdit}>
            {ready ? "Rotate / add keys" : "Add keys"}
          </button>
        )}
      </div>

      {saveResult && (
        <div style={{ padding: "8px 12px", marginBottom: 10,
                      background: saveResult.ok ? "rgba(34,197,94,0.08)" : "rgba(239,68,68,0.08)",
                      border: `1px solid ${saveResult.ok ? "rgba(34,197,94,0.3)" : "rgba(239,68,68,0.3)"}`,
                      borderRadius: 8, fontSize: 12,
                      color: saveResult.ok ? "#86efac" : "#fca5a5" }}>
          {saveResult.message}
        </div>
      )}

      {!editing && (
        <>
          <div style={{ fontSize: 12, color: "var(--text-faint)", marginBottom: 14, lineHeight: 1.5 }}>
            Powers the ORA Chat <strong>Video</strong> mode (Deepgram Aura-2 TTS + fal.ai
            LatentSync lip-sync). Deepgram is required. fal.ai is optional — leave it unset
            and lip-sync bills through your existing Universal Key automatically; add your
            own fal.ai key to bill your own Fal account instead. Both are Fernet-encrypted
            in Mongo, never in backend/.env — only a last-4 fingerprint is shown after saving.
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 16, fontSize: 12, alignItems: "center" }}>
            <div>Deepgram: <strong data-testid="video-pipeline-deepgram-state">
              {data.deepgram_configured ? `configured (${data.deepgram_key_hint})` : "not set"}
            </strong></div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              fal.ai: <strong data-testid="video-pipeline-fal-state">
                {data.fal_configured ? `BYOK (${data.fal_key_hint})` : "Universal Key fallback"}
              </strong>
              {data.fal_configured && (
                <button data-testid="video-pipeline-fal-remove" onClick={removeFalKey} disabled={removingFal}
                        style={{ background: "none", border: "none", color: "#9ca3af",
                                  fontSize: 11, cursor: "pointer", textDecoration: "underline", padding: 0 }}>
                  {removingFal ? "removing…" : "remove"}
                </button>
              )}
            </div>
          </div>
        </>
      )}

      {editing && (
        <div style={{ display: "grid", gap: 12, maxWidth: 440 }}>
          <div>
            <label style={{ display: "block", fontSize: 11, color: "var(--text-faint)", marginBottom: 4 }}>
              Deepgram API key
            </label>
            <input data-testid="video-pipeline-deepgram-input" className="input" type="password"
                   placeholder={data.deepgram_configured ? "•••• leave blank to keep current" : "paste key"}
                   value={deepgramInput}
                   onChange={(e) => setDeepgramInput(e.target.value)}
                   style={{ width: "100%" }} />
          </div>
          <div>
            <label style={{ display: "block", fontSize: 11, color: "var(--text-faint)", marginBottom: 4 }}>
              fal.ai API key (optional — BYOK, falls back to Universal Key if left blank)
            </label>
            <input data-testid="video-pipeline-fal-input" className="input" type="password"
                   placeholder={data.fal_configured ? "•••• leave blank to keep current" : "paste key, or leave blank"}
                   value={falInput}
                   onChange={(e) => setFalInput(e.target.value)}
                   style={{ width: "100%" }} />
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            <button data-testid="video-pipeline-keys-save" className="btn-primary" onClick={save}
                    disabled={saving} style={{ fontSize: 12 }}>
              {saving ? "Saving…" : "Save"}
            </button>
            <button data-testid="video-pipeline-keys-cancel" className="btn-secondary"
                    onClick={() => setEditing(false)} style={{ fontSize: 12 }}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </Card>
    </div>
  );
}

// ─── 2026-02-10 — GitHub App credential card ─────────────────────────
// Mirrors the Stripe cards: presence-only summary (never echoes secrets),
// live probe pill, edit modal with 4 paste fields, validates against
// GitHub before persisting. Used to bootstrap the Phase 1.1 service and
// wizard integration that come next.
function GitHubAppConfigCard() {
  const [data, setData] = useState(null);
  const [editing, setEditing] = useState(false);
  const [inputs, setInputs] = useState({
    app_id: "", app_slug: "", private_key: "", webhook_secret: "",
  });
  const [saving, setSaving] = useState(false);
  // NEXT ROUND Item 1 (2026-09-01) — persistent (non-toast) save
  // result so "did my paste take?" is answerable by looking at the
  // card, not by catching a 3s-fading toast. Never silent: every
  // save attempt ends in either {ok:true} or {ok:false, reason}.
  const [saveResult, setSaveResult] = useState(null);

  async function refresh() {
    try {
      const r = await api.get("/admin/github-app-config");
      setData(r.data);
    } catch (e) {
      setData({
        configured: false,
        error: e?.response?.data?.detail || "Could not load GitHub App config",
      });
    }
  }
  useEffect(() => { refresh(); }, []);

  function startEdit() {
    setInputs({
      app_id: data?.app_id || "",
      app_slug: data?.app_slug || "",
      private_key: "",       // never pre-fill secrets
      webhook_secret: "",    // never pre-fill secrets
    });
    setSaveResult(null);
    setEditing(true);
  }

  async function save() {
    const trimmed = {
      app_id:         (inputs.app_id || "").trim(),
      app_slug:       (inputs.app_slug || "").trim().toLowerCase(),
      private_key:    (inputs.private_key || "").trim(),
      webhook_secret: (inputs.webhook_secret || "").trim(),
    };
    if (!trimmed.app_id || !trimmed.app_slug
        || !trimmed.private_key || !trimmed.webhook_secret) {
      toast({
        message: "All four fields are required — partial configs are refused.",
        kind: "warning",
      });
      return;
    }
    setSaving(true);
    setSaveResult(null);
    try {
      const r = await api.post("/admin/github-app-config", trimmed);
      const msg = `Saved. GitHub App @${r.data.app_slug} validated live.`;
      toast({ message: msg, kind: "success" });
      setSaveResult({ ok: true, message: msg });
      setEditing(false);
      setInputs({ app_id: "", app_slug: "", private_key: "", webhook_secret: "" });
      await refresh();
    } catch (e) {
      const d = e?.response?.data?.detail;
      const msg = typeof d === "string"
        ? d
        : (d?.message || "Save failed — no reason returned (this itself is a bug, report it).");
      toast({ message: msg, kind: "error" });
      setSaveResult({ ok: false, message: `Save failed: ${msg}` });
    } finally { setSaving(false); }
  }

  if (!data) {
    return (
      <Card style={{ padding: 18, marginTop: 24 }}>
        <div style={{ color: "var(--text-faint)", fontSize: 12 }}>
          Loading GitHub App config…
        </div>
      </Card>
    );
  }

  const live = data.live || {};
  const configured = !!data.configured;
  const healthy = configured && live.ok;

  return (
    <div data-testid="admin-github-app-config-card">
    <Card style={{ padding: 18, marginTop: 16 }}>
      <div style={{ display: "flex", alignItems: "center",
                    justifyContent: "space-between",
                    marginBottom: 12, gap: 10 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <span style={{
            width: 12, height: 12, borderRadius: "50%",
            background: !configured ? "#71717a"
                      : healthy      ? "#22c55e"
                      : "#ef4444",
            boxShadow: !configured
              ? "0 0 0 4px rgba(113,113,122,0.25)"
              : healthy
                ? "0 0 0 4px rgba(34,197,94,0.35), 0 0 12px #22c55e"
                : "0 0 0 4px rgba(239,68,68,0.35), 0 0 12px #ef4444",
            flexShrink: 0,
          }} />
          <h3 style={{ fontSize: 13, margin: 0 }}>GitHub App</h3>
          <Badge color={configured ? (healthy ? "var(--ok)" : "var(--danger)") : "var(--warn)"}>
            {!configured ? "not configured"
              : healthy   ? "connected"
              : "invalid"}
          </Badge>
          {/* NEXT ROUND Item 1 (2026-09-01) — explicit, always-fresh
              key state (never a saved/stale field — computed by the
              backend on every GET, see admin_ops_config.py). */}
          <span data-testid="gh-app-key-state"
                style={{
                  fontSize: 10, fontWeight: 700, letterSpacing: "0.04em",
                  padding: "2px 8px", borderRadius: 4,
                  color: data.key_state === "VALID" ? "#22c55e"
                       : data.key_state === "MISSING" ? "var(--text-faint)"
                       : "#ef4444",
                  border: `1px solid ${data.key_state === "VALID" ? "#22c55e"
                       : data.key_state === "MISSING" ? "var(--border)"
                       : "#ef4444"}`,
                }}>
            KEY STATE: {data.key_state || "UNKNOWN"}
          </span>
        </div>
        {!editing && (
          <button
            data-testid="admin-github-app-edit"
            className="btn-secondary"
            style={{ fontSize: 12, padding: "6px 14px" }}
            onClick={startEdit}>
            {configured ? "Rotate credentials" : "Paste credentials"}
          </button>
        )}
      </div>

      {/* NEXT ROUND Item 1 (2026-09-01) — persistent save result, so a
          failed paste is never a silent no-op the founder has to guess
          at from a fading toast. */}
      {saveResult && (
        <div data-testid="admin-github-app-save-result"
             style={{ padding: "8px 12px", marginBottom: 10,
                      background: saveResult.ok ? "rgba(34,197,94,0.08)" : "rgba(239,68,68,0.08)",
                      border: `1px solid ${saveResult.ok ? "rgba(34,197,94,0.3)" : "rgba(239,68,68,0.3)"}`,
                      borderRadius: 8, fontSize: 12,
                      color: saveResult.ok ? "#86efac" : "#fca5a5" }}>
          {saveResult.message}
        </div>
      )}

      {!editing && (
        <>
          <div style={{ padding: "8px 12px", marginBottom: 10,
                        background: "rgba(255,138,42,0.06)",
                        border: "1px solid rgba(255,138,42,0.18)",
                        borderRadius: 8, fontSize: 11,
                        color: "var(--text-faint)", lineHeight: 1.5 }}>
            Credentials for the <strong>Aurem GitHub App</strong> (installable
            App, not the OAuth App). Stored in Mongo — every uvicorn worker
            hydrates on boot, POST hot-swaps immediately. The private key is
            never echoed back after paste; only a last-6 fingerprint is shown.
            Once configured, the PAT-vs-App gate in{" "}
            <code style={{ margin: "0 4px", fontSize: 10 }}>
              cto_projects.py::/projects/add
            </code>
            will accept either.
          </div>

          <div style={{ display: "grid",
                        gridTemplateColumns: "160px 1fr",
                        gap: "6px 14px", fontSize: 11,
                        fontFamily: "'JetBrains Mono', monospace" }}>
            <span style={{ color: "var(--text-faint)" }}>APP ID</span>
            <span data-testid="gh-app-appid">
              {data.app_id || <em style={{ color: "var(--text-faint)" }}>—</em>}
            </span>

            <span style={{ color: "var(--text-faint)" }}>SLUG</span>
            <span data-testid="gh-app-slug">
              {data.app_slug
                ? <>
                    {data.app_slug}
                    {data.install_url && (
                      <a href={data.install_url}
                         target="_blank" rel="noopener noreferrer"
                         style={{ marginLeft: 10, color: "var(--accent)",
                                  fontSize: 10 }}>
                        install URL ↗
                      </a>
                    )}
                  </>
                : <em style={{ color: "var(--text-faint)" }}>—</em>}
            </span>

            <span style={{ color: "var(--text-faint)" }}>PRIVATE KEY</span>
            <span style={{ color: data.private_key_last6 ? "var(--text)"
                                                          : "var(--text-faint)" }}>
              {data.private_key_last6
                ? `…${data.private_key_last6} (fingerprint)`
                : "—"}
            </span>

            <span style={{ color: "var(--text-faint)" }}>WEBHOOK SECRET</span>
            <span style={{ color: data.webhook_secret_last4 ? "var(--text)"
                                                             : "var(--text-faint)" }}>
              {data.webhook_secret_last4
                ? `…${data.webhook_secret_last4}`
                : "—"}
            </span>

            <span style={{ color: "var(--text-faint)" }}>LIVE PROBE</span>
            <span data-testid="gh-app-live" style={{
              color: live.ok ? "#86efac" : "#fca5a5",
            }}>
              {live.ok
                ? <>● GitHub returned 200 · App name: <strong>{live.app_name}</strong>
                    {live.owner_login && <> · owner: {live.owner_login} ({live.owner_type})</>}</>
                : <>● {live.error || "not tested"}</>}
            </span>

            {live.ok && live.permissions && (
              <>
                <span style={{ color: "var(--text-faint)" }}>PERMISSIONS</span>
                <span style={{ color: "var(--text-faint)", fontSize: 10 }}>
                  {Object.entries(live.permissions)
                    .map(([k, v]) => `${k}:${v}`).join(" · ") || "—"}
                </span>
                <span style={{ color: "var(--text-faint)" }}>EVENTS</span>
                <span style={{ color: "var(--text-faint)", fontSize: 10 }}>
                  {(live.events || []).join(", ") || "—"}
                </span>
              </>
            )}
          </div>

          {data.updated_by && (
            <div data-testid="gh-app-key-updated"
                 style={{ marginTop: 10, fontSize: 10, color: "var(--text-faint)",
                          fontFamily: "'JetBrains Mono', monospace" }}>
              Key last updated: {new Date((data.last_updated || 0) * 1000).toISOString()}
              {" "}(by {data.updated_by})
            </div>
          )}
        </>
      )}

      {editing && (
        <div style={{ marginTop: 8 }}>
          <div style={{ padding: "8px 12px", marginBottom: 12,
                        background: "rgba(59,130,246,0.06)",
                        border: "1px solid rgba(59,130,246,0.2)",
                        borderRadius: 8, fontSize: 11,
                        color: "#93c5fd", lineHeight: 1.5 }}>
            Paste all 4 credentials from your GitHub App settings page
            (<code style={{ fontSize: 10 }}>
              github.com/organizations/&lt;org&gt;/settings/apps/&lt;slug&gt;
            </code>).
            The private key + App ID are validated against GitHub
            (<code style={{ fontSize: 10 }}>GET /app</code>) before anything
            is written. Partial configs are refused.
          </div>

          <div style={{ display: "flex", alignItems: "center",
                        gap: 10, marginBottom: 10 }}>
            <label style={{ width: 160, fontSize: 11,
                            color: "var(--text-faint)",
                            fontFamily: "'JetBrains Mono', monospace",
                            textTransform: "uppercase",
                            letterSpacing: "0.06em" }}>
              App ID
            </label>
            <input
              data-testid="admin-gh-app-input-appid"
              className="input"
              inputMode="numeric"
              value={inputs.app_id}
              onChange={(e) => setInputs({ ...inputs, app_id: e.target.value })}
              placeholder="e.g. 12345678 (numeric, from App settings header)"
              style={{ flex: 1, fontFamily: "'JetBrains Mono', monospace",
                       fontSize: 12 }} />
          </div>

          <div style={{ display: "flex", alignItems: "center",
                        gap: 10, marginBottom: 10 }}>
            <label style={{ width: 160, fontSize: 11,
                            color: "var(--text-faint)",
                            fontFamily: "'JetBrains Mono', monospace",
                            textTransform: "uppercase",
                            letterSpacing: "0.06em" }}>
              App slug
            </label>
            <input
              data-testid="admin-gh-app-input-slug"
              className="input"
              value={inputs.app_slug}
              onChange={(e) => setInputs({ ...inputs, app_slug: e.target.value })}
              placeholder="aurem-devops (lowercase, from github.com/apps/<slug>)"
              style={{ flex: 1, fontFamily: "'JetBrains Mono', monospace",
                       fontSize: 12 }} />
          </div>

          <div style={{ display: "flex", alignItems: "flex-start",
                        gap: 10, marginBottom: 10 }}>
            <label style={{ width: 160, fontSize: 11,
                            color: "var(--text-faint)",
                            fontFamily: "'JetBrains Mono', monospace",
                            textTransform: "uppercase",
                            letterSpacing: "0.06em",
                            paddingTop: 8 }}>
              Private key (PEM)
            </label>
            <textarea
              data-testid="admin-gh-app-input-pem"
              className="input"
              value={inputs.private_key}
              onChange={(e) => setInputs({ ...inputs, private_key: e.target.value })}
              placeholder={"-----BEGIN RSA PRIVATE KEY-----\n... paste full PEM ...\n-----END RSA PRIVATE KEY-----"}
              rows={8}
              style={{ flex: 1, fontFamily: "'JetBrains Mono', monospace",
                       fontSize: 11, resize: "vertical", minHeight: 140,
                       whiteSpace: "pre" }} />
          </div>

          <div style={{ display: "flex", alignItems: "center",
                        gap: 10, marginBottom: 12 }}>
            <label style={{ width: 160, fontSize: 11,
                            color: "var(--text-faint)",
                            fontFamily: "'JetBrains Mono', monospace",
                            textTransform: "uppercase",
                            letterSpacing: "0.06em" }}>
              Webhook secret
            </label>
            <input
              data-testid="admin-gh-app-input-webhook"
              className="input"
              type="password"
              autoComplete="off"
              value={inputs.webhook_secret}
              onChange={(e) => setInputs({ ...inputs, webhook_secret: e.target.value })}
              placeholder="opaque random string (min 8 chars)"
              style={{ flex: 1, fontFamily: "'JetBrains Mono', monospace",
                       fontSize: 12 }} />
          </div>

          <div style={{ marginTop: 12, display: "flex", gap: 8 }}>
            <button
              data-testid="admin-gh-app-save"
              className="btn-primary"
              onClick={save}
              disabled={saving}
              style={{ fontSize: 12 }}>
              {saving ? "Validating against GitHub…" : "Validate & Save"}
            </button>
            <button
              data-testid="admin-gh-app-cancel"
              className="btn-secondary"
              onClick={() => {
                setEditing(false);
                setInputs({ app_id: "", app_slug: "", private_key: "", webhook_secret: "" });
              }}
              disabled={saving}
              style={{ fontSize: 12 }}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </Card>
    </div>
  );
}



// R3 P1-1 (overnight round) — self-service personal /ora PIN.
function PersonalOraPinCard() {
  const [status, setStatus] = useState(null);
  const [pin, setPin] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.get("/ora-chat/pin/status")
      .then((r) => setStatus(r.data))
      .catch(() => setStatus({ pin_set: false }));
  }, []);

  async function save() {
    if (pin.trim().length < 8) {
      toast({ message: "PIN must be at least 8 characters", kind: "error" });
      return;
    }
    setSaving(true);
    try {
      await api.post("/ora-chat/pin/set", { pin: pin.trim() });
      toast({ message: "Personal /ora PIN saved", kind: "success" });
      setPin("");
      setStatus({ pin_set: true });
    } catch (e) {
      toast({ message: sanitizeErrorMessage(e, "Save failed"), kind: "error" });
    } finally { setSaving(false); }
  }

  if (!status) return null;

  return (
    <div
      data-testid="personal-ora-pin-card"
      style={{
        marginTop: 28, padding: 14, borderRadius: 10,
        background: "rgba(255,255,255,0.02)",
        border: "1px solid var(--border)",
      }}
    >
      <h3 style={{ fontSize: 13, margin: "0 0 6px" }}>
        Personal /ora Quick-Access PIN
      </h3>
      <p style={{ fontSize: 11, color: "var(--text-faint)", margin: "0 0 14px" }}>
        {status.pin_set
          ? "A personal PIN is set. Use it at /ora with your email to log in without the shared PIN."
          : "Set your own PIN for /ora so you don't have to share one PIN with the whole team."}
      </p>
      <div style={{ display: "flex", gap: 8 }}>
        <input
          data-testid="personal-ora-pin-input"
          type="password"
          value={pin}
          onChange={(e) => setPin(e.target.value)}
          placeholder={status.pin_set ? "New PIN (8+ chars)" : "Choose a PIN (8+ chars)"}
          style={{ flex: 1, padding: "8px 10px", borderRadius: 8,
                    border: "1px solid var(--border)", fontSize: 12,
                    background: "rgba(255,255,255,0.03)", color: "inherit" }}
        />
        <button
          data-testid="personal-ora-pin-save"
          onClick={save} disabled={saving} className="btn-primary"
          style={{ fontSize: 11 }}
        >
          {saving ? "Saving…" : status.pin_set ? "Update" : "Set PIN"}
        </button>
      </div>
    </div>
  );
}

function ThinkingHintsConfigCard() {
  const [cfg, setCfg] = useState(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.get("/admin/thinking-hints-config")
      .then((r) => setCfg({
        enabled: r.data?.enabled ?? true,
        delay_ms: r.data?.delay_ms ?? 600,
      }))
      .catch(() => setCfg({ enabled: true, delay_ms: 600 }));
  }, []);

  if (!cfg) return null;

  async function save() {
    setSaving(true);
    try {
      await api.post("/admin/thinking-hints-config", cfg);
      toast({ message: "Hint config saved", kind: "success" });
    } catch (e) {
      toast({
        message: sanitizeErrorMessage(e, "Save failed"),
        kind: "error",
      });
    } finally { setSaving(false); }
  }

  return (
    <div
      data-testid="hints-config-card"
      style={{
        marginTop: 28, padding: 14, borderRadius: 10,
        background: "rgba(255,255,255,0.02)",
        border: "1px solid var(--border)",
      }}
    >
      <h3 style={{ fontSize: 13, margin: "0 0 6px" }}>
        💡 Thinking-Hint Global Config
      </h3>
      <p style={{ fontSize: 11, color: "var(--text-faint)", margin: "0 0 14px" }}>
        Master kill-switch + delay tuner. Per-hint copy is managed below.
      </p>
      <label style={{
        display: "flex", alignItems: "center", gap: 10, fontSize: 12,
        marginBottom: 14, cursor: "pointer",
      }}>
        <input
          data-testid="hints-config-enabled"
          type="checkbox"
          checked={!!cfg.enabled}
          onChange={(e) => setCfg({ ...cfg, enabled: e.target.checked })}
        />
        Show thinking hints to users
        <span style={{
          marginLeft: 8, fontSize: 10, letterSpacing: "0.1em",
          padding: "2px 8px", borderRadius: 999,
          background: cfg.enabled
            ? "rgba(110, 231, 183, 0.12)"
            : "rgba(255, 80, 80, 0.10)",
          color: cfg.enabled ? "var(--ok, #6ee7b7)" : "var(--danger, #ef4444)",
          border: `1px solid ${cfg.enabled
            ? "rgba(110, 231, 183, 0.35)"
            : "rgba(255, 80, 80, 0.35)"}`,
        }}>
          {cfg.enabled ? "ENABLED" : "DISABLED"}
        </span>
      </label>
      <div style={{ marginBottom: 10 }}>
        <div style={{
          display: "flex", justifyContent: "space-between",
          fontSize: 11, color: "var(--text-dim)", marginBottom: 4,
        }}>
          <span>Delay before hint appears</span>
          <span data-testid="hints-config-delay-value"
                style={{ fontFamily: "'JetBrains Mono', monospace" }}>
            {cfg.delay_ms} ms
          </span>
        </div>
        <input
          data-testid="hints-config-delay"
          type="range"
          min={200} max={5000} step={100}
          value={cfg.delay_ms}
          onChange={(e) => setCfg({ ...cfg, delay_ms: +e.target.value })}
          style={{ width: "100%" }}
        />
        <div style={{
          display: "flex", justifyContent: "space-between",
          fontSize: 10, color: "var(--text-faint)", marginTop: 2,
        }}>
          <span>200ms (instant)</span><span>5000ms (slow)</span>
        </div>
      </div>
      <button
        data-testid="hints-config-save"
        onClick={save} disabled={saving} className="btn-primary"
        style={{ fontSize: 11 }}
      >
        {saving ? "Saving…" : "Save config"}
      </button>
    </div>
  );
}
