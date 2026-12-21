/**
 * Domain.jsx — Custom domain configuration.
 *
 * Custom domains are managed in ONE place only: the hosting enterprise
 * platform (Aurem Deploy), on each project's Domains tab. Ora does not
 * keep its own domain form/DNS flow any more — this page sends the user
 * to the platform where the domain is added, the DNS records are shown
 * copy-ready, and Verify issues HTTPS automatically.
 */
import React from "react";
import { Globe, ShieldCheck } from "lucide-react";
import Shell, { PageHeader } from "../components/Shell";
import RailShell from "../components/nav/RailShell";

export const HOSTING_PLATFORM_PROJECTS_URL =
  "https://www.deploy.auremcto.com/app/projects.html";

export default function Domain() {
  return (
    <Shell requireAuth chromeless>
      <RailShell>
      <PageHeader
        eyebrow="custom domain"
        title="Domain"
        sub="Custom domains are managed on the hosting platform, in one place."
      />

      <div className="card" data-testid="domain-hosting-platform" style={{ display: "grid", gap: 14, maxWidth: 560 }}>
        <p style={{ fontSize: 13, color: "var(--text-dim)", margin: 0 }}>
          Add your domain on the hosting enterprise platform: open your
          project, go to the <strong>Domains</strong> tab, add the custom
          domain, copy the DNS records it shows into your DNS provider
          (GoDaddy, Cloudflare, etc.), then press <strong>Verify</strong>.
          HTTPS is issued automatically once verification passes.
        </p>
        <div style={{ display: "flex", gap: 10 }}>
          <a
            data-testid="domain-open-hosting-platform"
            className="btn-primary"
            href={HOSTING_PLATFORM_PROJECTS_URL}
            target="_blank"
            rel="noopener noreferrer"
            style={{ display: "inline-flex", alignItems: "center", gap: 6, textDecoration: "none" }}
          >
            <Globe size={14} /> Open hosting platform
          </a>
        </div>
        <p style={{ fontSize: 12, color: "var(--text-faint)", margin: 0, display: "flex", alignItems: "center", gap: 6 }}>
          <ShieldCheck size={12} />
          One place for every project — no separate domain setup here.
        </p>
      </div>
    </RailShell>
    </Shell>
  );
}
