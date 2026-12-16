/**
 * images.lazy.test.jsx — audit fix #1 (2026-12-14): below-fold and
 * chat images load lazily with async decoding so they do not block
 * first paint or jump the layout when they arrive. Screenshot
 * frames reserve a 16/10 box (the ratio their placeholders use).
 */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";

vi.mock("../CodeBlock", () => ({ default: () => <div /> }));

import RenderedMessage from "../RenderedMessage";
import { BeforeAfterViewer } from "../BeforeAfterViewer";

describe("images — lazy load + reserved space", () => {
  it("chat markdown image is lazy with async decoding", () => {
    const { container } = render(
      <RenderedMessage text={"![shot](https://example.com/a.png)"} />
    );
    const img = container.querySelector("img");
    expect(img).toBeTruthy();
    expect(img.getAttribute("loading")).toBe("lazy");
    expect(img.getAttribute("decoding")).toBe("async");
    expect(img.style.height).toBe("auto");
  });

  it("badge image in a link is lazy with async decoding", () => {
    const { container } = render(
      <RenderedMessage
        text={"[![ci](https://example.com/b.svg)](https://example.com)"}
      />
    );
    const img = container.querySelector("img");
    expect(img).toBeTruthy();
    expect(img.getAttribute("loading")).toBe("lazy");
    expect(img.getAttribute("decoding")).toBe("async");
  });

  it("before/after screenshots are lazy and reserve 16/10", () => {
    const { container } = render(
      <BeforeAfterViewer
        beforeUrl="https://example.com/before.png"
        afterUrl="https://example.com/after.png"
      />
    );
    const imgs = container.querySelectorAll("img");
    expect(imgs.length).toBe(2);
    imgs.forEach((img) => {
      expect(img.getAttribute("loading")).toBe("lazy");
      expect(img.getAttribute("decoding")).toBe("async");
      expect(img.style.aspectRatio).toBe("16 / 10");
    });
  });
});
