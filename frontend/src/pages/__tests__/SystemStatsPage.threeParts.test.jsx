/**
 * Gap 4 — the quality block shows Reliability, Adoption and Trust as three
 * separate numbers on one screen; the blended "Quality avg" KPI is gone.
 * A part with no turns renders "—" (not measured), never a perfect 100%.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const get = vi.fn();
vi.mock("../../lib/api", () => ({ api: { get: (...a) => get(...a) } }));

import SystemStatsPage from "../SystemStatsPage";

const STATS = {
  ok: true,
  parliament: {}, intent_gateway: {}, tool_router: {}, syntax_gate: {},
  quality: {
    parts: {
      reliability: { turns: 4, failed: 1, ok_pct: 75.0 },
      adoption: { turns: 4, sessions: 3, tenants: 2 },
      trust: { turns: 4, flagged: 1, clean_pct: 75.0, by_flag: {} },
    },
    low_score_count: 0, drift_alerts_unacked: 0, top_flags: [],
  },
};

function mount() {
  return render(<MemoryRouter><SystemStatsPage /></MemoryRouter>);
}

beforeEach(() => { get.mockReset(); });

describe("SystemStatsPage quality parts", () => {
  it("shows three separate part KPIs and no blended average", async () => {
    get.mockResolvedValue({ data: STATS });
    mount();
    const rel = await screen.findByTestId("kpi-reliability");
    expect(rel.textContent).toContain("75.0%");
    expect(screen.getByTestId("kpi-adoption").textContent).toContain("3");
    expect(screen.getByTestId("kpi-trust").textContent).toContain("75.0%");
    expect(screen.queryByTestId("kpi-quality-score")).toBeNull();
    expect(document.body.textContent).not.toMatch(/Quality avg/i);
  });

  it("shows a dash, not 100%, when a part has no turns", async () => {
    get.mockResolvedValue({ data: { ...STATS, quality: {
      parts: {
        reliability: { turns: 0, failed: 0, ok_pct: null },
        adoption: { turns: 0, sessions: 0, tenants: 0 },
        trust: { turns: 0, flagged: 0, clean_pct: null, by_flag: {} },
      },
      low_score_count: 0, drift_alerts_unacked: 0, top_flags: [],
    } } });
    mount();
    const rel = await screen.findByTestId("kpi-reliability");
    expect(rel.textContent).toContain("—");
    expect(rel.textContent).not.toContain("100");
    expect(screen.getByTestId("kpi-trust").textContent).toContain("—");
  });

  it("does not crash on an old payload without parts", async () => {
    get.mockResolvedValue({ data: { ok: true, quality: { avg_score_24h: 0.9 } } });
    mount();
    const rel = await screen.findByTestId("kpi-reliability");
    expect(rel.textContent).toContain("—");
  });
});
