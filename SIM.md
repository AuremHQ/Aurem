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

