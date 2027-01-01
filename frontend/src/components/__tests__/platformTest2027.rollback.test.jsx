/** Platform test 2027-01-01 · bug 5 — rollback always ends in a visible answer. */
import React from "react";
import { readFileSync } from "fs";
import path from "path";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, act, cleanup } from "@testing-library/react";

vi.mock("../../lib/loopApi", () => ({
  streamLoopEvents: vi.fn(() => ({ abort: vi.fn() })),
  rollbackLoop: vi.fn(),
  getLoopStatus: vi.fn(),
}));

import { rollbackLoop, getLoopStatus } from "../../lib/loopApi";
import OperationHistory from "../OperationHistory.jsx";
import { ShippedRow, _resetRollbackRegistriesForTests } from "../LoopLiveFeed.jsx";

const tick = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

// A new id per test: the component remembers recent clicks per loop id.
let n = 0;
let id = "";
beforeEach(() => {
  id = `run${++n}abcdefgh`.slice(0, 8);
  vi.useFakeTimers();
  global.fetch = vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({ items: [
    { loop_id: id, op_type: "ship", state: "completed", all_passed: true,
      step_count: 0, commit_sha: "abc1234", finished_at: "2027-01-01T10:00:00Z" },
  ] }) }));
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks(); });

async function rollBack() {
  render(<OperationHistory projectId="p1" activeLoopId={null} />);
  await tick();
  fireEvent.click(screen.getByTestId(`op-history-rollback-btn-${id}`));
  fireEvent.click(screen.getByTestId("rollback-confirm-approve"));
  await tick();
}
const result = () => screen.getByTestId("op-history-rollback-result");

describe("test_regression_iter2027_01a rollback confirmation", () => {
  it("a rollback that finished at once is confirmed, and the button is free", async () => {
    rollbackLoop.mockResolvedValue({ ok: true, rollback_status: "done" });
    await rollBack();
    expect(result()).toHaveTextContent(/rolled back/i);
    expect(screen.queryByText(/rolling back/i)).toBeNull();
    expect(global.fetch).toHaveBeenCalledTimes(2); // history re-read
  });

  it("a server 'failed' answer is shown as failed, never as progress", async () => {
    rollbackLoop.mockResolvedValue({ ok: false, rollback_status: "failed", detail: "GitHub refused" });
    await rollBack();
    expect(result()).toHaveTextContent(/rollback failed.*GitHub refused/i);
  });

  it("a queued rollback is confirmed from the status check", async () => {
    rollbackLoop.mockResolvedValue({ ok: true, rollback_status: "queued" });
    getLoopStatus.mockResolvedValueOnce({ rollback_status: "running" })
      .mockResolvedValue({ rollback_status: "done" });
    await rollBack();
    await tick(6000);
    expect(result()).toHaveTextContent(/rolled back/i);
  });

  it("after 60 seconds with no answer it shows an error, then still reports the late result", async () => {
    rollbackLoop.mockResolvedValue({ ok: true, rollback_status: "queued" });
    getLoopStatus.mockResolvedValue({ rollback_status: "running" });
    await rollBack();
    await tick(63000);
    expect(result()).toHaveTextContent(/not confirmed after 60 seconds/i);
    expect(screen.queryByText("Rolling back…")).toBeNull();
    getLoopStatus.mockResolvedValue({ rollback_status: "done" });
    await tick(4000);
    expect(result()).toHaveTextContent(/rolled back/i);
  });

  it("stops asking after ten minutes", async () => {
    rollbackLoop.mockResolvedValue({ ok: true, rollback_status: "queued" });
    getLoopStatus.mockRejectedValue(new Error("offline"));
    await rollBack();
    await tick(11 * 60_000);
    const calls = getLoopStatus.mock.calls.length;
    await tick(30_000);
    expect(getLoopStatus.mock.calls.length).toBe(calls);
  });
});

describe("test_regression_iter2027_01a rollback confirmation · shipped row in chat", () => {
  beforeEach(() => _resetRollbackRegistriesForTests());
  const row = () => screen.getByTestId("loop-shipped-row-abc1234");
  async function rollBackRow() {
    render(<ShippedRow loopId={id} ship={{ shortSha: "abc1234" }} />);
    fireEvent.click(screen.getByTestId("loop-shipped-rollback-btn-abc1234"));
    fireEvent.click(screen.getByTestId("rollback-confirm-approve"));
    await tick();
  }

  it("shows 'rolled back' without waiting for the event stream", async () => {
    rollbackLoop.mockResolvedValue({ ok: true, rollback_status: "done" });
    await rollBackRow();
    expect(row()).toHaveAttribute("data-rollback-phase", "completed");
  });

  it("shows the failure reason", async () => {
    rollbackLoop.mockResolvedValue({ ok: false, rollback_status: "failed", detail: "GitHub refused" });
    await rollBackRow();
    expect(screen.getByTestId("loop-shipped-rollback-error")).toHaveTextContent("GitHub refused");
  });

  it("never stays on 'rolling back' beyond 60 seconds", async () => {
    rollbackLoop.mockResolvedValue({ ok: true, rollback_status: "queued" });
    getLoopStatus.mockResolvedValue({ rollback_status: "running" });
    await rollBackRow();
    await tick(63000);
    expect(row()).toHaveAttribute("data-rollback-phase", "failed");
    expect(screen.getByTestId("loop-shipped-rollback-error"))
      .toHaveTextContent(/not confirmed after 60 seconds/i);
  });
});

// Source contract only: these two screens need a full ship flow to mount.
describe("test_regression_iter2027_01a rollback confirmation · task rollback screens", () => {
  const read = (f) => readFileSync(path.resolve(__dirname, "..", f), "utf-8");
  it.each(["ShipConfirmModal.jsx", "MessageBubble.jsx"])("%s warns after 60 seconds", (f) => {
    const src = read(f);
    expect(src).toMatch(/ROLLBACK_SLOW_MS/);
    expect(src).toMatch(/ROLLBACK_SLOW_TEXT/);
  });
});

describe("test_regression_iter2027_01a rollback failure text", () => {
  it("never prints a raw exception from the server", async () => {
    rollbackLoop.mockResolvedValue({ ok: false, rollback_status: "failed",
      detail: 'Traceback (most recent call last): File "/app/backend/x.py", line 3' });
    await rollBack();
    expect(result()).toHaveTextContent("Rollback failed.");
    expect(result()).not.toHaveTextContent(/Traceback|\/app\//);
  });
});
