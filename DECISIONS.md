# DECISIONS.md — decision log (index + new entries)

Existing decisions stay in their source docs; this file indexes them and holds new dated entries (newest first). Entry: Decision / Why / Alternatives rejected / Owner / Source.

## 2026-12-15 — Scaffold gates (this PR)
Decision: a new workflow `.github/workflows/scaffold-gates.yml` adds `standards` and `typecheck` jobs. Backend mypy findings are frozen as a count in `.ci-baselines/mypy.txt` and may only go down (`scripts/scaffold/ratchet.py`). Existing soft CI steps (22 measured: `continue-on-error: true` plus `|| true`; not individually triaged) are budgeted, not hidden: `standards.config` caps them at 22 so none can be added.
Why: ORA had no type-check gate; ~500 legacy findings cannot be fixed in one reviewable PR. Alternatives rejected: advisory-only mypy; editing the 600-line `.github/workflows/ci.yml`.
Owner: Teji (GO 2026-12-15 12:05 EST).

## 2026-12 — Audit-fix batch (indexes, N+1, caches, optimistic UI)
- Mongo indexes are created in two places: `backend/scripts/init_prod_collections.py` (bootstrap) and `backend/services/db_indexes.py` (unique/dedup); startup steps are isolated so one failing index cannot block the rest (`run_index_steps`).
- Feature-flag cache is per-process with a 60s TTL (`backend/services/feature_flags.py`); not shared across workers (open item).
- Optimistic UI only for reversible toggles; destructive actions (suspend) stay pessimistic.
- Markdown images: URL-parse + http/https only, never regex-validated.
Source: merged PRs #439–#452, `CLAUDE.md`.

## Indexed earlier decisions
| Topic | Source |
|---|---|
| Standing agent rules | `memory/AGENT_STANDING_RULES.md` |
| House rules, guards | `memory/HOUSE_RULES.md`, `memory/GUARDS_CHARTER.md` |
| Parliament routing | `memory/PARLIAMENT_V2_ROUTING_ROADMAP.md` |
| LLM split migration | `memory/LLM_SPLIT_MIGRATION_PLAN.md` |
| Media storage (GridFS) design | `memory/GRIDFS_MEDIA_STORAGE_DESIGN.md` |
| Scaling plan | `memory/SCALING_PLAN_2026_09_22.md` |
| Fix ships as PR, quota deducted only on success | `CLAUDE.md` ship flow, `backend/services/scan_fix_quota.py` |
| Test baseline lock + coverage ratchet | `backend/tests/baseline_counts.txt`, `backend/scripts/ci_check_coverage_ratchet.py` |
| Incident-driven decisions | `postmortems/` |
