import { describe, it, expect } from "vitest";
import { buildContinuePrompt } from "../continuePrompt.js";

const BASE = "Please continue from where you left off.";

describe("buildContinuePrompt", () => {
  it("plain partial turn keeps the old prompt", () => {
    expect(buildContinuePrompt({ failureMode: null, content: "abc" })).toBe(BASE);
  });

  it("no message keeps the old prompt", () => {
    expect(buildContinuePrompt(undefined)).toBe(BASE);
  });

  it("truncated reply carries the tail, not the whole text", () => {
    const text = "HEAD" + "x".repeat(5000) + "TAIL_END";
    const p = buildContinuePrompt({ failureMode: "output_truncated", content: text });
    expect(p).toContain("TAIL_END");
    expect(p).not.toContain("HEAD");
    expect(p.length).toBeLessThan(2000);
    expect(p).toMatch(/Do not repeat/);
  });

  it("empty or non-string content falls back safely", () => {
    expect(buildContinuePrompt({ failureMode: "output_truncated", content: "  " })).toBe(BASE);
    expect(buildContinuePrompt({ failureMode: "output_truncated", content: { a: 1 } })).toBe(BASE);
  });
});
