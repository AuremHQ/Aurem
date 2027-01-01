/**
 * CharCounter.jsx — Live character counter for chat composers.
 *
 * Shows `N / MAX` on the right edge of the composer. Turns amber at
 * 80% of the cap and red at 100%. When over cap, exposes the same
 * "message too long — shorten or split" copy the backend 422 handler
 * uses so the two error paths feel consistent.
 *
 * Also exports `formatTooLongError(err, max)` — a helper that turns
 * FastAPI's raw Pydantic 422 into a plain-English message.
 */
import React from "react";

export function CharCounter({ value = "", max, style = {} }) {
  const n = (value || "").length;
  const pct = max > 0 ? n / max : 0;
  const color = pct >= 1 ? "#ef4444"       // red — over limit
              : pct >= 0.8 ? "#eab308"     // amber — warning
              : "#8b8b8b";                  // muted default
  return (
    <span
      data-testid="chat-char-counter"
      title={pct >= 1 ? "Too long — shorten or split into multiple messages"
                       : `${n} / ${max} characters`}
      style={{
        fontSize: "var(--chip-font-md)",
        fontFamily: "'JetBrains Mono', monospace",
        color,
        fontWeight: pct >= 0.8 ? 600 : 400,
        whiteSpace: "nowrap",
        ...style,
      }}>
      {n.toLocaleString()} / {max.toLocaleString()}
    </span>
  );
}

export default CharCounter;
