/** Platform test 2027-01-01 · bug 4 — history rows say what really happened. */
import React from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, waitFor, cleanup } from "@testing-library/react";

vi.mock("../../lib/loopApi", () => ({ streamLoopEvents: vi.fn(), rollbackLoop: vi.fn() }));

import OperationHistory from "../OperationHistory.jsx";

afterEach(() => { cleanup(); vi.clearAllMocks(); });

async function row(item) {
  global.fetch = vi.fn(() => Promise.resolve({ ok: true, json: () => Promise.resolve({ items: [
    { loop_id: "abcdefgh1", op_type: "ship", step_count: 0, finished_at: "2027-01-01T10:00:00Z", ...item },
  ] }) }));
  render(<OperationHistory projectId="p1" activeLoopId={null} />);
  await waitFor(() => screen.getByTestId("op-history-row-collapsed-ship-abcdefgh"));
  return screen.getByTestId("op-history-row-collapsed-ship-abcdefgh");
}

describe("test_regression_iter2027_01a history wording", () => {
  it.each([
    [{ state: "completed", all_passed: true }, /saved to your code/i],
    [{ state: "completed", all_passed: true, via_pr: true }, /pull request/i],
    [{ state: "no_changes", all_passed: false }, /no changes made/i],
    [{ state: "cancelled", all_passed: false }, /cancelled/i],
    [{ state: "failed", all_passed: false }, /not saved/i],
  ])("%j", async (item, wording) => {
    const el = await row(item);
    expect(el).toHaveTextContent(wording);
    expect(el).not.toHaveTextContent(/0 steps|in progress/i);
    if (item.state !== "failed") expect(el).not.toHaveTextContent(/failed/i);
  });
});
