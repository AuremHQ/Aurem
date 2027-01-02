/**
 * SimpleModePicker.jsx — what may ORA do with this message, in plain words.
 * The server enforces the choice (`simple_mode`); this only picks it.
 */
import React from "react";

export const SIMPLE_MODES = [
  { id: "answer", label: "Answer only" },
  { id: "check",  label: "Check my project" },
  { id: "change", label: "Make a change, ask first" },
];
const KEY = "ora_simple_mode";

export function loadSimpleMode() {
  try {
    const v = localStorage.getItem(KEY);
    return SIMPLE_MODES.some((m) => m.id === v) ? v : "change";
  } catch {
    return "change";
  }
}

export function saveSimpleMode(v) {
  try { localStorage.setItem(KEY, v); } catch { /* ignore */ }
}

export default function SimpleModePicker({ value, onChange }) {
  return (
    <select
      data-testid="simple-mode-picker"
      aria-label="What should ORA do?"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className="chip chip-md"
      style={{ maxWidth: 190, flexShrink: 1, background: "#111111", cursor: "pointer",
               color: "inherit", marginRight: 6 }}
    >
      {SIMPLE_MODES.map((m) => <option key={m.id} value={m.id}>{m.label}</option>)}
    </select>
  );
}
