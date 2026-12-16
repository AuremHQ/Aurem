import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";

const get = vi.fn();
const post = vi.fn();
vi.mock("../../lib/api", () => ({
  api: { get: (...a) => get(...a), post: (...a) => post(...a), delete: vi.fn() },
  API_BASE: "http://x",
}));
vi.mock("../../lib/copyText", () => ({ copyText: vi.fn(async () => true) }));
vi.mock("../../components/Shell", () => ({
  __esModule: true,
  default: ({ children }) => <div>{children}</div>,
  PageHeader: ({ title }) => <h1>{title}</h1>,
}));
vi.mock("../../components/nav/RailShell", () => ({
  __esModule: true,
  default: ({ children }) => <div>{children}</div>,
}));

import Automations from "../Automations.jsx";

const ROW = { _id: "a1", name: "Nightly", repo_full_name: "o/r", trigger: "push",
              branch_filter: "main", enabled: true };

beforeEach(() => {
  get.mockReset(); post.mockReset();
  get.mockResolvedValue({ data: { automations: [{ ...ROW }] } });
});

describe("Automations toggle (audit 2026-12-14)", () => {
  it("failed toggle rolls back and tells the user", async () => {
    post.mockRejectedValue(new Error("Network Error"));
    render(<Automations />);
    const btn = await screen.findByTestId("toggle-a1");
    expect(btn.textContent).toMatch(/Enabled/);
    fireEvent.click(btn);
    await waitFor(() => expect(screen.getByTestId("auto-err")).toBeTruthy());
    expect(screen.getByTestId("toggle-a1").textContent).toMatch(/Enabled/);
    expect(screen.getByTestId("auto-err").textContent).toMatch(/not changed|try again/i);
  });

  it("server detail is shown when the API gives one", async () => {
    post.mockRejectedValue({ response: { data: { detail: "Not allowed" } } });
    render(<Automations />);
    fireEvent.click(await screen.findByTestId("toggle-a1"));
    await waitFor(() => expect(screen.getByTestId("auto-err").textContent).toMatch(/Not allowed/));
  });

  it("success flips at once, before the server answers", async () => {
    let release;
    post.mockImplementation(() => new Promise((r) => { release = r; }));
    get.mockResolvedValueOnce({ data: { automations: [{ ...ROW }] } });
    render(<Automations />);
    fireEvent.click(await screen.findByTestId("toggle-a1"));
    await waitFor(() => expect(screen.getByTestId("toggle-a1").textContent).toMatch(/Disabled/));
    get.mockResolvedValue({ data: { automations: [{ ...ROW, enabled: false }] } });
    release({ data: {} });
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("toggle-a1").textContent).toMatch(/Disabled/);
    expect(screen.queryByTestId("auto-err")).toBeNull();
  });

  it("double click sends one request while one is in flight", async () => {
    post.mockImplementation(() => new Promise(() => {}));
    render(<Automations />);
    const btn = await screen.findByTestId("toggle-a1");
    fireEvent.click(btn); fireEvent.click(screen.getByTestId("toggle-a1"));
    expect(post).toHaveBeenCalledTimes(1);
  });
});
