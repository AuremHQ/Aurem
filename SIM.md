# Ora by Aurem — Self-Improvement Memory (SIM)

Per the SIM paper (arXiv 2611.18856, Nov 13 2026): one entry
per attempted change, grouped by recurring problem, with the
predicted outcome written BEFORE evaluation and the measured
outcome appended AFTER. Failed attempts are kept — a change
that failed under one model is never silently re-proposed
under the same model. Append-only: entries are never rewritten;
an outcome is a new block appended below the entry.

Rules:
- Read the entry's group (failed first) before proposing a
  change for that problem — see sim.read_group().
- Status: provisional (fix applied, awaiting verification),
  kept (verification passed), reverted (verification failed,
  or the change was undone).
- Model identity is recorded on every entry (model name +
  digest when known). An entry applies only to the model it
  was learned under — see sim.identity_matches().
- A prompt-change entry MUST carry prompt_hash (Teji's Dec 1
  decision: eval runs save the prompt hash); other attempts
  leave it empty — see evals/runner.compute_prompt_hash().
- Tests pass an explicit temp path (or set ORA_SIM_PATH) —
  they never write here.


## SIM-0001 — loop-verify-heal/lint — provisional
- Problem: loop-verify-heal/lint
- Change: self-heal lint in bad.py
- Rationale: SyntaxError: '(' was never closed (<unknown>, line 1) bad.py: SyntaxError: '(' was never closed (<unknown>, line 1)
- Predicted: lint errors resolved; file passes re-verify
- Observed: (pending evaluation)
- Model: 
- Model digest: 
- Bench: 
- Round: 
- Proposal: lint-heal@bad.py#lint
- Prompt hash: 
- Date: 2027-01-02 01:23
- Status: provisional

### Outcome for SIM-0001
- Date: 2027-01-02 01:23
- Observed: verify still failing after heal: SyntaxError: '(' was never closed (<unknown>, line 1)
- Status: reverted

## SIM-0002 — loop-verify-heal/lint — provisional
- Problem: loop-verify-heal/lint
- Change: self-heal lint in bad.py
- Rationale: SyntaxError: '(' was never closed (<unknown>, line 1) bad.py: SyntaxError: '(' was never closed (<unknown>, line 1)
- Predicted: lint errors resolved; file passes re-verify
- Observed: (pending evaluation)
- Model: 
- Model digest: 
- Bench: 
- Round: 
- Proposal: lint-heal@bad.py#lint
- Prompt hash: 
- Date: 2027-01-02 01:23
- Status: provisional

### Outcome for SIM-0002
- Date: 2027-01-02 01:23
- Observed: verify still failing after heal: SyntaxError: '(' was never closed (<unknown>, line 1)
- Status: reverted

## SIM-0003 — loop-verify-heal/lint — provisional
- Problem: loop-verify-heal/lint
- Change: self-heal lint in b.py
- Rationale: b.py:1:7: SyntaxError b.py:1:7: SyntaxError
- Predicted: lint errors resolved; file passes re-verify
- Observed: (pending evaluation)
- Model: 
- Model digest: 
- Bench: 
- Round: 
- Proposal: lint-heal@b.py#lint
- Prompt hash: 
- Date: 2027-01-02 01:23
- Status: provisional

### Outcome for SIM-0003
- Date: 2027-01-02 01:23
- Observed: verify passed after heal: 1/1 files ok, 0 errors
- Status: kept

## SIM-0004 — loop-verify-heal/lint — provisional
- Problem: loop-verify-heal/lint
- Change: self-heal lint in bad.py
- Rationale: bad.py:1:7: SyntaxError bad.py:1:7: SyntaxError
- Predicted: lint errors resolved; file passes re-verify
- Observed: (pending evaluation)
- Model: 
- Model digest: 
- Bench: 
- Round: 
- Proposal: lint-heal@bad.py#lint
- Prompt hash: 
- Date: 2027-01-02 01:23
- Status: provisional

### Outcome for SIM-0004
- Date: 2027-01-02 01:23
- Observed: verify still failing after heal: bad.py:1:7: SyntaxError
- Status: reverted

## SIM-0005 — loop-verify-heal/lint — provisional
- Problem: loop-verify-heal/lint
- Change: self-heal lint in bad.py
- Rationale: bad.py:1:7: SyntaxError bad.py:1:7: SyntaxError
- Predicted: lint errors resolved; file passes re-verify
- Observed: (pending evaluation)
- Model: 
- Model digest: 
- Bench: 
- Round: 
- Proposal: lint-heal@bad.py#lint
- Prompt hash: 
- Date: 2027-01-02 01:23
- Status: provisional

### Outcome for SIM-0005
- Date: 2027-01-02 01:23
- Observed: verify still failing after heal: bad.py:1:7: SyntaxError
- Status: reverted

## SIM-0006 — loop-verify-heal/lint — provisional
- Problem: loop-verify-heal/lint
- Change: self-heal lint in bad.py
- Rationale: SyntaxError: expected ':' (<unknown>, line 1) bad.py: SyntaxError: expected ':' (<unknown>, line 1)
- Predicted: lint errors resolved; file passes re-verify
- Observed: (pending evaluation)
- Model: 
- Model digest: 
- Bench: 
- Round: 
- Proposal: lint-heal@bad.py#lint
- Prompt hash: 
- Date: 2027-01-02 01:23
- Status: provisional

### Outcome for SIM-0006
- Date: 2027-01-02 01:23
- Observed: verify passed after heal: 1/1 files ok, 0 errors
- Status: kept
