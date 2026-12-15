/**
 * iter444 — non-critical images load lazily and decode off the main
 * thread. (The split frame's aspect-ratio box is CSS jsdom cannot read, so
 * it is checked by screenshot, not here.)
 */
import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import RenderedMessage from "../RenderedMessage";
import BeforeAfterViewer from "../BeforeAfterViewer";

describe("iter444 image loading", () => {
  it("markdown images in chat are lazy + async", () => {
    const { container } = render(<RenderedMessage text={"look ![shot](https://x.test/a.png) done"} />);
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("loading")).toBe("lazy");
    expect(img.getAttribute("decoding")).toBe("async");
  });

  it("badge images inside links are lazy too", () => {
    const { container } = render(
      <RenderedMessage text={"[![b](https://x.test/b.svg)](https://x.test/)"} />,
    );
    const img = container.querySelector("img");
    expect(img.getAttribute("loading")).toBe("lazy");
  });

  it("before/after split frames are lazy", () => {
    render(<BeforeAfterViewer beforeUrl="https://x.test/1.png" afterUrl="https://x.test/2.png" />);
    for (const id of ["before-after-before-frame", "before-after-after-frame"]) {
      const el = screen.getByTestId(id);
      expect(el.tagName).toBe("IMG");
      expect(el.getAttribute("loading")).toBe("lazy");
    }
  });

  it("missing url keeps the reserved placeholder, not an img", () => {
    render(<BeforeAfterViewer beforeUrl="" afterUrl="" />);
    expect(screen.getByTestId("before-after-before-frame").tagName).toBe("DIV");
  });
});
