/**
 * Audit 2026-12-14 (images): content images (screenshots, chat markdown
 * images, before/after receipts, avatars) must not block first paint and
 * must not shift the layout when they arrive. Rendered through the real
 * components, not a source grep.
 *   - every content <img> has loading="lazy" + decoding="async"
 *   - images with a known shape reserve their space (aspect-ratio, or
 *     width/height attributes) so the page does not jump on load
 * Logos / QR codes in the first viewport are intentionally NOT lazy.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn(), defaults: { baseURL: "/api" } } }));

import RenderedMessage from "../RenderedMessage";
import { BeforeAfterViewer } from "../BeforeAfterViewer";
import { VisualBugAnalysisCard } from "../VisualBugAnalysisCard";
import { FixProofPanel } from "../FixProofPanel";
import { ReceiptCard } from "../DeployPanel.jsx";
import { api } from "../../lib/api";

const expectLazy = (img) => {
  expect(img).toHaveAttribute("loading", "lazy");
  expect(img).toHaveAttribute("decoding", "async");
};

beforeEach(() => {
  vi.clearAllMocks();
  global.URL.createObjectURL = vi.fn(() => "blob:mock-url");
  global.URL.revokeObjectURL = vi.fn();
});

describe("Images are lazy-loaded (audit 2026-12-14)", () => {
  it("chat markdown: bare image is lazy", () => {
    render(<RenderedMessage text="![a diagram](https://example.com/diagram.png)" />);
    expectLazy(screen.getByRole("img"));
  });

  it("chat markdown: badge image inside a link is lazy", () => {
    render(<RenderedMessage text="[![Build](https://img.shields.io/b.svg)](https://github.com/o/r)" />);
    expectLazy(screen.getByRole("img"));
  });

  it("before/after viewer: side-by-side frames are lazy and reserve a 16/10 box", () => {
    render(<BeforeAfterViewer beforeUrl="/b.png" afterUrl="/a.png" />);
    for (const label of ["Before", "After"]) {
      const img = screen.getByAltText(label);
      expectLazy(img);
      expect(img.style.aspectRatio).toMatch(/16\s*\/\s*10/);
    }
  });

  it("before/after viewer: slider mode images are lazy", () => {
    render(<BeforeAfterViewer beforeUrl="/b.png" afterUrl="/a.png" />);
    fireEvent.click(screen.getByTestId("before-after-mode-slider"));
    expectLazy(screen.getByAltText("Before"));
    expectLazy(screen.getByAltText("After"));
  });

  it("visual bug card: uploaded screenshot thumbnail is lazy", () => {
    render(<VisualBugAnalysisCard result={{ status: "done", name: "x.png", imageUrl: "blob:t", visual_defects: [] }} onDismiss={() => {}} />);
    expectLazy(screen.getByTestId("visual-bug-card-thumbnail"));
  });

  it("fix proof panel: before/after screenshots are lazy", async () => {
    api.get.mockImplementation((url) => (url.includes("/meta")
      ? Promise.resolve({ data: { ok: true, attempted: true, devices: {
          desktop: { before_ok: true, after_ok: true, has_images: true, changed: true, diff_percent: 3 },
          mobile: { before_ok: true, after_ok: true, has_images: true, changed: false, diff_percent: 0 } } } })
      : Promise.resolve({ data: new Blob(["x"]) })));
    render(<FixProofPanel jobId="job_l" />);
    await waitFor(() => expect(screen.getByTestId("fix-proof-img-before-desktop")).toBeInTheDocument());
    expectLazy(screen.getByTestId("fix-proof-img-before-desktop"));
    expectLazy(screen.getByTestId("fix-proof-img-after-desktop"));
  });

  it("deploy receipt: viewport + full page shots are lazy, viewport reserves 16/10", async () => {
    api.get.mockResolvedValue({ data: new Blob(["x"]) });
    render(<ReceiptCard verified verifyNote={null} verifyUrl="https://example.com"
      receiptKey="k1" fullpageReceiptKey="k2" runId="run1" />);
    await waitFor(() => expect(screen.getByTestId("deploy-receipt-screenshot")).toBeInTheDocument());
    const vp = screen.getByTestId("deploy-receipt-screenshot");
    expectLazy(vp);
    expect(vp.style.aspectRatio).toMatch(/16\s*\/\s*10/);
    expectLazy(screen.getByTestId("deploy-receipt-screenshot-fullpage"));
  });
});
