/** Platform test 2027-01-01 · bug 7 — the same notice is one row with a count. */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup, waitFor } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), post: vi.fn() } }));

import { api } from "../../lib/api";
import { UserNotificationBell } from "../dashboard/v2/UserNotificationBell.jsx";

// Same shape services/notifications.py returns.
const n = (id, over = {}) => ({
  notif_id: id, type: "ship_failed", text: "Your change could not be saved",
  project_id: "p1", read_at: null, persistent: true, created_at: 1798797600, ...over,
});

beforeEach(() => {
  api.get.mockResolvedValue({ data: {
    items: [n("a"), n("b"), n("c", { read_at: 1798797700 }), n("d", { text: "other" }),
            n("e", { project_id: "p2" })],
    unread_count: 4,
  } });
  api.post.mockResolvedValue({ data: {} });
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

async function open() {
  render(<UserNotificationBell />);
  await waitFor(() => expect(api.get).toHaveBeenCalled());
  fireEvent.click(screen.getByTestId("user-notification-bell-trigger"));
  await screen.findByTestId("user-notification-item-a");
}

describe("test_regression_iter2027_01a grouped notifications", () => {
  it("shows one row per same notice, with its count", async () => {
    await open();
    expect(screen.queryByTestId("user-notification-item-b")).toBeNull();
    expect(screen.queryByTestId("user-notification-item-c")).toBeNull();
    expect(screen.getByTestId("user-notification-count-a")).toHaveTextContent("3×");
  });

  it("keeps different text or different project apart", async () => {
    await open();
    expect(screen.getByTestId("user-notification-item-d")).toBeInTheDocument();
    expect(screen.getByTestId("user-notification-item-e")).toBeInTheDocument();
    expect(screen.queryByTestId("user-notification-count-d")).toBeNull();
  });

  it("opening a group marks every unread one in it as read", async () => {
    await open();
    fireEvent.click(screen.getByTestId("user-notification-item-a"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(2));
    expect(api.post.mock.calls.map((c) => c[0]).sort()).toEqual(
      ["/notifications/a/read", "/notifications/b/read"]);
  });
});

describe("test_regression_iter2027_01a grouped notifications · badge", () => {
  it("counts groups, not repeats", async () => {
    render(<UserNotificationBell />);
    await waitFor(() => expect(screen.getByTestId("user-notification-bell-count")).toHaveTextContent("3"));
  });
});
