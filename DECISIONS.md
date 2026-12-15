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

## 2026-12-15 — Soft CI step triage (budget stays 22)
Triaged every `continue-on-error` / `|| true` across `.github/workflows/`. None flipped to blocking in this change; the budget is a ceiling, not a target.
- Benign, keep: `git fetch ... || true`, `kill ... || true`, `tail`/`cat` of logs, Slack posts, visual rebaseline helpers, bootstrap `curl` register in quality-gate, auto-qa report commit.
- Advisory by design, keep until pins are bumped: Guard 15 dependency CVE scan (`.github/workflows/ci.yml`), `pip-audit` in `.github/workflows/lock-check.yml`, Legacy lane (`pytest -m legacy`).
- Real hole, needs a decision: `.github/workflows/deploy.yml` step "Run backend tests" ends in `|| true`, so a red test run does not stop a deploy. Making it blocking can stop a deploy, so it waits for an explicit GO.
- The personal Claude Code local settings file (settings.local.json under .claude) is now untracked and git-ignored (personal permissions must not be shared). `.claude/settings.json` allow/deny rules are not changed here.

## 2026-12-15 — Tighten the shared Claude Code permissions
The shared Claude Code settings file under `.claude/` had 51 allow rules and no deny rules. Most were one-off leftovers: whole pytest file lists, throwaway session ids and scratch paths, and curl calls to a different GitHub owner. It also allowed `python3 -c` and `git stash`, both unsafe on shared checkouts.
- Allow rules cut from 51 to 9 (ruff, vitest, yarn lint/build, git log, pytest, read of the tmp folder).
- Deny rules added: `git push`, `git reset --hard`, `git clean`, `rm -rf`, `git stash`. A push now needs the person to run it or to allow it for that session.
