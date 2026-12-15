# WORKFLOWS.md — dev, testing, debugging, deployment

Base commands live in `AGENTS.md` section 4 and `CLAUDE.md`; this file adds the order and the scaffold gates. Not repeated: see those files.

## Dev loop (T1 TDD)
1. Branch from `main`; never work on main. 2. Failing test first (`backend/tests/test_regression_iter<N>_<desc>.py` for bug fixes). 3. Implement. 4. Run gates. 5. Open a DRAFT PR. CI also needs a changed test file when touching `backend/routers/`, `backend/services/` or `frontend/src/components/`.
```bash
cd backend && python3 -m pytest tests/<file>.py::<test>     # one test
ruff check backend/                                        # from repo root (what CI runs)
cd frontend && npx vitest run src/components/__tests__/<File>.test.jsx
```

## Scaffold gates (this repo's added CI)
```bash
python3 -I scripts/scaffold/check_standards.py                                   # standards.config
cd backend && mypy services core routers --ignore-missing-imports --follow-imports=silent --no-error-summary \
  | python3 -I ../scripts/scaffold/ratchet.py mypy --dir ../.ci-baselines         # type-check ratchet
python3 -m pytest scripts/scaffold/tests -q                                       # gate tooling tests
```
Use `mypy==2.4.1` in a clean venv (only mypy installed) so counts match CI. When you reduce findings, lower `.ci-baselines/mypy.txt` in the same PR.

## Debugging
Reproduce → isolate → one hypothesis at a time → root cause before fix. After 2 failed attempts stop and report. Never claim fixed without real evidence (`memory/AGENT_STANDING_RULES.md`). Runbooks: `memory/DEPLOY_RUNBOOK.md`, `memory/RECURRING_ISSUES.md`.

## Deploy (separate explicit GO from Teji)
Merge GO ≠ deploy GO. Deploy path and checks: `memory/DEPLOY_RUNBOOK.md`, `memory/DEPLOY_VERIFICATION_CHECKLIST.md`. Re-check `build_hash` from `/api/health` after deploy (`AGENTS.md` section 11). Never print secrets.
