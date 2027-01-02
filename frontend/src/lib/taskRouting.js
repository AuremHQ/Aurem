// Small tasks go to fast prompt mode; big/risky tasks stay in loop mode.
const BIG = /\b(all projects|everywhere|migration|migrate|security audit|deploy|refactor|rewrite|database schema|auth|payment|billing)\b/i;
const SMALL = /\b(rename|typo|text|label|colour|color|style|css|spacing|padding|margin|button|heading|title|one file|single file|small|quick|read.only|explain|what is|how does)\b/i;
export function routeTask(text) {
  const t = (text || "").trim();
  if (/\b(run|use|start).{0,12}\bloop\b/i.test(t)) return { mode: "loop", reason: "explicit loop" };
  if (/\b(prompt mode|just answer|read.only|do not change|don't change)\b/i.test(t)) return { mode: "prompt", reason: "explicit prompt" };
  if (BIG.test(t) || t.length > 600) return { mode: "loop", reason: "large or risky task" };
  if (SMALL.test(t) || t.length <= 220) return { mode: "prompt", reason: "small task, prompt is faster" };
  return { mode: "loop", reason: "default loop" };
}
