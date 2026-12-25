/**
 * AuremDeployGate - Aurem Deploy panel vs BYOH VPS fallback.
 *
 * No project: global /aurem-deploy/availability decides.
 * With a project: /projects/{id}/deploy-status decides, and a project
 * already hosted on Aurem Deploy keeps the Aurem Deploy screen even
 * when deploying is unavailable - the VPS fallback only shows when
 * the server says not available AND not hosted (or the request fails
 * and the project carries no hosted hint).
 */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, cleanup, waitFor } from "@testing-library/react";

vi.mock("../../lib/api", () => ({ api: { get: vi.fn() } }));

import { api } from "../../lib/api";
import AuremDeployGate from "../AuremDeployGate";

beforeEach(() => api.get.mockReset());
afterEach(() => cleanup());

const Child = () => <div data-testid="child">deploy ui</div>;
const Fallback = () => <div data-testid="fallback">connect your vps</div>;
const StatusChild = ({ deployStatus }) => (
  <div data-testid="child">
    {`available=${String(deployStatus?.available)} hosted=${String(deployStatus?.hosted)} reason=${deployStatus?.reason}`}
  </div>
);
const spg = { project_id: "p_spg", name: "SPG" };

describe("AuremDeployGate", () => {
  it("renders nothing until the server answers", async () => {
    let resolve;
    api.get.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    render(<AuremDeployGate><Child /></AuremDeployGate>);
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
    resolve({ data: { available: true } });
    expect(await screen.findByTestId("child")).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith("/aurem-deploy/availability");
  });

  it("shows the children when Deploy is available", async () => {
    api.get.mockResolvedValueOnce({ data: { available: true } });
    render(<AuremDeployGate><Child /></AuremDeployGate>);
    expect(await screen.findByTestId("child")).toBeInTheDocument();
  });

  it.each([[{ available: false }], [{}], [{ available: "true" }], [{ available: 1 }], [null], [undefined]])(
    "hides the children for %j", async (data) => {
      api.get.mockResolvedValueOnce({ data });
      render(<AuremDeployGate><Child /></AuremDeployGate>);
      await waitFor(() => expect(api.get).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 0));
      expect(screen.queryByTestId("child")).not.toBeInTheDocument();
    });

  it.each([[401], [403], [500], [undefined]])("hides the children when the request fails (%s)", async (status) => {
    api.get.mockRejectedValueOnce(Object.assign(new Error("x"), status ? { response: { status } } : {}));
    render(<AuremDeployGate><Child /></AuremDeployGate>);
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
  });

  it("hosted but unavailable: shows the Aurem Deploy children, never the VPS fallback", async () => {
    api.get.mockResolvedValueOnce({ data: {
      ok: true, available: false, reason: "key_unreadable",
      hosted: true, linked: true, live_url: "https://spg.deploy.auremcto.com",
    } });
    render(
      <AuremDeployGate project={spg} fallback={<Fallback />}>
        <StatusChild />
      </AuremDeployGate>,
    );
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
    expect(screen.queryByTestId("fallback")).not.toBeInTheDocument();
    const child = await screen.findByTestId("child");
    expect(api.get).toHaveBeenCalledWith("/projects/p_spg/deploy-status");
    expect(screen.queryByTestId("fallback")).not.toBeInTheDocument();
    // The panel gets the exact status so it can show the reason.
    expect(child).toHaveTextContent("available=false hosted=true reason=key_unreadable");
  });

  it("not hosted and unavailable: shows the VPS fallback", async () => {
    api.get.mockResolvedValueOnce({ data: {
      ok: true, available: false, reason: "disabled",
      hosted: false, linked: false, live_url: null,
    } });
    render(
      <AuremDeployGate project={spg} fallback={<Fallback />}>
        <Child />
      </AuremDeployGate>,
    );
    expect(await screen.findByTestId("fallback")).toBeInTheDocument();
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
  });

  it("available and not hosted yet: shows the children", async () => {
    api.get.mockResolvedValueOnce({ data: {
      ok: true, available: true, reason: "available",
      hosted: false, linked: false, live_url: null,
    } });
    render(
      <AuremDeployGate project={spg} fallback={<Fallback />}>
        <Child />
      </AuremDeployGate>,
    );
    expect(await screen.findByTestId("child")).toBeInTheDocument();
    expect(screen.queryByTestId("fallback")).not.toBeInTheDocument();
  });

  it.each([
    ["aurem_deploy_project_id", { ...spg, aurem_deploy_project_id: "adp_1" }],
    ["live_url on *.deploy.auremcto.com", { ...spg, live_url: "https://spg.deploy.auremcto.com" }],
    ["preview_url on *.deploy.auremcto.com", { ...spg, preview_url: "https://spg.deploy.auremcto.com/x" }],
  ])("status request fails but project has a hosted hint (%s): shows the children", async (_label, project) => {
    api.get.mockRejectedValueOnce(new Error("network down"));
    render(
      <AuremDeployGate project={project} fallback={<Fallback />}>
        <StatusChild />
      </AuremDeployGate>,
    );
    const child = await screen.findByTestId("child");
    expect(screen.queryByTestId("fallback")).not.toBeInTheDocument();
    expect(child).toHaveTextContent("reason=error");
  });

  it.each([
    ["no hint at all", spg],
    ["live_url on another host", { ...spg, live_url: "https://app.spghospitality.com" }],
    ["lookalike host", { ...spg, live_url: "https://spg.deploy.auremcto.com.evil.io" }],
  ])("status request fails with no hosted hint (%s): shows the fallback", async (_label, project) => {
    api.get.mockRejectedValueOnce(new Error("network down"));
    render(
      <AuremDeployGate project={project} fallback={<Fallback />}>
        <Child />
      </AuremDeployGate>,
    );
    expect(await screen.findByTestId("fallback")).toBeInTheDocument();
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
  });

  it("hands the status to a function child (render prop)", async () => {
    api.get.mockResolvedValueOnce({ data: {
      ok: true, available: false, reason: "disabled",
      hosted: true, linked: true, live_url: null,
    } });
    render(
      <AuremDeployGate project={spg} fallback={<Fallback />}>
        {(deployStatus) => <div data-testid="child">{deployStatus.reason}</div>}
      </AuremDeployGate>,
    );
    expect(await screen.findByTestId("child")).toHaveTextContent("disabled");
    expect(screen.queryByTestId("fallback")).not.toBeInTheDocument();
  });

  it("does not update after unmount", async () => {
    let resolve;
    api.get.mockImplementationOnce(() => new Promise((r) => { resolve = r; }));
    const { unmount } = render(<AuremDeployGate><Child /></AuremDeployGate>);
    unmount();
    resolve({ data: { available: true } });
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByTestId("child")).not.toBeInTheDocument();
  });
});
