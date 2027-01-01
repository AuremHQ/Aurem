// @vitest-environment node
// Iter 446 — Admin.jsx and its tab pages imported each other (6 cycles).
import fs from "node:fs";
import path from "node:path";
import { describe, it, expect } from "vitest";

const SRC = path.resolve(__dirname, "..");
const EXT = ["", ".js", ".jsx", "/index.js", "/index.jsx"];

const files = fs.readdirSync(SRC, { recursive: true })
  .map(String)
  .filter((f) => /\.(js|jsx)$/.test(f))
  .map((f) => path.join(SRC, f));

function resolve(from, spec) {
  const base = path.resolve(path.dirname(from), spec.split("?")[0]);
  return EXT.map((e) => base + e).find((p) => fs.existsSync(p) && fs.statSync(p).isFile());
}

// Static imports and re-exports only: a dynamic import() cannot form a load-time cycle.
const STATIC = /^\s*(?:import|export)\s+(?:[^'"();]*?\sfrom\s+)?["'](\.[^"']+)["']/gm;

const graph = new Map(files.map((f) => [
  f,
  [...fs.readFileSync(f, "utf8").matchAll(STATIC)].map((m) => resolve(f, m[1])).filter(Boolean),
]));

function cycles() {
  const found = [];
  const done = new Set();
  const stack = [];
  const visit = (node) => {
    const at = stack.indexOf(node);
    if (at !== -1) {
      found.push([...stack.slice(at), node].map((p) => path.relative(SRC, p)).join(" > "));
      return;
    }
    if (done.has(node)) return;
    stack.push(node);
    for (const next of graph.get(node) || []) visit(next);
    stack.pop();
    done.add(node);
  };
  files.forEach(visit);
  return found;
}

describe("regression_iter446 import cycles", () => {
  it("test_regression_iter446_src_has_no_circular_imports", () => {
    expect(files.length).toBeGreaterThan(400);
    expect(cycles()).toEqual([]);
  });
});
