/**
 * iter444 follow-up — CodeQL flagged markdown image src as a client-side
 * XSS/redirect sink. Only http(s) and site-relative image sources may
 * reach <img src>; anything else (javascript:, data:, vbscript:) is
 * dropped and the alt text is shown instead.
 */
import { describe, it, expect } from "vitest";
import React from "react";
import { render } from "@testing-library/react";
import RenderedMessage from "../RenderedMessage.jsx";

describe("RenderedMessage image src safety", () => {
  it("keeps https and site-relative images", () => {
    const { container } = render(<RenderedMessage text={"![ok](https://x.io/a.png) ![rel](/img/b.png)"} />);
    const srcs = [...container.querySelectorAll("img")].map((i) => i.getAttribute("src"));
    expect(srcs).toEqual(["https://x.io/a.png", "/img/b.png"]);
  });

  it.each(["javascript:alert(1)", "data:text/html;base64,AAAA", "vbscript:x", "JaVaScRiPt:alert(1)"])(
    "drops unsafe bare image src %s",
    (src) => {
      const { container } = render(<RenderedMessage text={`![evil](${src})`} />);
      expect(container.querySelector("img")).toBeNull();
      expect(container.textContent).toContain("evil");
    },
  );

  it("drops unsafe src inside a badge link too", () => {
    const { container } = render(<RenderedMessage text={"[![bad](javascript:alert(1))](https://x.io)"} />);
    expect(container.querySelector("img")).toBeNull();
  });
});
