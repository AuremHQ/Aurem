/**
 * The Deploy button in the preview header must START deployment for a
 * project on Aurem Deploy (any user/enterprise), not merely open a
 * panel that needs a second Deploy Now click. Success shows the one
 * finished message.
 */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

const mockGet = vi.fn();
const mockPost = vi.fn();
vi.mock("../../lib/api", () => ({
  api: { get: (...a) => mockGet(...a), post: (...a) => mockPost(...a), delete: vi.fn() },
  getToken: () => null,
}));

import PreviewPanel from "../PreviewPanel.jsx";

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  mockGet.mockImplementation((url) => {
    if (url.endsWith("/deploy-status")) {
      return Promise.resolve({ data: { ok: true, available: true, hosted: true, linked: true, live_url: null, reason: "available" } });
    }
    if (url.endsWith("/deploys")) return Promise.resolve({ data: { ok: true, deploys: [] } });
    if (url.includes("/deploy/dep_1")) {
      return Promise.resolve({ data: { ok: true, deploy_id: "dep_1", status: "live", steps: [], live_url: "https://shop.auremcto.com" } });
    }
    return Promise.resolve({ data: {} });
  });
  mockPost.mockImplementation((url) => {
    if (url === "/projects/p_one/deploy") {
      return Promise.resolve({ data: { ok: true, deploy_id: "dep_1", status: "queued", steps: [], live_url: null } });
    }
    return Promise.resolve({ data: {} });
  });
});

describe("PreviewPanel Deploy button", () => {
  it("one click starts deployment and shows the success message", async () => {
    render(
      <PreviewPanel
        blocks={[]}
        activeProject={{ project_id: "p_one", live_url: "https://shop.auremcto.com" }}
        onClose={() => {}}
      />,
    );
    fireEvent.click(screen.getByTestId("preview-deploy-toggle"));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith("/projects/p_one/deploy");
    });
    await waitFor(() => {
      expect(screen.getByTestId("aurem-deploy-result"))
        .toHaveTextContent("Deployment successfully finished.");
    }, { timeout: 8000 });
    const deployPosts = mockPost.mock.calls.filter((c) => c[0] === "/projects/p_one/deploy");
    expect(deployPosts).toHaveLength(1);
  }, 15000);
});
