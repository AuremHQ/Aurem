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
5. Phir `.github/workflows/eval-gate.yml` me `--allow-not-measured` hata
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
