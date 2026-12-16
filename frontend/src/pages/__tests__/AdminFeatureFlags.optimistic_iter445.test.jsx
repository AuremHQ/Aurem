/**
 * iter445 — feature-flag toggle flips on screen at once, reverts with an
 * error toast if the server rejects it, and ends on the SERVER's value
 * (the endpoint flips server-side, so the client must not assume).
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";

const get = vi.fn();
const post = vi.fn();
const toast = vi.fn();
vi.mock("../../lib/api", () => ({ api: { get: (...a) => get(...a), post: (...a) => post(...a), delete: vi.fn() } }));
vi.mock("../../components/Toast", () => ({ toast: (...a) => toast(...a) }));

import AdminFeatureFlags from "../AdminFeatureFlags";

const FLAG = { flag: "kit_apply_enabled", enabled: false, description: "d", user_overrides: {} };

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function mountPage() {
  get.mockResolvedValue({ data: { flags: [{ ...FLAG }] } });
  render(<AdminFeatureFlags />);
  return await screen.findByTestId("flag-toggle-kit_apply_enabled");
}

const bg = (el) => el.style.background || el.style.backgroundColor;

beforeEach(() => { get.mockReset(); post.mockReset(); toast.mockReset(); });

describe("AdminFeatureFlags optimistic toggle", () => {
  it("shows ON immediately, before the server answers", async () => {
    const btn = await mountPage();
    const before = bg(btn);
    const d = deferred();
    post.mockReturnValue(d.promise);
    fireEvent.click(btn);
    await waitFor(() => expect(bg(screen.getByTestId("flag-toggle-kit_apply_enabled"))).not.toBe(before));
    expect(post).toHaveBeenCalledWith("/admin/feature-flags/kit_apply_enabled/toggle");
    await act(async () => { d.resolve({ data: { enabled: true } }); });
    expect(toast).not.toHaveBeenCalled();
  });

  it("reverts and toasts an error when the request fails", async () => {
    const btn = await mountPage();
    const before = bg(btn);
    post.mockRejectedValue(new Error("403"));
    fireEvent.click(btn);
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(toast.mock.calls[0][0].kind).toBe("error");
    await waitFor(() => expect(bg(screen.getByTestId("flag-toggle-kit_apply_enabled"))).toBe(before));
  });

  it("settles on the server value when it differs from the guess", async () => {
    const btn = await mountPage();
    const before = bg(btn);
    post.mockResolvedValue({ data: { enabled: false } });
    fireEvent.click(btn);
    await waitFor(() => expect(post).toHaveBeenCalled());
    await waitFor(() => expect(bg(screen.getByTestId("flag-toggle-kit_apply_enabled"))).toBe(before));
  });

  it("does not send a second toggle while one is in flight", async () => {
    const btn = await mountPage();
    const d = deferred();
    post.mockReturnValue(d.promise);
    fireEvent.click(btn);
    fireEvent.click(btn);
    expect(post).toHaveBeenCalledTimes(1);
    await act(async () => { d.resolve({ data: { enabled: true } }); });
  });
});
