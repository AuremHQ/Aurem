/**
 * AuremDeployGate - shows its children only when an admin has made Aurem Deploy available.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, cleanup, waitFor } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn() } }));

import { api } from "../../lib/api";
import AuremDeployGate from "../AuremDeployGate";

beforeEach(() => api.get.mockReset());
afterEach(() => cleanup());

const Child = () => <div data-testid="child">deploy ui</div>;

describe("AuremDeployGate", () => {
  it("renders nothing until the server answers", async () => {
    let resolve;
    api.get.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    render(<AuremDeployGate><Child /></AuremDeployGate>);
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
    resolve({ data: { available: true } });
    expect(await screen.findByTestId("child")).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith("/aurem-deploy/availability");
  });

  it("shows the children when Deploy is available", async () => {
    api.get.mockResolvedValueOnce({ data: { available: true } });
    render(<AuremDeployGate><Child /></AuremDeployGate>);
    expect(await screen.findByTestId("child")).toBeInTheDocument();
  });

  it.each([[{ available: false }], [{}], [{ available: "true" }], [{ available: 1 }], [null], [undefined]])(
    "hides the children for %j", async (data) => {
      api.get.mockResolvedValueOnce({ data });
      render(<AuremDeployGate><Child /></AuremDeployGate>);
      await waitFor(() => expect(api.get).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 0));
      expect(screen.queryByTestId("child")).not.toBeInTheDocument();
    });

  it.each([[401], [403], [500], [undefined]])("hides the children when the request fails (%s)", async (status) => {
    api.get.mockRejectedValueOnce(Object.assign(new Error("x"), status ? { response: { status } } : {}));
    render(<AuremDeployGate><Child /></AuremDeployGate>);
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
  });

  it("does not update after unmount", async () => {
    let resolve;
    api.get.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    const { unmount } = render(<AuremDeployGate><Child /></AuremDeployGate>);
    unmount();
    resolve({ data: { available: true } });
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
  });
});
