/**
 * AdminAuremDeploy — the admin tab where the owner adds the Aurem Deploy API URL + key
 * and switches Deploy on/off for users. The api module is mocked at the network edge.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, act, cleanup, waitFor } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() } }));
vi.mock("../Toast", () => ({ toast: vi.fn() }));

import { api } from "../../lib/api";
import AdminAuremDeploy from "../AdminAuremDeploy";

const KEY = "adk_TYPED_BY_ADMIN_0123456789abcdef";
const snap = (over = {}) => ({
  ok: true, configured: false, enabled: true, available: false, source: "none",
  api_url: "http://127.0.0.1:8900", url_source: "default", key_last4: null, key_unreadable: false,
  updated_at: null, updated_by: null, ...over,
});
const httpErr = (status, detail) => Object.assign(new Error("x"), { response: { status, data: { detail } } });

async function mount(initial = snap()) {
  api.get.mockResolvedValueOnce({ data: initial });
  render(<AdminAuremDeploy />);
  await screen.findByTestId("aurem-deploy-admin");
  await waitFor(() => expect(screen.getByTestId("aurem-deploy-admin-status")).toBeInTheDocument());
}

beforeEach(() => {
  Object.values(api).forEach((f) => f.mockReset());
});
afterEach(() => cleanup());

describe("AdminAuremDeploy", () => {
  it("loads the settings and shows 'not configured' by default", async () => {
    await mount();
    expect(api.get).toHaveBeenCalledWith("/admin/aurem-deploy");
    expect(screen.getByTestId("aurem-deploy-admin-status")).toHaveTextContent(/not configured/i);
    expect(screen.getByTestId("aurem-deploy-admin-save")).toBeDisabled();
  });

  it("the key field is a password field that does not autofill", async () => {
    await mount();
    const input = screen.getByTestId("aurem-deploy-admin-key");
    expect(input).toHaveAttribute("type", "password");
    expect(input).toHaveAttribute("autocomplete", "new-password");
    expect(input).toHaveValue("");
  });

  it("saving sends the typed URL and key, enables Deploy, then clears the key field", async () => {
    await mount();
    api.put.mockResolvedValueOnce({ data: snap({ configured: true, available: true, source: "admin", key_last4: KEY.slice(-4), url_source: "admin", api_url: "http://100.126.216.73" }) });
    fireEvent.change(screen.getByTestId("aurem-deploy-admin-url"), { target: { value: "http://100.126.216.73" } });
    fireEvent.change(screen.getByTestId("aurem-deploy-admin-key"), { target: { value: KEY } });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-save"));
    await waitFor(() => expect(api.put).toHaveBeenCalledTimes(1));
    expect(api.put).toHaveBeenCalledWith("/admin/aurem-deploy", { api_url: "http://100.126.216.73", api_key: KEY });
    await waitFor(() => expect(screen.getByTestId("aurem-deploy-admin-status")).toHaveTextContent(/available to users/i));
    expect(screen.getByTestId("aurem-deploy-admin-key")).toHaveValue("");
    expect(screen.getByTestId("aurem-deploy-admin-saved-key")).toHaveTextContent(KEY.slice(-4));
    expect(document.body.textContent).not.toContain(KEY);
  });

  it("sends only what changed (never an empty key)", async () => {
    await mount(snap({ configured: true, available: true, source: "admin", key_last4: "cdef", url_source: "admin", api_url: "http://a.test" }));
    api.put.mockResolvedValueOnce({ data: snap({ configured: true, enabled: false, available: false, source: "admin", key_last4: "cdef", url_source: "admin", api_url: "http://a.test" }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-enabled"));
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-save"));
    await waitFor(() => expect(api.put).toHaveBeenCalledTimes(1));
    expect(api.put.mock.calls[0][1]).toEqual({ enabled: false });
    await waitFor(() => expect(screen.getByTestId("aurem-deploy-admin-status")).toHaveTextContent(/switched off/i));
  });

  it("shows server-side validation errors as plain text", async () => {
    await mount();
    api.put.mockRejectedValueOnce(httpErr(422, "this address is not allowed"));
    fireEvent.change(screen.getByTestId("aurem-deploy-admin-url"), { target: { value: "http://169.254.169.254" } });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-save"));
    expect(await screen.findByTestId("aurem-deploy-admin-error")).toHaveTextContent("this address is not allowed");
  });

  it("renders a hostile error string as text, not HTML", async () => {
    await mount();
    api.put.mockRejectedValueOnce(httpErr(422, "<img src=x onerror=\"window.__pwned=1\">"));
    fireEvent.change(screen.getByTestId("aurem-deploy-admin-url"), { target: { value: "http://a.test" } });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-save"));
    const err = await screen.findByTestId("aurem-deploy-admin-error");
    expect(err.querySelector("img")).toBeNull();
    expect(window.__pwned).toBeUndefined();
  });

  it.each([
    [403, /only the owner/i], [503, /encrypt/i], [500, /couldn.t save/i],
  ])("a %s on save shows a clear message", async (status, re) => {
    await mount();
    api.put.mockRejectedValueOnce(httpErr(status, { error: "x" }));
    fireEvent.change(screen.getByTestId("aurem-deploy-admin-key"), { target: { value: KEY } });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-save"));
    expect(await screen.findByTestId("aurem-deploy-admin-error")).toHaveTextContent(re);
  });

  it("never shows a key the server should not have sent", async () => {
    await mount(snap({ configured: true, available: true, source: "admin", key_last4: "cdef", api_key: KEY, api_key_enc: "gAAAAxyz" }));
    expect(document.body.textContent).not.toContain(KEY);
    expect(document.body.textContent).not.toContain("gAAAAxyz");
  });

  it("explains that the server environment wins when it supplies the key", async () => {
    await mount(snap({ configured: true, available: true, source: "env", url_source: "env", api_url: "http://env.test" }));
    expect(screen.getByTestId("aurem-deploy-admin-env-note")).toBeInTheDocument();
    expect(screen.getByTestId("aurem-deploy-admin-source")).toHaveTextContent(/server environment/i);
  });

  it("warns when the stored key cannot be decrypted", async () => {
    await mount(snap({ key_unreadable: true }));
    expect(screen.getByTestId("aurem-deploy-admin-unreadable")).toBeInTheDocument();
  });

  it("test connection reports success with the project count", async () => {
    await mount(snap({ configured: true, source: "admin", key_last4: "cdef" }));
    api.post.mockResolvedValueOnce({ data: { ok: true, health: true, projects: 3 } });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-test"));
    expect(await screen.findByTestId("aurem-deploy-admin-test-result")).toHaveTextContent(/connected.*3/i);
    expect(api.post).toHaveBeenCalledWith("/admin/aurem-deploy/test");
  });

  it("test connection reports a failure stage without crashing", async () => {
    await mount(snap({ configured: true, source: "admin", key_last4: "cdef" }));
    api.post.mockResolvedValueOnce({ data: { ok: false, stage: "projects", error: "Aurem Deploy refused this request (HTTP 403)." } });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-test"));
    expect(await screen.findByTestId("aurem-deploy-admin-test-result")).toHaveTextContent(/HTTP 403/);
  });

  it("test connection with nothing saved says to save a key first (409)", async () => {
    await mount(snap({ configured: true, source: "admin", key_last4: "cdef" }));
    api.post.mockRejectedValueOnce(httpErr(409, undefined));
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-test"));
    expect(await screen.findByTestId("aurem-deploy-admin-test-result")).toHaveTextContent(/save a key first/i);
  });

  it("removing the key needs a second click and then calls DELETE", async () => {
    await mount(snap({ configured: true, available: true, source: "admin", key_last4: "cdef", url_source: "admin" }));
    api.delete.mockResolvedValueOnce({ data: snap({ enabled: false }) });
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-remove"));
    expect(api.delete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("aurem-deploy-admin-remove-confirm"));
    await waitFor(() => expect(api.delete).toHaveBeenCalledWith("/admin/aurem-deploy/key"));
    await waitFor(() => expect(screen.getByTestId("aurem-deploy-admin-status")).toHaveTextContent(/not configured/i));
    expect(screen.queryByTestId("aurem-deploy-admin-remove")).not.toBeInTheDocument();
  });

  it("the buttons cannot be double-clicked while a save is in flight", async () => {
    await mount();
    let resolve;
    api.put.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    fireEvent.change(screen.getByTestId("aurem-deploy-admin-key"), { target: { value: KEY } });
    const save = screen.getByTestId("aurem-deploy-admin-save");
    fireEvent.click(save);
    fireEvent.click(save);
    expect(api.put).toHaveBeenCalledTimes(1);
    await act(async () => { resolve({ data: snap({ configured: true, available: true, source: "admin", key_last4: KEY.slice(-4) }) }); });
  });

  it("a failing load shows an error instead of a blank page", async () => {
    api.get.mockRejectedValueOnce(httpErr(403, "Admin access required"));
    render(<AdminAuremDeploy />);
    expect(await screen.findByTestId("aurem-deploy-admin-load-error")).toBeInTheDocument();
  });
});
