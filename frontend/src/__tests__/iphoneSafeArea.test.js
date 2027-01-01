/**
 * iPhone: the page asked to draw behind the camera and home bar, and most
 * headers, drawers and sheets left no room there. These pin the document-level
 * settings that keep every screen inside the visible area. Real devices are
 * the proof; this only stops the settings drifting back.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, it, expect } from "vitest";

const root = resolve(__dirname, "../..");
const doc = new DOMParser().parseFromString(readFileSync(resolve(root, "index.html"), "utf8"), "text/html");
const meta = (name) => doc.querySelector(`meta[name="${name}"]`)?.getAttribute("content") || "";

function dashboardRootRules() {
  const style = document.createElement("style");
  const css = readFileSync(resolve(root, "src/index.css"), "utf8");
  const start = css.indexOf(".ds2-root.aurem-dashboard-root");
  style.textContent = start < 0 ? "" : css.slice(start, css.indexOf("}", start) + 1);
  return style.textContent;
}

describe("iPhone safe area", () => {
  it("does not draw under the camera or home bar", () => {
    expect(meta("viewport")).toContain("width=device-width");
    expect(meta("viewport")).not.toContain("viewport-fit=cover");
  });

  it("keeps the installed app's status bar above the page, not over it", () => {
    expect(meta("apple-mobile-web-app-status-bar-style")).toBe("black");
  });

  it("sizes the dashboard to the visible screen so Safari's toolbar hides nothing", () => {
    const rules = dashboardRootRules();
    expect(rules).toMatch(/height:\s*100vh;[\s\S]*height:\s*100dvh;/);
  });
});
