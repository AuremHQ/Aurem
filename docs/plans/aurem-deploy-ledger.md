# Aurem Deploy from Ora - ledger (2026-12-06)

Class: sensitive. Mode: inline (no subagents). Branch: claude/eloquent-goodall-2cty9y (local commits only, no push without go-ahead).

| # | Task | Status |
|---|------|--------|
| 1 | Client services/aurem_deploy_client.py + tests | todo |
| 2 | Service services/aurem_deploy_service.py (validators, link, deploy state) + tests | todo |
| 3 | Routes routers/aurem_deploy.py + main.py wiring + integration/security tests | todo |
| 4 | Indexes (db_indexes.py) + env docs | todo |
| 5 | UI AuremDeployPanel.jsx + vitest | todo |
| 6 | Sweep, ruff, baseline diff, T6 red-team, report | todo |

Decisions: lazy deployer-project link on first Deploy (no hook in add_project); non-owned project -> 403 (single answer for missing/not-owned); create_project/trigger_deploy never auto-retried.
