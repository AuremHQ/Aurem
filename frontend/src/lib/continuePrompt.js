// Extra context appended to the Continue prompt. For a reply cut off at the
// output cap the server only keeps a clipped copy of earlier turns, so hand
// the model the tail of what it already wrote and tell it to resume there.
// Returns "" for every other kind of partial turn (prompt unchanged).
const TAIL_CHARS = 1500;

export function buildContinueSuffix(lastAssistant) {
  if (!lastAssistant || lastAssistant.failureMode !== "output_truncated") return "";
  const text = typeof lastAssistant.content === "string" ? lastAssistant.content : "";
  if (!text.trim()) return "";
  const tail = text.slice(-TAIL_CHARS);
  return (
    "\n\nYour previous reply was cut off at the length limit. It ended with:\n\n" +
    "<<<\n" + tail + "\n>>>\n\n" +
    "Continue exactly from the end of that text. Do not repeat anything already written. " +
    "Keep the rest shorter so it finishes."
  );
}
