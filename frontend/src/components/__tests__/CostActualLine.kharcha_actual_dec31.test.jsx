/**
 * Kharcha, after the work: "actual vs estimate" line. Numbers come from the
 * backend's task.brief_actual (services/task_brief.actual_vs_estimate);
 * nothing is computed here except display formatting. Unknown stays
 * "NOT MEASURED" and is never shown as 0.
 */
import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), post: vi.fn() } }));
import CostActualLine from "../CostActualLine";
import TaskProgressCard from "../TaskProgressCard";

const ACT = { estimate_tokens: 10000, actual_tokens: 12500, diff_pct: 25.0, actual_usd: 0.0123, within_cap: true };
const text = () => screen.getByTestId("cost-actual-line").textContent;

describe("CostActualLine", () => {
  it("shows estimate, actual, difference and dollars", () => {
    render(<CostActualLine task={{ brief_actual: ACT }} />);
    const t = text();
    expect(t).toContain("10,000");
    expect(t).toContain("12,500");
    expect(t).toContain("+25.0%");
    expect(t).toContain("$0.0123");
    expect(t).toContain("hadd ke andar");
  });

  it("negative difference has a minus and no plus", () => {
    render(<CostActualLine task={{ brief_actual: { ...ACT, actual_tokens: 8000, diff_pct: -20.0 } }} />);
    expect(text()).toContain("-20.0%");
    expect(text()).not.toContain("+-");
  });

  it("over the cap says so plainly", () => {
    render(<CostActualLine task={{ brief_actual: { ...ACT, actual_tokens: 90000, diff_pct: 800, within_cap: false } }} />);
    expect(text()).toContain("hadd se upar");
  });

  it("NOT MEASURED actual is shown as not measured, never as 0 or NaN", () => {
    const na = { estimate_tokens: 10000, actual_tokens: "NOT MEASURED", diff_pct: "NOT MEASURED",
      actual_usd: "NOT MEASURED", within_cap: "NOT MEASURED" };
    render(<CostActualLine task={{ brief_actual: na }} />);
    const t = text();
    expect(t).toContain("naapa nahi gaya");
    expect(t).toContain("10,000");
    expect(t).not.toMatch(/NaN|undefined|null|\$0\.0000| 0 tokens/);
  });

  it.each([undefined, null, {}, { brief_actual: null }, { brief_actual: "x" }, { brief_actual: [] }])(
    "no usable brief_actual (%j) renders nothing", (task) => {
      const { container } = render(<CostActualLine task={task} />);
      expect(container.querySelector('[data-testid="cost-actual-line"]')).toBeNull();
    });

  it.each([
    { estimate_tokens: "x", actual_tokens: NaN, diff_pct: Infinity, actual_usd: -1, within_cap: 1 },
    { estimate_tokens: null, actual_tokens: null, diff_pct: null, actual_usd: null, within_cap: null },
  ])("garbage numbers never show NaN/Infinity/undefined: %j", (bad) => {
    render(<CostActualLine task={{ brief_actual: bad }} />);
    expect(text()).not.toMatch(/NaN|Infinity|undefined|null|\[object/);
  });

  it("untrusted strings are text, never HTML", () => {
    const { container } = render(<CostActualLine task={{ brief_actual: {
      ...ACT, actual_tokens: "<img src=x onerror=alert(1)>" } }} />);
    expect(container.querySelector("img")).toBeNull();
  });
});

describe("TaskProgressCard shows the actual line (wired)", () => {
  const PROJECT = { project_id: "p1", github_owner: "a", github_repo: "b", branch: "main" };
  const done = { status: "done", commit_sha: "abc1234", brief_actual: ACT };

  it("a finished task with brief_actual shows it", () => {
    render(<TaskProgressCard taskId="t1" task={done} project={PROJECT} onRollback={vi.fn()} />);
    expect(screen.getByTestId("cost-actual-line")).toBeTruthy();
  });
  it("a finished task without it (flag was off) shows nothing extra", () => {
    render(<TaskProgressCard taskId="t2" task={{ status: "done", commit_sha: "abc1234" }} project={PROJECT} onRollback={vi.fn()} />);
    expect(screen.queryByTestId("cost-actual-line")).toBeNull();
  });
  it("a running task never shows a final cost line", () => {
    render(<TaskProgressCard taskId="t3" task={{ status: "running", brief_actual: ACT }} project={PROJECT} onRollback={vi.fn()} />);
    expect(screen.queryByTestId("cost-actual-line")).toBeNull();
  });
});
