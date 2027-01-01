import React, { useEffect, useState } from "react";
import { Send } from "lucide-react";

const VISIBLE = 2;

/** Follow-up suggestions on one line; the rest sit behind "+N more". */
export default function SuggestionChips({ phrases, onPick, disabled = false }) {
  const [expanded, setExpanded] = useState(false);
  const key = phrases.join("\n");
  useEffect(() => { setExpanded(false); }, [key]);

  if (!phrases.length) return null;
  const shown = expanded ? phrases : phrases.slice(0, VISIBLE);
  const hidden = phrases.length - shown.length;
  const chip = {
    display: "inline-flex", alignItems: "center", gap: 6, minWidth: 0,
    padding: "4px 10px", borderRadius: 999, fontSize: 11, fontWeight: 500,
    border: "1px solid var(--accent, #f59e0b)",
    background: "var(--accent-soft, rgba(245,158,11,0.08))",
    color: "var(--accent, #f59e0b)",
    cursor: disabled ? "not-allowed" : "pointer",
    opacity: disabled ? 0.5 : 1,
  };

  return (
    <div
      data-testid="chat-suggestion-chips"
      style={{
        display: "flex", flexWrap: expanded ? "wrap" : "nowrap", gap: 8,
        marginTop: -8, marginLeft: 4, maxWidth: "100%",
      }}
    >
      {shown.map((phrase) => (
        <button
          key={phrase}
          type="button"
          data-testid={`chat-suggestion-chip-${phrase.slice(0, 24).replace(/\s+/g, "-").toLowerCase()}`}
          onClick={() => onPick(phrase)}
          disabled={disabled}
          title={`Send: ${phrase}`}
          style={chip}
        >
          <Send size={10} style={{ flexShrink: 0 }} />
          <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", maxWidth: 220 }}>
            {phrase}
          </span>
        </button>
      ))}
      {hidden > 0 && (
        <button
          type="button"
          data-testid="chat-suggestions-more"
          onClick={() => setExpanded(true)}
          style={{ ...chip, flexShrink: 0, cursor: "pointer", opacity: 1 }}
        >
          +{hidden} more
        </button>
      )}
    </div>
  );
}
