# Eval gate + screen-proven (2026-12-31)

## Sach abhi

- Seed **khaali** hai (`eval_seed.json`, 0/50). 50 asal kaam aur sahi jawab
  **insaan** likhega aur approve karega — bot apna paper nahi likhe.
- Baseline score **nahi** hai (`baseline.json`, `NOT_MEASURED`). Koi pass
  number maujood nahi, aur fixture numbers ko Ora ka score kabhi mat bolo.
- Asal screen run **NOT MEASURED** hai — merge/deploy ke baad hi screen par
  asal kaam chala kar proof milega. Code me harness/checklist hai, bas.

## Gate ke niyam

| Cheez | Niyam |
|---|---|
| Set | 50 human-approved case, har ek: task, expected, time budget (s), cost budget (USD) |
| Baseline B | pinned: `seed_version` + seed ka `sha256` + baseline score |
| Case A kharab change | drop **>= 3** points = **FAIL**, merge blocked |
| Case B achha change | drop **<= 1** point = **PASS** (tolerance) |
| Beech wala | drop **== 2** = **HOLD**, merge blocked, insaan tay kare ya rerun |
| Case C revert | baseline score par wapas = PASS delta 0; wahi commit zyada score bole = FAIL fake; expected jawab badlo to pin toot-ta hai = FAIL |
| Time/kharcha | budget se upar wala case pass nahi gina jata; duration/cost gayab = FAIL |

## Insaan ko kya karna hai (seed bharna)

1. `eval_seed.json` me `case_template` jaisi 50 entries banao — asal user
   kaam, sahi natija, `human_approved: true`, apna naam, tareekh, budget.
2. `seed_version` badhao (maslan `1.0.0`).
3. Asal run chalao, results JSON banao (har case: `id`, `passed`,
   `duration_s`, `cost_usd`; upar `commit`, `seed_sha256`).
4. Baseline pin karo: `make_baseline_record(seed, score_points=<asal>,
   commit=<sha>, run_id=<run>)` ka output `baseline.json` me rakho.
5. Phir neeche wali workflow lagao, usme `--allow-not-measured` hata
   kar results ke saath chalao aur check ko required banao. Tabhi ye asal
   merge gate hai; usse pehle job green = sirf harness controls pass.

## Screen-proven checklist

Kram: user bole → scope+kharcha screen → user haan → tool chuna → kaam
hua → asal kharcha (source ke saath) → proof (screenshot/log/file/url).
`evals/screen_proven.py` record check karta hai: sab kadam sahi kram me
hon tabhi `PROVEN`; record na ho to `NOT_MEASURED`; aadha ho to
`INCOMPLETE`. Scope+kharcha wali screen PR #507 (scope/kharcha/tool) se
aayegi — ye PR use chhuta nahi, sirf proof ka record/checklist deta hai.

## Chalana

```bash
cd backend
python -m evals.gate --allow-not-measured      # abhi NOT_MEASURED, exit 0
python -m evals.gate                            # NOT_MEASURED, exit 2
python -m evals.screen_proven                   # SCREEN: NOT MEASURED
python -m pytest tests/test_eval_gate_screen_proven_dec31.py -q
```

## CI workflow — abhi WIRED NAHI (permission)

2026-12-31 ko jis GitHub integration se ye PR bana, use workflows
permission nahi hai (`.github/workflows/eval-gate.yml` push par 403).
Isliye workflow file is PR me **nahi** hai. Jiske paas permission hai
(Teji / Claude Code), wo ye exact file `.github/workflows/eval-gate.yml`
par rakhe. Tab tak gate sirf local/CLI hai, merge-gate WIRED nahi.

```yaml
# Eval gate harness (Teji 2026-12-31).
#
# SACH: shipped seed is EMPTY (human writes the 50 tasks + answers; bot
# apna paper nahi likhe) and no baseline score is pinned, so the eval
# verdict is NOT_MEASURED. This job being green proves ONLY the gate
# controls (fixture Case A/B/C in the tests) — it is NOT an eval pass
# and NOT screen-proven. Asal screen run merge/deploy bina NOT MEASURED.
#
# Jab human seed (50 approved) + pinned baseline aa jaye: results file
# ke saath `python -m evals.gate --results <file>` bina
# --allow-not-measured chalao aur is check ko required banao. Tab
# drop >= 3 FAIL, drop <= 1 PASS, drop == 2 HOLD (merge blocked).
name: eval-gate

on:
  pull_request:
    paths:
      - "backend/evals/**"
      - "backend/tests/test_eval_gate_screen_proven_dec31.py"
      - ".github/workflows/eval-gate.yml"
  workflow_dispatch:

jobs:
  eval-gate-harness-not-measured-until-human-seed:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install pytest (harness controls only)
        run: python -m pip install --quiet pytest
      - name: Gate controls - fixture Case A/B/C + screen checklist
        working-directory: backend
        run: python -m pytest tests/test_eval_gate_screen_proven_dec31.py -q -p no:cacheprovider
      - name: Eval verdict (NOT_MEASURED until human seed + pinned baseline)
        working-directory: backend
        run: |
          python -m evals.gate --allow-not-measured
          echo "::warning::EVAL NOT_MEASURED - seed khaali hai, ye pass nahi hai"
      - name: Screen verdict (NOT_MEASURED until a real screen run record)
        working-directory: backend
        run: |
          python -m evals.screen_proven --allow-not-measured
          echo "::warning::SCREEN NOT MEASURED - asal screen run merge/deploy ke baad hoga"
```
