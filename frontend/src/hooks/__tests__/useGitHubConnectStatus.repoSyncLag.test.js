/**
 * useGitHubConnectStatus.repoSyncLag.test.js — Connect-flow
 * investigation fix (2026-09-01), Bug-2 (Mike Froedge) / Bug-3
 * (Michael Pelletier) — confirmed shared root: `installation_active`
 * (GitHub confirmed the grant) was being treated the same as "not
 * connected yet" whenever the popup closed, even though real
 * production installs can have `installation_active: true` with an
 * empty repo list for well over an hour. That flipped a genuine
 * success into a false "denied".
 */
import { renderHook, act } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("../../lib/api", () => ({
  // Fix #1 (2026-11-17) added a link-token mint: the hook POSTs
  // /github/oauth/link-token on mount AND in startConnect(). The mock
  // must provide `post` resolving a link_token, otherwise startConnect
  // throws synchronously (or its mint .catch aborts the flow: popup
  // closed + polling stopped) and no poll tick ever runs.
  api: { get: vi.fn(), post: vi.fn() },
  API_BASE: "https://api.test",
  getToken: () => "fake-token",
}));
vi.mock("../../lib/githubFunnel", () => ({ trackFunnel: vi.fn() }));

import useGitHubConnectStatus from "../useGitHubConnectStatus.js";
import { api } from "../../lib/api";
import { trackFunnel } from "../../lib/githubFunnel";

function fakePopup() {
  // location:{} — startConnect's mint navigates the popup via
  // popup.location.href; without it the mint .then throws and its
  // .catch aborts the connect flow (popup closed, polling stopped).
  return { closed: false, close: vi.fn(), location: {} };
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  api.post.mockResolvedValue({ data: { link_token: "test-link-token" } });
});
afterEach(() => { vi.useRealTimers(); });

describe("Bug-2/Bug-3 shared root — installation_active vs state===connected", () => {
  it("t_no_false_denied_when_installation_active_but_repos_still_empty", async () => {
    const popup = fakePopup();
    vi.spyOn(window, "open").mockReturnValue(popup);
    // Initial mount: nothing installed yet (this is the FIRST time
    // this session — 2026-09-09-c's new-or-changed diff needs a
    // realistic "before" snapshot, i.e. nothing existed before
    // startConnect() was called, otherwise it can't tell this apart
    // from a stale pre-existing installation from a past session).
    api.get.mockResolvedValueOnce({
      data: { installation_active: false, state: "pending", installations: [] },
    });
    // First poll tick: install succeeded, but GitHub's repo list is
    // still empty (real production case — can last well over an
    // hour). The popup already auto-closed (bridge closes in 400ms).
    api.get.mockResolvedValue({
      data: { installation_active: true, state: "pending",
              installations: [{ installation_id: 1, repositories: [] }] },
    });

    const { result } = renderHook(() => useGitHubConnectStatus());
    await act(async () => { await Promise.resolve(); }); // initial mount fetch

    act(() => { result.current.startConnect(); });
    popup.closed = true; // bridge already closed the popup

    await act(async () => {
      vi.advanceTimersByTime(2500);
      await Promise.resolve();
    });

    expect(result.current.denied).toBe(false);
    expect(result.current.connecting).toBe(false);
    expect(trackFunnel).toHaveBeenCalledWith("app_install_granted", "wizard");
    expect(trackFunnel).not.toHaveBeenCalledWith(
      "app_install_denied", "wizard", expect.anything(),
    );
  });

  it("t_denied_still_fires_when_truly_no_installation", async () => {
    const popup = fakePopup();
    vi.spyOn(window, "open").mockReturnValue(popup);
    api.get.mockResolvedValue({
      data: { installation_active: false, state: "pending", installations: [] },
    });

    const { result } = renderHook(() => useGitHubConnectStatus());
    await act(async () => { await Promise.resolve(); });

    act(() => { result.current.startConnect(); });
    popup.closed = true; // user genuinely closed without installing

    await act(async () => {
      vi.advanceTimersByTime(2500);
      await Promise.resolve();
    });

    // 2026-09-12 — grace window fix: a closed popup no longer declares
    // denial on the very next tick — it spends ~2s re-checking first
    // (2 re-checks, 1s apart) in case the backend's webhook was just
    // still catching up. Still truly nothing installed here, so it
    // must still correctly end in `denied` once that grace window
    // elapses with no change.
    expect(result.current.denied).toBe(false);
    await act(async () => { await vi.advanceTimersByTimeAsync(2200); });

    expect(result.current.denied).toBe(true);
    expect(trackFunnel).toHaveBeenCalledWith(
      "app_install_denied", "wizard", { reason: "popup_closed" },
    );
  });

  it("t_background_sync_keeps_polling_until_repos_populate_then_stops", async () => {
    const popup = fakePopup();
    vi.spyOn(window, "open").mockReturnValue(popup);
    let call = 0;
    api.get.mockImplementation(async () => {
      call += 1;
      if (call === 1) return { data: { installation_active: false, state: "pending", installations: [] } };
      return { data: {
        installation_active: true, state: call === 2 ? "pending" : "connected",
        installations: [{ installation_id: 1, repositories: call === 2 ? [] : [{ full_name: "org/repo" }] }],
      } };
    });

    const { result } = renderHook(() => useGitHubConnectStatus());
    await act(async () => { await Promise.resolve(); }); // call 1 (initial mount)

    act(() => { result.current.startConnect(); });
    await act(async () => {
      vi.advanceTimersByTime(2500); // poll tick -> call 2, still pending -> starts bg sync
      await Promise.resolve();
    });
    expect(result.current.status.state).toBe("pending");

    await act(async () => {
      vi.advanceTimersByTime(5000); // bg sync tick -> call 3, now connected
      await Promise.resolve();
    });
    expect(result.current.status.state).toBe("connected");

    const callsAfterConnected = call;
    await act(async () => {
      vi.advanceTimersByTime(20_000); // bg sync should have stopped
      await Promise.resolve();
    });
    expect(call).toBe(callsAfterConnected);
  });
});
