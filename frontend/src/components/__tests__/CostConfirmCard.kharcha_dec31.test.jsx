/**
 * Kharcha screen (2026-12-31): the customer sees the estimate, the cap and
 * the wallet cost BEFORE any work starts, and nothing is submitted until
 * they say yes. Backend half already exists: POST /cto/tasks/submit answers
 * 409 {error:"cost_cap_confirm_needed", estimate, screen, limit_usd} and
 * only queues work when the same call is repeated with cost_ack:true.
 */
import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), post: vi.fn() } }));
import { api } from "../../lib/api";
import CostConfirmCard from "../CostConfirmCard";
import SaveToGitHubModal from "../SaveToGitHubModal";

const EST = {
  tokens: 12345, usd: 0.7312, cap_tokens: 24690, cap_usd: 1.4624,
  source: "heuristic_not_measured", model: "z-ai/glm-5.2", wallet_tokens: 3,
};
const GATE = {
  error: "cost_cap_confirm_needed",
  message: "Estimate aapki hadd se upar hai. Haan bolne par hi kaam shuru hoga.",
  screen: "Kaam: fix login | Nahi karunga: x", estimate: EST, limit_usd: 0.5,
};

describe("CostConfirmCard", () => {
  it("shows tokens, dollars, cap, wallet and 'andaz' label", () => {
    render(<CostConfirmCard gate={GATE} onConfirm={vi.fn()} onCancel={vi.fn()} />);
    const t = screen.getByTestId("cost-confirm-card").textContent;
    expect(t).toContain("12,345");
    expect(t).toContain("$0.7312");
    expect(t).toContain("24,690");
    expect(t).toContain("$1.4624");
    expect(t).toContain("3");
    expect(t.toLowerCase()).toContain("andaz");
    expect(t).toContain("$0.50");
  });

  it("measured estimates are not labelled andaz", () => {
    const g = { ...GATE, estimate: { ...EST, source: "measured_median_of_9" } };
    render(<CostConfirmCard gate={g} onConfirm={vi.fn()} onCancel={vi.fn()} />);
    const t = screen.getByTestId("cost-confirm-card").textContent.toLowerCase();
    expect(t).not.toContain("andaz");
    expect(t).toContain("9");
  });

  it("yes / no call the right handlers, and busy disables both", () => {
    const yes = vi.fn(); const no = vi.fn();
    const { rerender } = render(<CostConfirmCard gate={GATE} onConfirm={yes} onCancel={no} />);
    fireEvent.click(screen.getByTestId("cost-confirm-yes"));
    fireEvent.click(screen.getByTestId("cost-confirm-no"));
    expect(yes).toHaveBeenCalledTimes(1);
    expect(no).toHaveBeenCalledTimes(1);
    rerender(<CostConfirmCard gate={GATE} busy onConfirm={yes} onCancel={no} />);
    expect(screen.getByTestId("cost-confirm-yes").disabled).toBe(true);
    expect(screen.getByTestId("cost-confirm-no").disabled).toBe(true);
  });

  it.each([null, undefined, {}, { estimate: null }, { estimate: { tokens: "x", usd: NaN } }])(
    "bad gate %j never crashes and never shows NaN/undefined", (bad) => {
      render(<CostConfirmCard gate={bad} onConfirm={vi.fn()} onCancel={vi.fn()} />);
      const t = screen.getByTestId("cost-confirm-card").textContent;
      expect(t).not.toMatch(/NaN|undefined|null|\[object/);
    });

  it("renders untrusted screen text as text, never as HTML", () => {
    const g = { ...GATE, screen: "<img src=x onerror=alert(1)>Kaam" };
    const { container } = render(<CostConfirmCard gate={g} onConfirm={vi.fn()} onCancel={vi.fn()} />);
    expect(container.querySelector("img")).toBeNull();
  });
});

const PROJECT = { project_id: "p1", github_owner: "acme", github_repo: "widgets", branch: "main" };
beforeEach(() => {
  vi.clearAllMocks();
  api.get.mockImplementation((url) => {
    if (url.includes("/github/branches")) return Promise.resolve({ data: { ok: true, owner: "acme", repo: "widgets",
      branches: [{ name: "main", protected: true }], truncated: false } });
    if (url.includes("/github/repos")) return Promise.resolve({ data: { ok: true, repos: [
      { owner: "acme", repo: "widgets", full_name: "acme/widgets", private: false, default_branch: "main" }],
      default_owner: "acme", default_repo: "widgets" } });
    return Promise.resolve({ data: {} });
  });
});

const gate409 = () => ({ response: { status: 409, data: { detail: GATE } } });

describe("SaveToGitHubModal x cost gate", () => {
  it("409 cost gate shows the card instead of an error, and submits nothing extra", async () => {
    const onConfirm = vi.fn().mockRejectedValue(gate409());
    render(<SaveToGitHubModal open activeProject={PROJECT} onCancel={vi.fn()} onConfirm={onConfirm} />);
    await screen.findByTestId("save-to-github-modal");
    fireEvent.click(screen.getByTestId("save-to-github-save"));
    await screen.findByTestId("cost-confirm-card");
    expect(screen.queryByTestId("save-to-github-error")).toBeNull();
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onConfirm.mock.calls[0][0].cost_ack).toBeUndefined();
  });

  it("yes repeats the same target with cost_ack:true and ends queued", async () => {
    const onConfirm = vi.fn()
      .mockRejectedValueOnce(gate409())
      .mockResolvedValueOnce({ task_id: "t1" });
    render(<SaveToGitHubModal open activeProject={PROJECT} onCancel={vi.fn()} onConfirm={onConfirm} />);
    await screen.findByTestId("save-to-github-modal");
    fireEvent.click(screen.getByTestId("save-to-github-save"));
    fireEvent.click(await screen.findByTestId("cost-confirm-yes"));
    await waitFor(() => expect(onConfirm).toHaveBeenCalledTimes(2));
    expect(onConfirm.mock.calls[1][0].cost_ack).toBe(true);
    expect(onConfirm.mock.calls[1][0].repo).toBe(onConfirm.mock.calls[0][0].repo);
    expect(onConfirm.mock.calls[1][0].branch).toBe(onConfirm.mock.calls[0][0].branch);
    await waitFor(() => expect(screen.queryByTestId("cost-confirm-card")).toBeNull());
  });

  it("no never sends cost_ack and closes the card", async () => {
    const onConfirm = vi.fn().mockRejectedValue(gate409());
    render(<SaveToGitHubModal open activeProject={PROJECT} onCancel={vi.fn()} onConfirm={onConfirm} />);
    await screen.findByTestId("save-to-github-modal");
    fireEvent.click(screen.getByTestId("save-to-github-save"));
    fireEvent.click(await screen.findByTestId("cost-confirm-no"));
    await waitFor(() => expect(screen.queryByTestId("cost-confirm-card")).toBeNull());
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onConfirm.mock.calls.some((c) => c[0].cost_ack === true)).toBe(false);
  });

  it("a second 409 after yes shows the card again, not a loop", async () => {
    const onConfirm = vi.fn().mockRejectedValue(gate409());
    render(<SaveToGitHubModal open activeProject={PROJECT} onCancel={vi.fn()} onConfirm={onConfirm} />);
    await screen.findByTestId("save-to-github-modal");
    fireEvent.click(screen.getByTestId("save-to-github-save"));
    fireEvent.click(await screen.findByTestId("cost-confirm-yes"));
    await waitFor(() => expect(onConfirm).toHaveBeenCalledTimes(2));
    await screen.findByTestId("cost-confirm-card");
    expect(onConfirm).toHaveBeenCalledTimes(2);
  });

  it("other 409s (not the cost gate) still show the normal error", async () => {
    const onConfirm = vi.fn().mockRejectedValue({
      response: { status: 409, data: { detail: "Branch already exists." } } });
    render(<SaveToGitHubModal open activeProject={PROJECT} onCancel={vi.fn()} onConfirm={onConfirm} />);
    await screen.findByTestId("save-to-github-modal");
    fireEvent.click(screen.getByTestId("save-to-github-save"));
    const err = await screen.findByTestId("save-to-github-error");
    expect(err.textContent).toContain("Branch already exists.");
    expect(screen.queryByTestId("cost-confirm-card")).toBeNull();
  });
});

import { buildShipSubmitPayload } from "../MessageBubble";

describe("buildShipSubmitPayload (real submit body)", () => {
  const base = { projectId: "p1", task: "fix", context: "c", maxx: false,
    shipTarget: { repo: "a/b", branch: "x", create_branch: true, base_branch: "main" } };

  it("has no cost_ack key on a normal first submit", () => {
    expect("cost_ack" in buildShipSubmitPayload(base)).toBe(false);
  });
  it("sends cost_ack:true only for the explicit boolean yes", () => {
    const p = buildShipSubmitPayload({ ...base, shipTarget: { ...base.shipTarget, cost_ack: true } });
    expect(p.cost_ack).toBe(true);
    expect(p.repo).toBe("a/b");
    expect(p.files).toEqual([]);
  });
  it.each(["true", 1, "yes", {}, [], null, undefined, false])(
    "never sends cost_ack for %j", (v) => {
      const p = buildShipSubmitPayload({ ...base, shipTarget: { ...base.shipTarget, cost_ack: v } });
      expect("cost_ack" in p).toBe(false);
    });
  it("maxx flag is boolean", () => {
    expect(buildShipSubmitPayload({ ...base, maxx: 1 }).maxx_mode).toBe(true);
  });
});
