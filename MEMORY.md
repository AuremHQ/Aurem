# MEMORY.md — project knowledge index (single entry point)

`memory/` holds 112 files written over many sessions. This file is the map. It indexes; it does not replace or rewrite anything. Add a line here when you add a doc (CI fails on dead links).

## Read order for any agent
1. `AGENTS.md` (canonical rules) → 2. `CLAUDE.md` (commands + cross-file architecture) → 3. `memory/AGENT_STANDING_RULES.md` (non-negotiable session rules) → 4. this file → 5. `DECISIONS.md` → 6. `WORKFLOWS.md`.

## Rules and standards
- `memory/AGENT_STANDING_RULES.md` — no-hallucination, preview-verified vs prod-verified labels
- `memory/HOUSE_RULES.md`, `memory/GUARDS_CHARTER.md`, `memory/AUDIT_METHODOLOGY.md`
- `CONTRIBUTING.md`, `DEVELOPER_HANDBOOK.md`, `docs/REGRESSION_GUARDS.md`

## Product and roadmap
- `memory/PRD.md`, `memory/ROADMAP.md`, `memory/AUREM_CANON.md`, `memory/PRODUCT_STRATEGY_2026_02.md`, `memory/FUTURE_BUILDS_LEDGER.md`
- `docs/PRD.md`, `docs/TRD.md`, `docs/UI_UX_BRIEF.md`, `docs/APP_FLOW.md`, `docs/SCHEMA.md`

## Architecture
- `SYSTEM_DESIGN.md`, `memory/CODEBASE_MAP.md`, `memory/SYSTEM_INVENTORY.md`
- `memory/architecture/` (01 system overview, 02 frontend, 03 backend core and routers, 04 services, 05 data and integrations)
- `memory/ARCHITECTURE_HOTSPOT_AUDIT_2026-02-11.md`, `memory/code_quality_ledger.md`

## Operations and deploy
- `memory/DEPLOY_RUNBOOK.md`, `memory/DEPLOY_VERIFICATION_CHECKLIST.md`, `docs/DEPLOYMENT.md`, `docs/environments.md`
- `memory/DISK_PRESSURE.md`, `memory/SENTRY_ACTIVATION_GUIDE.md`, `SENTRY_SETUP.md`

## Audits and incidents
- Audits: `memory/SYSTEM_AUDIT_2026_09_22.md`, `memory/CODEBASE_AUDIT.md`, `memory/TIER1_SECURITY_AUDIT_2026-02-14.md`, `memory/SESSION_5_DEEP_AUDIT.md`
- Postmortems: `postmortems/` and `memory/audit/`
- Ledgers: `memory/BUGS_LEDGER.md`, `memory/RECURRING_ISSUES.md`, `memory/PROOF-LEDGER.md`, `memory/RECON-LEDGER.md`

## Tests
- `memory/LEGACY_TEST_RUNBOOK.md`, `memory/LEGACY_TEST_AUDIT.md`, `memory/TEST_FAILURE_TRIAGE_2026-08-20.md`, `backend/tests/baseline_counts.txt`

## Loop / Parliament
- `memory/LOOP-STATE.md`, `memory/PARLIAMENT_V2_ROUTING_ROADMAP.md`

## Stable facts
- Repo AuremHQ/Aurem; backend `backend/` (FastAPI, port 8001, Mongo/Motor), frontend `frontend/` (Vite, port 3000). Details: `CLAUDE.md`.
- Fixes ship to the user's repo as a PR, never a direct push (`CLAUDE.md`).
- `memory/SYSTEM_INVENTORY.md`, `SIM.md` are maintained outside normal PRs; do not bundle edits to them.
