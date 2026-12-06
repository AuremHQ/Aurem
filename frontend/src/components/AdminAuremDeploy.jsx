/**
 * AdminAuremDeploy.jsx — admin tab: add the Aurem Deploy API and switch Deploy on/off for users.
 *
 * Backend (owner only for changes):
 *   GET    /admin/aurem-deploy          settings (never the key)
 *   PUT    /admin/aurem-deploy          { api_url?, api_key?, enabled? }
 *   DELETE /admin/aurem-deploy/key      remove the saved key (switches Deploy off)
 *   POST   /admin/aurem-deploy/test     read-only connection test
 *
 * The key is typed into a password field, sent once, and cleared from the page after saving.
 * The server only ever sends back the last four characters of a saved key; this component only
 * reads the whitelisted fields below, so nothing else the server might send is ever shown.
 */
import React, { useState, useEffect, useCallback } from "react";
import { Rocket, Save, Plug, Trash2, Loader2 } from "lucide-react";
import { api } from "../lib/api";
import { toast } from "./Toast";

const SOURCE_LABEL = { env: "Server environment", admin: "Admin panel", none: "Not set" };

function saveErrorMessage(e) {
  const status = e?.response?.status;
  const detail = e?.response?.data?.detail;
  if (status === 403) return "Only the owner can change these settings.";
  if (status === 503) return "The server has no secret to encrypt the key with.";
  if (status === 422) return typeof detail === "string" ? detail : "Those values were not accepted.";
  return "Couldn't save. Please try again.";
}

export default function AdminAuremDeploy() {
  const [snap, setSnap] = useState(null);
  const [loadError, setLoadError] = useState(false);
  const [urlInput, setUrlInput] = useState("");
  const [keyInput, setKeyInput] = useState("");
  const [enabledInput, setEnabledInput] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [testResult, setTestResult] = useState("");
  const [confirmRemove, setConfirmRemove] = useState(false);

  const apply = useCallback((data) => {
    setSnap({
      configured: data?.configured === true,
      enabled: data?.enabled !== false,
      available: data?.available === true,
      source: data?.source,
      apiUrl: typeof data?.api_url === "string" ? data.api_url : "",
      urlSource: data?.url_source,
      keyLast4: typeof data?.key_last4 === "string" ? data.key_last4 : null,
      keyUnreadable: data?.key_unreadable === true,
    });
    setUrlInput(data?.url_source === "admin" && typeof data?.api_url === "string" ? data.api_url : "");
    setKeyInput("");
    setEnabledInput(data?.enabled !== false);
    setConfirmRemove(false);
  }, []);

  useEffect(() => {
    let cancelled = false;
    api.get("/admin/aurem-deploy")
      .then((r) => { if (!cancelled) apply(r.data); })
      .catch(() => { if (!cancelled) setLoadError(true); });
    return () => { cancelled = true; };
  }, [apply]);

  if (loadError) {
    return <div data-testid="aurem-deploy-admin-load-error" style={{ padding: 24 }}>Couldn't load the Aurem Deploy settings.</div>;
  }
  if (!snap) {
    return <div data-testid="aurem-deploy-admin" style={{ padding: 24 }}><Loader2 size={16} className="spin" /> Loading…</div>;
  }

  const storedUrl = snap.urlSource === "admin" ? snap.apiUrl : "";
  const body = {};
  if (urlInput.trim() && urlInput.trim() !== storedUrl) body.api_url = urlInput.trim();
  if (keyInput) body.api_key = keyInput;
  if (enabledInput !== snap.enabled) body.enabled = enabledInput;
  const dirty = Object.keys(body).length > 0;

  async function save() {
    if (busy || !dirty) return;
    setBusy(true);
    setError("");
    try {
      const r = await api.put("/admin/aurem-deploy", body);
      apply(r.data);
      setTestResult("");
      toast({ message: "Aurem Deploy settings saved.", kind: "success" });
    } catch (e) {
      setError(saveErrorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function testConnection() {
    if (busy) return;
    setBusy(true);
    setTestResult("");
    try {
      const r = await api.post("/admin/aurem-deploy/test");
      const d = r.data || {};
      setTestResult(d.ok ? `Connected: ${Number(d.projects) || 0} project(s) visible.`
        : `Failed${d.stage ? ` at ${String(d.stage)}` : ""}: ${String(d.error || "no answer")}`);
    } catch (e) {
      setTestResult(e?.response?.status === 409 ? "Save a key first." : "The test could not run.");
    } finally {
      setBusy(false);
    }
  }

  async function removeKey() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const r = await api.delete("/admin/aurem-deploy/key");
      apply(r.data);
      setTestResult("");
    } catch (e) {
      setError(saveErrorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const status = !snap.configured ? "Not configured" : snap.enabled ? "Available to users" : "Switched off";

  return (
    <div data-testid="aurem-deploy-admin" style={{ padding: "24px 20px", maxWidth: 720 }}>
      <h2 style={{ fontSize: 18, margin: "0 0 4px", display: "flex", alignItems: "center", gap: 8 }}>
        <Rocket size={18} /> Aurem Deploy
      </h2>
      <p style={{ fontSize: 13, color: "var(--text-faint)", margin: "0 0 16px" }}>
        Add the Aurem Deploy API and choose whether users get a Deploy button on their Deploy page.
      </p>

      <div data-testid="aurem-deploy-admin-status" style={{ fontSize: 14, fontWeight: 600 }}>{status}</div>
      <div data-testid="aurem-deploy-admin-source" style={{ fontSize: 12, color: "var(--text-faint)", marginBottom: 12 }}>
        Key source: {SOURCE_LABEL[snap.source] || SOURCE_LABEL.none} · URL: {snap.apiUrl}
      </div>

      {snap.source === "env" && (
        <p data-testid="aurem-deploy-admin-env-note" style={{ fontSize: 12 }}>
          The server environment supplies the key (and the URL, if set there), so it wins over what is saved here.
          The on/off switch below still works.
        </p>
      )}
      {snap.keyUnreadable && (
        <p data-testid="aurem-deploy-admin-unreadable" role="alert" style={{ fontSize: 12, color: "var(--danger, #c0392b)" }}>
          A saved key exists but can't be decrypted (the server secret changed). Enter the key again.
        </p>
      )}

      <label style={{ display: "block", marginBottom: 12 }}>
        <span className="label-mini">API URL</span>
        <input data-testid="aurem-deploy-admin-url" className="input" value={urlInput} placeholder={snap.apiUrl}
               onChange={(e) => setUrlInput(e.target.value)} spellCheck={false} autoComplete="off" />
      </label>

      <label style={{ display: "block", marginBottom: 4 }}>
        <span className="label-mini">API key</span>
        <input data-testid="aurem-deploy-admin-key" className="input" type="password" value={keyInput}
               placeholder={snap.keyLast4 ? "Saved — type a new key to replace it" : "Paste the API key"}
               onChange={(e) => setKeyInput(e.target.value)} autoComplete="new-password" spellCheck={false} />
      </label>
      {snap.keyLast4 && (
        <div data-testid="aurem-deploy-admin-saved-key" style={{ fontSize: 12, color: "var(--text-faint)", marginBottom: 12 }}>
          Saved key ending …{snap.keyLast4}
        </div>
      )}

      <label style={{ display: "flex", alignItems: "center", gap: 8, margin: "12px 0" }}>
        <input data-testid="aurem-deploy-admin-enabled" type="checkbox" checked={enabledInput}
               onChange={(e) => setEnabledInput(e.target.checked)} />
        <span style={{ fontSize: 13 }}>Show the Deploy option to users</span>
      </label>

      {error && (
        <p data-testid="aurem-deploy-admin-error" role="alert" style={{ fontSize: 12, color: "var(--danger, #c0392b)" }}>{error}</p>
      )}

      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 8 }}>
        <button data-testid="aurem-deploy-admin-save" className="btn-primary" onClick={save} disabled={busy || !dirty}>
          <Save size={14} style={{ marginRight: 6 }} />Save
        </button>
        <button data-testid="aurem-deploy-admin-test" className="btn-ghost" onClick={testConnection} disabled={busy}>
          <Plug size={14} style={{ marginRight: 6 }} />Test connection
        </button>
        {snap.keyLast4 && !confirmRemove && (
          <button data-testid="aurem-deploy-admin-remove" className="btn-ghost" onClick={() => setConfirmRemove(true)} disabled={busy}>
            <Trash2 size={14} style={{ marginRight: 6 }} />Remove key
          </button>
        )}
        {confirmRemove && (
          <>
            <span style={{ fontSize: 12, alignSelf: "center" }}>Remove the saved key and switch Deploy off?</span>
            <button data-testid="aurem-deploy-admin-remove-confirm" className="btn-ghost" onClick={removeKey} disabled={busy}>
              Yes, remove
            </button>
            <button className="btn-ghost" onClick={() => setConfirmRemove(false)} disabled={busy}>Cancel</button>
          </>
        )}
      </div>

      {testResult && (
        <p data-testid="aurem-deploy-admin-test-result" style={{ fontSize: 12, marginTop: 10 }}>{testResult}</p>
      )}
    </div>
  );
}
