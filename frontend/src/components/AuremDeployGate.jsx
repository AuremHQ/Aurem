/**
 * AuremDeployGate.jsx - decides between the Aurem Deploy panel (children)
 * and the caller's fallback (the BYOH "Connect your VPS" panel).
 *
 * With a project, the answer comes from
 * GET /projects/{project_id}/deploy-status
 *   -> { ok, available, reason, hosted, linked, live_url }
 * Without one it falls back to the global GET /aurem-deploy/availability
 *   -> { available, reason }
 *
 * A project already hosted on Aurem Deploy must ALWAYS see the Aurem
 * Deploy screen (Deploy Now, old deploy logs, secrets, domains), even
 * when deploying is currently unavailable (switched off, API key not
 * connected, ...). The VPS fallback only shows when the server says
 * deploying is not available AND this project is not hosted there.
 * If the status request itself fails, a hosted hint already present on
 * the project (aurem_deploy_project_id, or a live/preview URL on
 * *.deploy.auremcto.com) still keeps the Aurem Deploy screen; with no
 * hint the fallback shows, as before.
 *
 * While the answer is pending it renders nothing, so neither screen
 * flashes up and then disappears. The resolved status is passed to the
 * children as a `deployStatus` prop (cloned onto a single component
 * element), or handed to a function child: {(deployStatus) => ...}.
 */
import React, { useEffect, useState } from "react";
import { api } from "../lib/api";

function urlHost(value) {
  if (typeof value !== "string" || !value.trim()) return "";
  const raw = value.trim();
  try {
    return new URL(raw).hostname.toLowerCase().replace(/\.$/, "");
  } catch {
    try {
      return new URL(`https://${raw}`).hostname.toLowerCase().replace(/\.$/, "");
    } catch {
      return "";
    }
  }
}

/** True when the project object itself says it already lives on Aurem Deploy. */
export function hasHostedHint(project) {
  if (!project) return false;
  if (project.aurem_deploy_project_id) return true;
  return [project.live_url, project.preview_url].some((u) =>
    urlHost(u).endsWith(".deploy.auremcto.com"));
}

function normalizeStatus(data) {
  const available = data?.available === true;
  return {
    available,
    hosted: data?.hosted === true,
    linked: data?.linked === true,
    live_url: typeof data?.live_url === "string" ? data.live_url : null,
    reason: typeof data?.reason === "string" && data.reason
      ? data.reason
      : (available ? "available" : "unknown"),
  };
}

export default function AuremDeployGate({ project, children, fallback = null }) {
  const projectId = project?.project_id || null;
  // Key the answer to the project it was fetched for, so switching
  // projects renders nothing (pending) instead of the previous
  // project's screen for a frame.
  const requestKey = projectId || "__availability__";
  const [answer, setAnswer] = useState(null); // { key, status, fetchError }

  useEffect(() => {
    let cancelled = false;
    const url = projectId
      ? `/projects/${encodeURIComponent(projectId)}/deploy-status`
      : "/aurem-deploy/availability";
    api.get(url)
      .then((r) => {
        if (!cancelled) {
          setAnswer({ key: requestKey, status: normalizeStatus(r?.data), fetchError: false });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setAnswer({
            key: requestKey,
            status: { available: false, hosted: false, linked: false, live_url: null, reason: "error" },
            fetchError: true,
          });
        }
      });
    return () => { cancelled = true; };
  }, [projectId, requestKey]);

  // Pending (or a stale answer for another project): render nothing.
  if (!answer || answer.key !== requestKey) return null;

  const { status, fetchError } = answer;
  const showChildren = status.available
    || status.hosted
    || (fetchError && hasHostedHint(project));
  if (!showChildren) return fallback;

  if (typeof children === "function") return children(status);
  if (React.isValidElement(children) && typeof children.type !== "string") {
    return React.cloneElement(children, { deployStatus: status });
  }
  return children;
}
