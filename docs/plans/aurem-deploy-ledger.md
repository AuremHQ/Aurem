# Aurem Deploy from Ora - ledger (2026-12-06)

Class: sensitive. Mode: inline (no subagents). Branch: claude/eloquent-goodall-2cty9y (local commits only, no push without go-ahead).

| # | Task | Status |
|---|------|--------|
| 1 | Client services/aurem_deploy_client.py + tests | done |
| 2 | Service services/aurem_deploy_service.py (validators, link, deploy state) + tests | done |
| 3 | Routes routers/aurem_deploy.py + main.py wiring + integration/security tests | done |
| 4 | Indexes (db_indexes.py) + env docs | done |
| 5 | UI AuremDeployPanel.jsx + vitest | done |
| 6 | Sweep, ruff, baseline diff, T6 red-team, report | done |

Decisions: lazy deployer-project link on first Deploy (no hook in add_project); non-owned project -> 403 (single answer for missing/not-owned); create_project/trigger_deploy never auto-retried.

Not pushed. Open items for the owner: set AUREM_DEPLOY_API_KEY (+ optional URL) on the VPS; verify the real deployer response shapes (see final report, Not tested).

## Addendum 2026-12-06 (second request)
- Rebuilt on current origin/main (the first branch shared no history with main).
- Admin tab "Aurem Deploy" (Admin -> CONFIG): API URL, API key (encrypted at rest), on/off switch, connection test. Env wins; switch is a kill switch.
- Users: Deploy panel appears on the Deploy page only when `GET /aurem-deploy/availability` says so.
