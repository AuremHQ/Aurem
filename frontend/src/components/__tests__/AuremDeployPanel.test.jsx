/**
 * AuremDeployPanel — Deploy button + status + live URL for Aurem Deploy.
 *
 * The api module is mocked at the network edge; the component, its polling and
 * its URL/text safety rules are real. Timers are faked so polling is exact.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, act, cleanup } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() } }));

import { api } from "../../lib/api";
import AuremDeployPanel, {
  isSafeLiveUrl,
  formatDeployDate,
  unavailableReasonText,
  POLL_MS,
  MAX_POLL_MS,
} from "../AuremDeployPanel";

const project = { project_id: "p_one", name: "My App" };
const rec = (over = {}) => ({
  ok: true, deploy_id: "dep_1", project_id: "p_one", status: "queued", steps: [],
  live_url: null, sha: null, degraded: false, refresh_error: false, ...over,
});
const httpErr = (status, detail) => Object.assign(new Error("x"), { response: { status, data: { detail } } });

// Let promises settle, then run any timers due within `ms`.
async function tick(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  api.get.mockReset();
  api.post.mockReset();
  api.get.mockImplementation((url) =>
    url.endsWith("/deploys") ? Promise.resolve({ data: { ok: true, deploys: [] } }) : Promise.reject(new Error("unexpected " + url)));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

async function mount() {
  render(<AuremDeployPanel project={project} />);
  await tick(0);
}

describe("isSafeLiveUrl", () => {
  it.each([
    "https://app.auremcto.com/x", "https://auremcto.com", "https://a.b.auremcto.com/p?q=1",
  ])("accepts %s", (u) => expect(isSafeLiveUrl(u)).toBe(true));

  it.each([
    "http://app.auremcto.com", "https://evilauremcto.com", "https://auremcto.com.evil.io",
    "https://user@app.auremcto.com", "https://app.auremcto.com:8443", "javascript:alert(1)",
    "//app.auremcto.com", "https://evil.com\\@app.auremcto.com", "data:text/html,x", "", null, undefined, 5, {},
    "https://app.auremcto.com/ x", "https://127.0.0.1",
  ])("rejects %s", (u) => expect(isSafeLiveUrl(u)).toBe(false));
});

describe("formatDeployDate", () => {
  it("handles epoch seconds, epoch ms, numeric strings and ISO strings", () => {
    const expected = new Date(1766000000 * 1000).toLocaleString();
    expect(formatDeployDate(1766000000)).toBe(expected);
    expect(formatDeployDate(1766000000000)).toBe(expected);
    expect(formatDeployDate("1766000000")).toBe(expected);
    expect(formatDeployDate(new Date(1766000000 * 1000).toISOString())).toBe(expected);
  });

  it.each([null, undefined, "", 0, -5, NaN, "not-a-date", {}])(
    "renders nothing for %j", (v) => expect(formatDeployDate(v)).toBe(""));

  it("shows deploy time in the user's local timezone, not server time", () => {
    const utc = "2027-01-01T06:31:55Z";
    expect(formatDeployDate(utc, "America/Toronto")).toContain("1:31");
    expect(formatDeployDate(utc, "Asia/Kolkata")).toContain("12:01");
    // Default = browser/user timezone.
    expect(formatDeployDate(utc)).toBe(
      new Date(utc).toLocaleString(undefined, {
        timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      }));
  });
});

describe("unavailableReasonText", () => {
  it.each([
    ["disabled", /switched off by an admin/i],
    ["key_unreadable", /API key is not connected/i],
    ["not_configured", /API key is not connected/i],
    ["error", /couldn.t reach/i],
    ["unknown", /isn.t available right now/i],
    [undefined, /isn.t available right now/i],
  ])("%s -> %s", (reason, text) => expect(unavailableReasonText(reason)).toMatch(text));
});

describe("AuremDeployPanel", () => {
  it("shows an enabled Deploy button and loads history for the project", async () => {
    await mount();
    expect(api.get).toHaveBeenCalledWith("/projects/p_one/deploys");
    expect(screen.getByTestId("aurem-deploy-button")).toBeEnabled();
    expect(screen.getByTestId("aurem-deploy-button")).toHaveTextContent(/deploy now/i);
    expect(screen.getByTestId("aurem-deploy-api-connected")).toBeInTheDocument();
    expect(screen.queryByTestId("aurem-deploy-status")).not.toBeInTheDocument();
  });

  it("shows previous deploy logs and secret keys (never values), saves a secret", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "dep_old", status: "live", sha: "abcdef1234567",
              created_at: 1766000000,
              steps: [{ name: "backend-build", status: "ok" }] }),
      ] } });
      if (url.endsWith("/secrets")) return Promise.resolve({ data: { ok: true, keys: ["DATABASE_URL"] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    api.post.mockResolvedValueOnce({ data: { ok: true, keys: ["DATABASE_URL", "API_KEY"] } });
    await mount();
    expect(screen.getByTestId("aurem-deploy-history-row")).toHaveTextContent(/live/i);
    fireEvent.click(screen.getByTestId("aurem-deploy-history-toggle"));
    expect(screen.getByTestId("aurem-deploy-history-step")).toHaveTextContent(/backend-build/);
    expect(screen.getByTestId("aurem-deploy-secret-row")).toHaveTextContent("DATABASE_URL");
    fireEvent.change(screen.getByTestId("aurem-deploy-secret-key"), { target: { value: "API_KEY" } });
    fireEvent.change(screen.getByTestId("aurem-deploy-secret-value"), { target: { value: "s3cr3t" } });
    fireEvent.click(screen.getByTestId("aurem-deploy-secret-save"));
    await tick(0);
    expect(api.post).toHaveBeenCalledWith("/projects/p_one/secrets",
      { key: "API_KEY", value: "s3cr3t" });
    expect(screen.getAllByTestId("aurem-deploy-secret-row")).toHaveLength(2);
    expect(document.body.textContent).not.toContain("s3cr3t");
  });

  it("secrets: eye reveals saved token, Edit loads real value and becomes Save, Remove is gated", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [] } });
      if (url.endsWith("/secrets")) return Promise.resolve({ data: { ok: true, keys: ["A", "JWT_REFRESH_SECRET"] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    api.post.mockImplementation((url, body) => {
      if (url.endsWith("/reveal")) return Promise.resolve({ data: { ok: true, key: "JWT_REFRESH_SECRET", value: "old-token" } });
      return Promise.resolve({ data: { ok: true, keys: ["A", "JWT_REFRESH_SECRET"] } });
    });
    api.delete = vi.fn().mockResolvedValue({ data: { ok: true, keys: ["A"] } });
    await mount();
    const rows = screen.getAllByTestId("aurem-deploy-secret-row");
    expect(rows).toHaveLength(2);
    for (const r of rows) {
      expect(r.style.display).toBe("grid");
      expect(r.style.gridTemplateColumns).toContain("minmax(0, 1fr)");
    }
    expect(document.body.textContent).not.toContain("old-token");
    // Eye shows the saved token for that key only; eye again hides it.
    fireEvent.click(screen.getAllByTestId("aurem-deploy-secret-eye")[1]);
    await tick(0);
    expect(api.post).toHaveBeenCalledWith("/projects/p_one/secrets/JWT_REFRESH_SECRET/reveal");
    expect(screen.getByTestId("aurem-deploy-secret-revealed")).toHaveTextContent("old-token");
    fireEvent.click(screen.getAllByTestId("aurem-deploy-secret-eye")[1]);
    expect(screen.queryByTestId("aurem-deploy-secret-revealed")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("old-token");
    // Edit loads the REAL saved value, editable; Edit button becomes Save.
    fireEvent.click(screen.getAllByTestId("aurem-deploy-secret-edit")[1]);
    await tick(0);
    const editValue = screen.getByTestId("aurem-deploy-secret-edit-value");
    expect(editValue.value).toBe("old-token");
    expect(editValue.type).toBe("password");
    const editBtn = screen.getAllByTestId("aurem-deploy-secret-edit")[1];
    expect(editBtn).toHaveTextContent("Save");
    fireEvent.change(editValue, { target: { value: "new-token" } });
    fireEvent.click(editBtn);
    await tick(0);
    expect(api.post).toHaveBeenCalledWith("/projects/p_one/secrets",
      { key: "JWT_REFRESH_SECRET", value: "new-token" });
    expect(screen.queryByTestId("aurem-deploy-secret-edit-value")).not.toBeInTheDocument();
    expect(screen.getAllByTestId("aurem-deploy-secret-edit")[1]).toHaveTextContent("Edit");
    expect(document.body.textContent).not.toContain("new-token");
    // Remove is gated: first click only asks, Cancel keeps it, confirm deletes.
    fireEvent.click(screen.getAllByTestId("aurem-deploy-secret-delete")[1]);
    expect(api.delete).not.toHaveBeenCalled();
    expect(screen.getByTestId("aurem-deploy-secret-remove-confirm")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("aurem-deploy-secret-remove-cancel"));
    expect(api.delete).not.toHaveBeenCalled();
    expect(screen.queryByTestId("aurem-deploy-secret-remove-confirm")).not.toBeInTheDocument();
    fireEvent.click(screen.getAllByTestId("aurem-deploy-secret-delete")[1]);
    fireEvent.click(screen.getByTestId("aurem-deploy-secret-remove-yes"));
    await tick(0);
    expect(api.delete).toHaveBeenCalledWith("/projects/p_one/secrets/JWT_REFRESH_SECRET");
  });

  it("explains and disables the button when deploying is not configured (503)", async () => {
    api.get.mockRejectedValueOnce(httpErr(503, "Deploying is not available right now."));
    await mount();
    expect(screen.getByTestId("aurem-deploy-unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("aurem-deploy-button")).toBeDisabled();
  });

  it("clicking Deploy POSTs once, shows Queued, then follows building -> live and stops polling", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec({ created: true }) });
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [] } });
      const n = api.get.mock.calls.filter((c) => c[0].includes("/deploy/dep_1")).length;
      if (n === 1) return Promise.resolve({ data: rec({ status: "building", steps: [{ name: "clone", status: "ok" }, { name: "build", status: "running" }] }) });
      return Promise.resolve({ data: rec({ status: "live", live_url: "https://shop.auremcto.com" }) });
    });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(api.post.mock.calls[0][0]).toBe("/projects/p_one/deploy");
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/queued/i);

    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/building/i);
    expect(screen.getAllByTestId("aurem-deploy-step").map((s) => s.textContent)).toEqual(
      [expect.stringContaining("clone"), expect.stringContaining("build")]);

    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/live/i);
    const link = screen.getByTestId("aurem-deploy-live-url");
    expect(link).toHaveAttribute("href", "https://shop.auremcto.com");
    expect(link).toHaveAttribute("rel", expect.stringContaining("noopener"));
    expect(link).toHaveAttribute("target", "_blank");

    const calls = api.get.mock.calls.length;
    await tick(POLL_MS * 5);
    expect(api.get.mock.calls.length).toBe(calls); // terminal: no more polling
  });

  it("does not POST twice on a double click", async () => {
    await mount();
    let resolve;
    api.post.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    const btn = screen.getByTestId("aurem-deploy-button");
    fireEvent.click(btn);
    fireEvent.click(btn);
    fireEvent.click(btn);
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(btn).toBeDisabled();
    await act(async () => { resolve({ data: rec() }); });
  });

  it("resumes polling an in-flight deploy on load without starting a new one", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [rec({ status: "building" })] } });
      return Promise.resolve({ data: rec({ status: "building" }) });
    });
    await mount();
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/building/i);
    await tick(POLL_MS);
    expect(api.get.mock.calls.some((c) => c[0] === "/projects/p_one/deploy/dep_1")).toBe(true);
    expect(api.post).not.toHaveBeenCalled();
  });

  it("shows the last finished deploy without polling it", async () => {
    api.get.mockResolvedValueOnce({ data: { deploys: [rec({ status: "live", live_url: "https://x.auremcto.com" })] } });
    await mount();
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/live/i);
    const calls = api.get.mock.calls.length;
    await tick(POLL_MS * 3);
    expect(api.get.mock.calls.length).toBe(calls);
  });

  it("a failed deploy shows Failed, no link, and the button is usable again", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec() });
    api.get.mockImplementation((url) => url.endsWith("/deploys")
      ? Promise.resolve({ data: { deploys: [] } })
      : Promise.resolve({ data: rec({ status: "failed", steps: [{ name: "build", status: "failed" }], live_url: "https://x.auremcto.com" }) }));
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/failed/i);
    expect(screen.queryByTestId("aurem-deploy-live-url")).not.toBeInTheDocument();
    expect(screen.getByTestId("aurem-deploy-button")).toBeEnabled();
  });

  it.each([
    "javascript:alert(document.cookie)", "http://x.auremcto.com", "https://evil.example.com",
    "https://auremcto.com.evil.io", "https://user:pw@x.auremcto.com",
  ])("never renders a link for an unsafe live url (%s)", async (evil) => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec({ status: "live", live_url: evil }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/live/i);
    expect(screen.queryByTestId("aurem-deploy-live-url")).not.toBeInTheDocument();
    expect(document.querySelector("a[href]")).toBeNull();
  });

  it("renders deployer-derived strings as text, never as HTML", async () => {
    await mount();
    const evil = "<img src=x onerror=\"window.__pwned=1\"><script>window.__pwned=1</script>";
    api.post.mockResolvedValueOnce({ data: rec({ status: "building", steps: [{ name: evil, status: "<b>ok</b>" }] }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    const step = screen.getByTestId("aurem-deploy-step");
    expect(step.textContent).toContain(evil);
    expect(step.querySelector("img, script, b")).toBeNull();
    expect(window.__pwned).toBeUndefined();
  });

  it.each([
    [429, /too many/i], [403, /permission|access/i], [502, /couldn.t|try again/i], [500, /couldn.t|try again/i],
  ])("a %s on deploy shows a message and keeps the page working", async (status, re) => {
    await mount();
    api.post.mockRejectedValueOnce(httpErr(status, "x"));
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-error")).toHaveTextContent(re);
    expect(screen.getByTestId("aurem-deploy-button")).toBeEnabled();
  });

  it("a sanitized deployer 403 reason (sent as 502) is shown, not hidden", async () => {
    await mount();
    const reason = "Aurem Deploy refused this request (HTTP 403): "
      + "Aurem Deploy does not have GitHub access to this repository — "
      + "check the GitHub App is installed on it.";
    api.post.mockRejectedValueOnce(httpErr(502, reason));
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-error")).toHaveTextContent(/GitHub App is installed/);
    expect(screen.getByTestId("aurem-deploy-button")).toBeEnabled();
  });

  it("an error with no response (network down) is handled", async () => {
    await mount();
    api.post.mockRejectedValueOnce(new Error("Network Error"));
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-error")).toBeInTheDocument();
  });

  it("a polling failure keeps the last state and recovers on the next poll", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec() });
    let n = 0;
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [] } });
      n += 1;
      return n === 1 ? Promise.reject(httpErr(502, "x")) : Promise.resolve({ data: rec({ status: "building" }) });
    });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/queued/i);
    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/building/i);
  });

  it("stops polling after the maximum duration and says so", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec() });
    api.get.mockImplementation((url) => url.endsWith("/deploys")
      ? Promise.resolve({ data: { deploys: [] } })
      : Promise.resolve({ data: rec({ status: "building" }) }));
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(MAX_POLL_MS + POLL_MS * 2);
    expect(screen.getByTestId("aurem-deploy-timeout")).toBeInTheDocument();
    const calls = api.get.mock.calls.length;
    await tick(POLL_MS * 10);
    expect(api.get.mock.calls.length).toBe(calls);
  });

  it("unmounting stops polling", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec() });
    api.get.mockImplementation((url) => url.endsWith("/deploys")
      ? Promise.resolve({ data: { deploys: [] } })
      : Promise.resolve({ data: rec({ status: "building" }) }));
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(POLL_MS);
    cleanup();
    const calls = api.get.mock.calls.length;
    await tick(POLL_MS * 5);
    expect(api.get.mock.calls.length).toBe(calls);
  });

  it("switching project resets the panel and ignores a late answer for the old one", async () => {
    let resolveOld;
    api.get.mockImplementationOnce(() => new Promise((r) => { resolveOld = r; }));
    const { rerender } = render(<AuremDeployPanel project={{ project_id: "p_old" }} />);
    rerender(<AuremDeployPanel project={{ project_id: "p_new" }} />);
    await tick(0);
    await act(async () => { resolveOld({ data: { deploys: [rec({ project_id: "p_old", status: "live", live_url: "https://old.auremcto.com" })] } }); });
    expect(screen.queryByTestId("aurem-deploy-status")).not.toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith("/projects/p_new/deploys");
  });

  it("flags a degraded status view instead of hiding it", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec({ status: "building", degraded: true }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-degraded")).toBeInTheDocument();
  });

  it.each([
    ["disabled", /switched off by an admin/i],
    ["key_unreadable", /API key is not connected.*admin must reconnect it in Ora admin Deploy settings/i],
    ["not_configured", /API key is not connected.*admin must reconnect it in Ora admin Deploy settings/i],
    ["error", /couldn.t reach Aurem Deploy/i],
  ])("unavailable (%s): exact reason, Deploy Now disabled, history/secrets/domains still visible", async (reason, text) => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "dep_old", status: "live", created_at: "2026-12-20T10:30:00Z",
              steps: [{ name: "backend-build", status: "ok" }] }),
      ] } });
      if (url.endsWith("/secrets")) return Promise.resolve({ data: { ok: true, keys: ["DATABASE_URL"] } });
      if (url.endsWith("/domains")) return Promise.resolve({ data: { ok: true, domains: [
        { id: "dom_1", domain: "app.example.com", source: "custom", verified: true },
      ] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    render(<AuremDeployPanel project={project} deployStatus={{
      ok: true, available: false, reason, hosted: true, linked: true,
      live_url: "https://spg.deploy.auremcto.com",
    }} />);
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-unavailable")).toHaveTextContent(text);
    expect(screen.getByTestId("aurem-deploy-button")).toBeDisabled();
    expect(screen.getByTestId("aurem-deploy-history")).toBeInTheDocument();
    expect(screen.getByTestId("aurem-deploy-history-row")).toHaveTextContent(/live/i);
    expect(screen.getByTestId("aurem-deploy-secrets")).toBeInTheDocument();
    expect(screen.getByTestId("aurem-deploy-secret-row")).toHaveTextContent("DATABASE_URL");
    expect(screen.getByTestId("aurem-deploy-domains")).toBeInTheDocument();
    expect(screen.getByTestId("aurem-deploy-domain")).toHaveTextContent("app.example.com");
  });

  it("available deployStatus leaves Deploy Now enabled and shows no unavailable reason", async () => {
    render(<AuremDeployPanel project={project} deployStatus={{
      ok: true, available: true, reason: "available", hosted: true, linked: true, live_url: null,
    }} />);
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-button")).toBeEnabled();
    expect(screen.queryByTestId("aurem-deploy-unavailable")).not.toBeInTheDocument();
  });

  it.each([["/deploys"], ["/secrets"], ["/domains"]])(
    "a 503 from %s marks the panel unavailable (reason unknown), sections still visible", async (suffix) => {
      api.get.mockImplementation((url) => {
        if (url.endsWith(suffix)) return Promise.reject(httpErr(503, "not available"));
        if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [] } });
        if (url.endsWith("/secrets")) return Promise.resolve({ data: { ok: true, keys: [] } });
        if (url.endsWith("/domains")) return Promise.resolve({ data: { ok: true, domains: [] } });
        return Promise.reject(new Error("unexpected " + url));
      });
      await mount();
      expect(screen.getByTestId("aurem-deploy-unavailable"))
        .toHaveTextContent(/isn.t available right now/i);
      expect(screen.getByTestId("aurem-deploy-button")).toBeDisabled();
      expect(screen.getByTestId("aurem-deploy-history")).toBeInTheDocument();
      expect(screen.getByTestId("aurem-deploy-secrets")).toBeInTheDocument();
      expect(screen.getByTestId("aurem-deploy-domains")).toBeInTheDocument();
    });

  it("history dates render from ISO strings and epoch seconds, never Invalid Date", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "dep_iso", status: "live", created_at: "2026-12-20T10:30:00Z" }),
        rec({ deploy_id: "dep_epoch", status: "live", created_at: 1766000000 }),
        rec({ deploy_id: "dep_bad", status: "failed", created_at: "not-a-date" }),
      ] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    await mount();
    const rows = screen.getAllByTestId("aurem-deploy-history-row");
    expect(rows).toHaveLength(3);
    expect(rows[0].textContent).toContain(new Date("2026-12-20T10:30:00Z").toLocaleString());
    expect(rows[1].textContent).toContain(new Date(1766000000 * 1000).toLocaleString());
    expect(document.body.textContent).not.toContain("Invalid Date");
  });

  it("an unknown status does not claim success", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec({ status: "unknown" }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-status")).not.toHaveTextContent(/live|failed/i);
  });

  it("the preview Deploy button request starts deployment once and shows only the success message", async () => {
    api.post.mockResolvedValueOnce({ data: rec() });
    api.get.mockImplementation((url) => url.endsWith("/deploys")
      ? Promise.resolve({ data: { deploys: [] } })
      : Promise.resolve({ data: rec({ status: "live", live_url: "https://shop.auremcto.com" }) }));
    render(<AuremDeployPanel project={project}
      autoDeployRequest={{ id: 1, projectId: "p_one" }} />);
    await tick(0);
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(api.post).toHaveBeenCalledWith("/projects/p_one/deploy");
    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-result"))
      .toHaveTextContent("Deployment successfully finished.");
  });

  it("a failed requested deployment shows the failed message and Try again starts a new one", async () => {
    api.post.mockResolvedValueOnce({ data: rec() });
    api.get.mockImplementation((url) => url.endsWith("/deploys")
      ? Promise.resolve({ data: { deploys: [] } })
      : Promise.resolve({ data: rec({ status: "failed" }) }));
    render(<AuremDeployPanel project={project}
      autoDeployRequest={{ id: 1, projectId: "p_one" }} />);
    await tick(0);
    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-result"))
      .toHaveTextContent(/deployment failed/i);
    api.post.mockResolvedValueOnce({ data: rec({ deploy_id: "dep_2" }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-try-again"));
    await tick(0);
    expect(api.post).toHaveBeenCalledTimes(2);
  });

  it("a Deploy request for another project never starts this project's deployment", async () => {
    render(<AuremDeployPanel project={project}
      autoDeployRequest={{ id: 1, projectId: "p_other" }} />);
    await tick(POLL_MS);
    expect(api.post).not.toHaveBeenCalled();
  });

  it("deploy status: three aligned columns, status colours, step colours", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "d1", status: "live", sha: "4a9485ec1a43", created_at: "2027-01-01T06:31:55Z",
              steps: [{ name: "preflight", status: "pass" }, { name: "frontend-build", status: "skipped" }] }),
        rec({ deploy_id: "d2", status: "failed", sha: "cdfc0cc1234", created_at: "2026-12-25T15:36:37Z" }),
        rec({ deploy_id: "d3", status: "unknown", sha: "c5850831234", created_at: "2027-01-01T06:14:54Z" }),
        rec({ deploy_id: "d4", status: "failed", sha: null, created_at: "2026-12-30T23:46:29Z" }),
      ] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    await mount();
    const cols = screen.getAllByTestId("aurem-deploy-history-columns");
    expect(cols).toHaveLength(4);
    expect(cols[0].style.display).toBe("grid");
    expect(screen.getAllByTestId("aurem-deploy-history-status").map((e) => e.textContent.trim()))
      .toEqual(["Live", "Failed", "unknown", "Failed"]);
    expect(screen.getAllByTestId("aurem-deploy-history-sha").map((e) => e.textContent.trim()))
      .toEqual(["4a9485e", "cdfc0cc", "c585083", "—"]);
    expect(screen.getAllByTestId("aurem-deploy-history-time")[0].textContent)
      .toContain(new Date("2027-01-01T06:31:55Z").toLocaleString());
    expect(screen.getAllByTestId("aurem-deploy-history-status")[0].style.color).toBe("rgb(22, 163, 74)");
    expect(screen.getAllByTestId("aurem-deploy-history-status")[1].style.color).toBe("rgb(220, 38, 38)");
    expect(screen.getAllByTestId("aurem-deploy-history-status")[2].style.color).toBe("rgb(107, 114, 128)");
    fireEvent.click(screen.getAllByTestId("aurem-deploy-history-toggle")[0]);
    const steps = screen.getAllByTestId("aurem-deploy-history-step");
    expect(steps[0].style.display).toBe("grid");
    expect(screen.getAllByTestId("aurem-deploy-step-status").slice(-2).map((e) => e.style.color))
      .toEqual(["rgb(22, 163, 74)", "rgb(107, 114, 128)"]);
  });

  it("previous deploy row click opens its details, click again closes", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "d1", status: "live", sha: "4a9485ec1a43", created_at: "2027-01-01T06:31:55Z",
              steps: [{ name: "preflight", status: "pass" }, { name: "health-gate", status: "pass" }] }),
        rec({ deploy_id: "d2", status: "failed", sha: "cdfc0cc1234", created_at: "2026-12-25T15:36:37Z",
              steps: [{ name: "pull", status: "failed" }] }),
      ] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    await mount();
    const toggles = screen.getAllByTestId("aurem-deploy-history-toggle");
    expect(toggles).toHaveLength(2);
    expect(toggles[0]).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("aurem-deploy-history-details")).toBeNull();
    fireEvent.click(toggles[0]);
    expect(toggles[0]).toHaveAttribute("aria-expanded", "true");
    const details = screen.getByTestId("aurem-deploy-history-details");
    expect(details).toHaveTextContent(/preflight/);
    expect(details).toHaveTextContent(/health-gate/);
    expect(details).toHaveTextContent(/4a9485ec1a43/);
    // Dusri row kholo to pehli band, dusri ki details.
    fireEvent.click(toggles[1]);
    expect(toggles[0]).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("aurem-deploy-history-details")).toHaveTextContent(/pull/);
    fireEvent.click(toggles[1]);
    expect(toggles[1]).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("aurem-deploy-history-details")).toBeNull();
  });

  it("latest deploy rollback: confirmation first, only then the real rollback starts", async () => {
    const fromSha = "4a9485ec1a43cc603c3d035c4496edc5a9cdbef6";
    const toSha = "c5850831234567890abcdef1234567890abcdef1";
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "d1", status: "live", sha: fromSha, created_at: "2027-01-01T06:31:55Z",
              steps: [{ name: "health-gate", status: "pass" }] }),
        rec({ deploy_id: "d2", status: "live", sha: toSha, created_at: "2027-01-01T06:09:37Z",
              steps: [{ name: "pull", status: "pass" }] }),
      ] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    api.post.mockResolvedValue({ data: rec({ deploy_id: "dep_rb", status: "queued", sha: toSha }) });
    await mount();
    fireEvent.click(screen.getAllByTestId("aurem-deploy-history-toggle")[0]);
    // Rollback sirf latest deploy par hai.
    expect(screen.getAllByTestId("aurem-deploy-rollback")).toHaveLength(1);
    fireEvent.click(screen.getByTestId("aurem-deploy-rollback"));
    // Confirmation gate: abhi tak koi rollback request nahi gayi.
    expect(api.post).not.toHaveBeenCalled();
    const confirmBox = screen.getByTestId("aurem-deploy-rollback-confirm");
    expect(confirmBox).toHaveTextContent(/4a9485e/);
    expect(confirmBox).toHaveTextContent(/c585083/);
    fireEvent.click(screen.getByTestId("aurem-deploy-rollback-cancel"));
    expect(api.post).not.toHaveBeenCalled();
    expect(screen.queryByTestId("aurem-deploy-rollback-confirm")).toBeNull();
    // Dobara kholo, confirm karo — tab asal rollback pipeline chalegi.
    fireEvent.click(screen.getByTestId("aurem-deploy-rollback"));
    fireEvent.click(screen.getByTestId("aurem-deploy-rollback-yes"));
    await tick(0);
    expect(api.post).toHaveBeenCalledTimes(1);
    expect(api.post).toHaveBeenCalledWith("/projects/p_one/rollback",
      { confirm: true, from_sha: fromSha, to_sha: toSha });
    expect(screen.getByTestId("aurem-deploy-rollback-result"))
      .toHaveTextContent(/rollback started/i);
  });

  it("deploy timer ticks while running and stops at final time on success and fail", async () => {
    await mount();
    api.post.mockResolvedValueOnce({ data: rec() });
    let polls = 0;
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [] } });
      polls += 1;
      return Promise.resolve({ data: rec({ status: polls < 2 ? "building" : "live" }) });
    });
    fireEvent.click(screen.getByTestId("aurem-deploy-button"));
    await tick(0);
    expect(screen.getByTestId("aurem-deploy-timer")).toHaveTextContent("00:00");
    await tick(5000);
    expect(screen.getByTestId("aurem-deploy-timer")).toHaveTextContent("00:05");
    await tick(POLL_MS);
    expect(screen.getByTestId("aurem-deploy-status")).toHaveTextContent(/live/i);
    const finalText = screen.getByTestId("aurem-deploy-timer").textContent;
    await tick(10000);
    expect(screen.getByTestId("aurem-deploy-timer").textContent).toBe(finalText);
  });

  it("no rollback button when there is no previous live deploy to go back to", async () => {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "d1", status: "live", sha: "4a9485ec1a43cc603c3d035c4496edc5a9cdbef6",
              created_at: "2027-01-01T06:31:55Z" }),
        rec({ deploy_id: "d2", status: "failed", sha: "cdfc0cc1234567890abcdef1234567890abcdef",
              created_at: "2026-12-25T15:36:37Z" }),
      ] } });
      return Promise.reject(new Error("unexpected " + url));
    });
    await mount();
    fireEvent.click(screen.getAllByTestId("aurem-deploy-history-toggle")[0]);
    expect(screen.queryByTestId("aurem-deploy-rollback")).toBeNull();
  });
});

describe("test_regression_iter2027_01a deploy rollback ends in a visible answer", () => {
  const fromSha = "4a9485ec1a43cc603c3d035c4496edc5a9cdbef6";
  const toSha = "c5850831234567890abcdef1234567890abcdef1";
  async function rollBack(statusNow) {
    api.get.mockImplementation((url) => {
      if (url.endsWith("/deploys")) return Promise.resolve({ data: { deploys: [
        rec({ deploy_id: "d1", status: "live", sha: fromSha, created_at: "2027-01-01T06:31:55Z" }),
        rec({ deploy_id: "d2", status: "live", sha: toSha, created_at: "2027-01-01T06:09:37Z" }),
      ] } });
      return Promise.resolve({ data: rec({ deploy_id: "dep_rb", status: statusNow(), sha: toSha }) });
    });
    api.post.mockResolvedValue({ data: rec({ deploy_id: "dep_rb", status: "queued", sha: toSha }) });
    await mount();
    fireEvent.click(screen.getAllByTestId("aurem-deploy-history-toggle")[0]);
    fireEvent.click(screen.getByTestId("aurem-deploy-rollback"));
    fireEvent.click(screen.getByTestId("aurem-deploy-rollback-yes"));
    await tick(0);
  }
  const result = () => screen.getByTestId("aurem-deploy-rollback-result");

  it("says rolled back once the old version is live", async () => {
    await rollBack(() => "live");
    await tick(POLL_MS);
    expect(result()).toHaveTextContent(/^Rolled back — c585083 is live/);
  });

  it("says failed when the rollback deploy fails", async () => {
    await rollBack(() => "failed");
    await tick(POLL_MS);
    expect(result()).toHaveTextContent(/rollback failed/i);
  });

  it("shows an error after 60 seconds, then the late result", async () => {
    let status = "building";
    await rollBack(() => status);
    await tick(61_000);
    expect(result()).toHaveTextContent(/not confirmed after 60 seconds/i);
    status = "live";
    await tick(POLL_MS);
    expect(result()).toHaveTextContent(/^Rolled back/);
  });
});
