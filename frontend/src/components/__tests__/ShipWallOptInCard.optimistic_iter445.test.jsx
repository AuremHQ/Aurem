/**
 * iter445 — the Ship Wall opt-in toggle updates the screen immediately,
 * sends the request in the background, and rolls back with a visible
 * message when it fails (it used to wait for the server and swallow errors).
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";

const post = vi.fn();
const toast = vi.fn();
vi.mock("../../lib/api", () => ({ api: { post: (...a) => post(...a) } }));
vi.mock("../Toast", () => ({ toast: (...a) => toast(...a) }));

import ShipWallOptInCard from "../ShipWallOptInCard";

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

beforeEach(() => { post.mockReset(); toast.mockReset(); });

describe("ShipWallOptInCard optimistic toggle", () => {
  it("calls onChange(true) BEFORE the request finishes", async () => {
    const d = deferred();
    post.mockReturnValue(d.promise);
    const onChange = vi.fn();
    render(<ShipWallOptInCard me={{ wall_opt_in: false }} onChange={onChange} />);
    fireEvent.click(screen.getByTestId("ship-wall-opt-toggle"));
    expect(onChange).toHaveBeenCalledWith(true);
    expect(post).toHaveBeenCalledWith("/wall/opt-in");
    await act(async () => { d.resolve({}); });
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  it("opting out hits /wall/opt-out and shows false immediately", async () => {
    post.mockResolvedValue({});
    const onChange = vi.fn();
    render(<ShipWallOptInCard me={{ wall_opt_in: true }} onChange={onChange} />);
    fireEvent.click(screen.getByTestId("ship-wall-opt-toggle"));
    expect(onChange).toHaveBeenCalledWith(false);
    expect(post).toHaveBeenCalledWith("/wall/opt-out");
  });

  it("rolls back and tells the user when the request fails", async () => {
    post.mockRejectedValue(new Error("500"));
    const onChange = vi.fn();
    render(<ShipWallOptInCard me={{ wall_opt_in: false }} onChange={onChange} />);
    fireEvent.click(screen.getByTestId("ship-wall-opt-toggle"));
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(2));
    expect(onChange.mock.calls[0][0]).toBe(true);
    expect(onChange.mock.calls[1][0]).toBe(false);
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast.mock.calls[0][0].kind).toBe("error");
  });

  it("ignores a second click while the first request is in flight", async () => {
    const d = deferred();
    post.mockReturnValue(d.promise);
    const onChange = vi.fn();
    render(<ShipWallOptInCard me={{ wall_opt_in: false }} onChange={onChange} />);
    const btn = screen.getByTestId("ship-wall-opt-toggle");
    fireEvent.click(btn);
    fireEvent.click(btn);
    expect(post).toHaveBeenCalledTimes(1);
    await act(async () => { d.resolve({}); });
  });
});
