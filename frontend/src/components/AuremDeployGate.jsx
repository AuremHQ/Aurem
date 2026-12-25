/**
 * AuremDeployGate.jsx - renders its children only when an admin has configured Aurem Deploy
 * and switched it on (GET /aurem-deploy/availability). While the answer is pending, and on any
 * error, it renders nothing: the Deploy option never flashes up and then disappears.
 */
import { useEffect, useState } from "react";
import { api } from "../lib/api";

export default function AuremDeployGate({ children, fallback = null }) {
  const [available, setAvailable] = useState(null);

  useEffect(() => {
    let cancelled = false;
    api.get("/aurem-deploy/availability")
      .then((r) => { if (!cancelled) setAvailable(r?.data?.available === true); })
      .catch(() => { if (!cancelled) setAvailable(false); });
    return () => { cancelled = true; };
  }, []);

  // Pending: render nothing (no flash). Available: Aurem Deploy panel.
  // Not available: the caller's fallback (BYOH VPS panel) — the VPS
  // screen only ever shows when Aurem Deploy does not host the project.
  if (available === null) return null;
  return available ? children : fallback;
}
