/**
 * AuremDeployGate.jsx - renders its children only when an admin has configured Aurem Deploy
 * and switched it on (GET /aurem-deploy/availability). While the answer is pending, and on any
 * error, it renders nothing: the Deploy option never flashes up and then disappears.
 */
import { useEffect, useState } from "react";
import { api } from "../lib/api";

export default function AuremDeployGate({ children }) {
  const [available, setAvailable] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api.get("/aurem-deploy/availability")
      .then((r) => { if (!cancelled) setAvailable(r?.data?.available === true); })
      .catch(() => { if (!cancelled) setAvailable(false); });
    return () => { cancelled = true; };
  }, []);

  return available ? children : null;
}
