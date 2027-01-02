/** Platform test 2027-01-01 · bug 6 — beginner words, and three plain modes. */
import React from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(() => Promise.resolve({ data: {} })) } }));
vi.mock("../../utils/chatTextUtils", () => ({
  isLoopUnlockedSync: () => true, getUnlockedModesSync: () => ["swift", "pro", "maxx"],
}));

import SimpleModePicker, {
  SIMPLE_MODES, loadSimpleMode, saveSimpleMode,
} from "../SimpleModePicker.jsx";
import ModeLoopPill from "../ModeLoopPill.jsx";
import { shipStatusLabel, SHIP_STATUS } from "../../lib/shipStatus";

afterEach(() => { cleanup(); localStorage.clear(); });

describe("test_regression_iter2027_01a simple words", () => {
  it("offers exactly the three plain choices", () => {
    render(<SimpleModePicker value="change" onChange={() => {}} />);
    const options = screen.getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual(["Answer only", "Check my project", "Make a change, ask first"]);
    expect(SIMPLE_MODES.map((m) => m.id)).toEqual(["answer", "check", "change"]);
  });

  it("reports the picked choice", () => {
    const onChange = vi.fn();
    render(<SimpleModePicker value="change" onChange={onChange} />);
    fireEvent.change(screen.getByTestId("simple-mode-picker"), { target: { value: "answer" } });
    expect(onChange).toHaveBeenCalledWith("answer");
  });

  it("remembers the choice and ignores junk in storage", () => {
    expect(loadSimpleMode()).toBe("change");
    saveSimpleMode("check");
    expect(loadSimpleMode()).toBe("check");
    localStorage.setItem("ora_simple_mode", "<script>");
    expect(loadSimpleMode()).toBe("change");
  });

  it("the Pro sub-choice says Quick and Step by step, not Prompt and Loop", () => {
    render(<ModeLoopPill mode="pro" execMode="prompt" onModeChange={() => {}} onExecModeChange={() => {}} />);
    fireEvent.click(screen.getByTestId("ds2-mode-collapsed"));
    expect(screen.getByTestId("ds2-exec-prompt")).toHaveTextContent("Quick");
    expect(screen.getByTestId("ds2-exec-loop")).toHaveTextContent("Step by step");
  });

  it("save states are said as save, not ship", () => {
    expect(shipStatusLabel(SHIP_STATUS.SHIPPING)).toBe("Saving…");
    expect(shipStatusLabel(SHIP_STATUS.LIVE)).toBe("Saved");
  });
});
