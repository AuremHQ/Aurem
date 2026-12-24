import { describe, it, expect } from "vitest";
import { loopProgressPct } from "../loopProgress.js";

// Regression 2026-12-24: /dashboard crashed to the route error boundary
// ("Something went wrong loading this page") with
// `ReferenceError: progressPct is not defined` whenever LOOP mode was on
// and a loop phase was active — ChatPanel rendered a bare, never-declared
// `progressPct`. The percent must be derived from loopPhase instead.
describe("loopProgressPct", () => {
  it("returns 0 for idle/terminal/unknown phases (bar hidden)", () => {
    for (const p of ["idle", "cancelled", "failed", "error", "", null, undefined]) {
      expect(loopProgressPct(p)).toBe(0);
    }
  });
  it("returns a positive percent for every active loop phase", () => {
    for (const p of ["planning", "plan_pending", "awaiting_confirmation",
      "paused_for_user", "executing", "self_healing", "verifying",
      "scanning", "security", "shipping", "ship"]) {
      const pct = loopProgressPct(p);
      expect(pct).toBeGreaterThan(0);
      expect(pct).toBeLessThanOrEqual(100);
    }
  });
  it("is monotonic across the pipeline", () => {
    expect(loopProgressPct("planning")).toBeLessThan(loopProgressPct("executing"));
    expect(loopProgressPct("executing")).toBeLessThan(loopProgressPct("verifying"));
    expect(loopProgressPct("verifying")).toBeLessThan(loopProgressPct("shipping"));
    expect(loopProgressPct("done")).toBe(100);
  });
});
