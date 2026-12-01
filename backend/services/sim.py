"""Self-Improvement Memory (SIM) for Ora by Aurem.

Pure functions + append-only file I/O; imports STDLIB ONLY — it
must NOT import any ORA module, so test_sim.py runs hermetic and
a SIM failure can never take down a fix, a loop, or an eval.

The SIM paper (arXiv 2611.18856, Nov 13 2026) keeps one structured
log entry per attempted change: the problem group, the change, the
rationale, the PREDICTED outcome (written before evaluation) and
the OBSERVED outcome (appended after, with measured numbers), plus
the evaluation context (model, bench/task, round, date). Failed
attempts are kept, not deleted — a change that failed under one
model is never silently re-proposed under the same model.

The log lives at the repo root (SIM.md) so it travels with the
code, and it is append-only: an entry is never rewritten; an
outcome is a new block appended below the entry. Every public
function is best-effort and never raises — a SIM failure must never
fail a run, a fix, or a loop.

Server safety: ORA runs as a server, so concurrent writers are
real. Writes take a file lock with a timeout (_FileLock: fcntl
flock on POSIX, lockfile fallback elsewhere). A lock that cannot
be taken means no entry — never a raise, never a half-write.

Model identity (the learning-leak fix): every entry records the
model name and the digest when known. identity_matches() is
fail-closed — a run that knows its model never matches an entry
that recorded neither, and an entry learned under model A never
applies to a run under model B. When either side knows a digest,
both must know it and it must match (a name alone cannot prove
the weights are the same); only when neither side has a digest
does the name decide. The same rule guards the micro-skills
facts in the harness (see microskills._fact_applies).

Prompt hash (Teji's Dec 1 decision): eval runs save the prompt
hash with every run. An entry for a prompt change MUST carry
``prompt_hash`` (see evals/runner.compute_prompt_hash); any other
attempt leaves it empty.
"""

import os
import re
import time

try:
    import fcntl
    _HAVE_FCNTL = True
except ImportError:  # pragma: no cover - non-POSIX (Windows) fallback
    fcntl = None  # type: ignore[assignment]
    _HAVE_FCNTL = False

SIM_STATUSES = ("provisional", "kept", "reverted")

_HEADER = (
    "# Ora by Aurem — Self-Improvement Memory (SIM)\n"
    "\n"
    "Per the SIM paper (arXiv 2611.18856, Nov 13 2026): one entry\n"
    "per attempted change, grouped by recurring problem, with the\n"
    "predicted outcome written BEFORE evaluation and the measured\n"
    "outcome appended AFTER. Failed attempts are kept — a change\n"
    "that failed under one model is never silently re-proposed\n"
    "under the same model. Append-only: entries are never rewritten;\n"
    "an outcome is a new block appended below the entry.\n"
    "\n"
    "Rules:\n"
    "- Read the entry's group (failed first) before proposing a\n"
    "  change for that problem — see sim.read_group().\n"
    "- Status: provisional (fix applied, awaiting verification),\n"
    "  kept (verification passed), reverted (verification failed,\n"
    "  or the change was undone).\n"
    "- Model identity is recorded on every entry (model name +\n"
    "  digest when known). An entry applies only to the model it\n"
    "  was learned under — see sim.identity_matches().\n"
    "- A prompt-change entry MUST carry prompt_hash (Teji's Dec 1\n"
    "  decision: eval runs save the prompt hash); other attempts\n"
    "  leave it empty — see evals/runner.compute_prompt_hash().\n"
    "- Tests pass an explicit temp path (or set ORA_SIM_PATH) —\n"
    "  they never write here.\n"
    "\n"
)

_PENDING = "(pending evaluation)"


class _FileLock:
    """Best-effort exclusive lock with a timeout. Never raises.

    POSIX: fcntl.flock on the lock file (one open description per
    acquirer, so two locks in the same process still exclude each
    other). Elsewhere: O_EXCL lockfile creation, with a stale
    lock (>60s old) broken so a crashed holder cannot wedge the
    log forever. acquire() returns False on timeout or error;
    release() is always safe to call.
    """

    _STALE_SECONDS = 60.0

    def __init__(self, lock_path):
        self.lock_path = lock_path
        self._fh = None
        self._fd = None

    def acquire(self, timeout=10):
        deadline = time.monotonic() + max(0, timeout)
        if _HAVE_FCNTL:
            try:
                self._fh = open(self.lock_path, "a", encoding="utf-8")
            except OSError:
                return False
            while True:
                try:
                    fcntl.flock(self._fh.fileno(),
                                fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except OSError:
                    if time.monotonic() >= deadline:
                        try:
                            self._fh.close()
                        except OSError:
                            pass
                        self._fh = None
                        return False
                    time.sleep(0.05)
        while True:
            try:
                self._fd = os.open(self.lock_path,
                                   os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return True
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(self.lock_path)
                    if age > self._STALE_SECONDS:
                        os.unlink(self.lock_path)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
            except OSError:
                return False

    def release(self):
        try:
            if self._fh is not None:
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                self._fh.close()
                self._fh = None
            elif self._fd is not None:
                os.close(self._fd)
                self._fd = None
                try:
                    os.unlink(self.lock_path)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001 - lock release: never raises
            self._fh = None
            self._fd = None


def sim_path(path=None):
    """The SIM log path (``path`` overrides everything — tests use
    it to point at a temp file). Otherwise ORA_SIM_PATH when set,
    else the repo-root log (two levels above this file, so it
    travels with the code no matter the process working dir)."""
    if path:
        return path
    env = os.environ.get("ORA_SIM_PATH")
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "..", "SIM.md"))


def _now():
    return time.strftime("%Y-%m-%d %H:%M")


def _clean(value):
    """One line of log text: anything (incl. None) becomes a single
    stripped line; embedded newlines collapse to spaces so an entry
    can never break the file's parse."""
    return re.sub(r"\s+", " ", str(value or "")).strip()


def problem_group(task_type, failure_kind):
    """The SIM group key for a problem: ``task-type/failure-kind``.
    The same key groups fix attempts for one recurring problem
    (e.g. ``fix/sql_injection``)."""
    return "%s/%s" % (_clean(task_type) or "?",
                      _clean(failure_kind) or "?")


def identity_matches(entry_model, entry_digest, model, model_digest):
    """Fail closed: True when the entry's recorded identity matches
    the run's identity. A run that knows its model (name or digest)
    never matches an entry that recorded neither; a run that knows
    nothing matches everything (legacy callers keep old behaviour).
    When either side knows a digest, BOTH must know it and it must
    match — a name alone cannot prove the weights are the same
    (the tag may have been re-pulled). Only when neither side has
    a digest does the model name decide (API models, which have no
    Ollama digest, still match by name)."""
    if not model and not model_digest:
        return True
    if model_digest or entry_digest:
        return bool(model_digest and entry_digest
                    and model_digest == entry_digest)
    if model and entry_model:
        return model == entry_model
    return False


def entry_applies(entry, model=None, model_digest=None):
    """True when a SIM entry may be applied to a run under the
    given model identity (see identity_matches)."""
    if not isinstance(entry, dict):
        return False
    return identity_matches(entry.get("model") or "",
                            entry.get("model_digest") or "",
                            model, model_digest)


def make_entry(problem, change, rationale, predicted, model="",
               model_digest="", bench="", round_no="",
               proposal_id="", prompt_hash=""):
    """One SIM entry dict (no id yet — begin_attempt assigns it).
    ``predicted`` is the outcome expected BEFORE evaluation; the
    measured outcome arrives later via record_outcome.
    ``prompt_hash`` is the sha of the prompt under test — set only
    when the attempt IS a prompt change, else empty."""
    return {
        "id": "",
        "problem": _clean(problem),
        "change": _clean(change),
        "rationale": _clean(rationale),
        "predicted": _clean(predicted),
        "observed": _PENDING,
        "model": _clean(model),
        "model_digest": _clean(model_digest),
        "bench": _clean(bench),
        "round": _clean(round_no),
        "proposal_id": _clean(proposal_id),
        "prompt_hash": _clean(prompt_hash),
        "date": _now(),
        "status": "provisional",
    }


def new_entry_id(entries):
    """The next id for a log holding ``entries`` (SIM-0001, ...)."""
    seen = 0
    for entry in entries or []:
        try:
            num = int(str(entry.get("id") or "").split("-", 1)[1])
        except (IndexError, ValueError):
            continue
        seen = max(seen, num)
    return "SIM-%04d" % (seen + 1)


def _entry_block(entry):
    lines = ["## %s — %s — %s"
             % (entry["id"], entry["problem"], entry["status"])]
    for key, label in (("problem", "Problem"), ("change", "Change"),
                       ("rationale", "Rationale"),
                       ("predicted", "Predicted"),
                       ("observed", "Observed"),
                       ("model", "Model"),
                       ("model_digest", "Model digest"),
                       ("bench", "Bench"), ("round", "Round"),
                       ("proposal_id", "Proposal"),
                       ("prompt_hash", "Prompt hash"),
                       ("date", "Date"), ("status", "Status")):
        lines.append("- %s: %s" % (label, entry.get(key) or ""))
    return "\n".join(lines) + "\n"


def _outcome_block(entry_id, observed, status):
    return ("\n### Outcome for %s\n"
            "- Date: %s\n"
            "- Observed: %s\n"
            "- Status: %s\n" % (entry_id, _now(), _clean(observed),
                                status))


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def _append_text(path, text):
    """Append ``text`` to the log, writing the header first when
    the file is new or empty. Returns True on success."""
    try:
        existing = _read_text(path)
        with open(path, "a", encoding="utf-8") as f:
            if not existing.strip():
                f.write(_HEADER)
            f.write(text)
        return True
    except OSError:
        return False


def begin_attempt(problem, change, rationale, predicted, model="",
                  model_digest="", bench="", round_no="",
                  proposal_id="", prompt_hash="", path=None):
    """Log a change BEFORE it is evaluated: the predicted outcome
    is fixed now, honestly, and can never be rewritten to match
    what happened. Returns the entry dict (with its id), or None
    when the log cannot be written. Never raises."""
    path = sim_path(path)
    entry = make_entry(problem, change, rationale, predicted,
                       model=model, model_digest=model_digest,
                       bench=bench, round_no=round_no,
                       proposal_id=proposal_id,
                       prompt_hash=prompt_hash)
    lock = _FileLock(path + ".lock")
    try:
        if not lock.acquire(timeout=10):
            return None
        try:
            entry["id"] = new_entry_id(
                read_entries(path))
            if not _append_text(path, "\n" + _entry_block(entry)):
                return None
            return entry
        finally:
            lock.release()
    except Exception:  # noqa: BLE001 - SIM write: any failure means no entry, never a raise
        return None


def record_outcome(entry_id, observed, status, path=None):
    """Append the MEASURED outcome for ``entry_id`` (status kept /
    provisional / reverted). The original entry text is never
    rewritten — the outcome is a new block, so a later read sees
    both the prediction and what actually happened. Returns True
    when the block was appended, False when the id is unknown, the
    status is invalid, or the log cannot be written. Never raises."""
    if status not in SIM_STATUSES:
        return False
    entry_id = _clean(entry_id)
    if not entry_id:
        return False
    path = sim_path(path)
    lock = _FileLock(path + ".lock")
    try:
        if not lock.acquire(timeout=10):
            return False
        try:
            ids = {e.get("id") for e in read_entries(path)}
            if entry_id not in ids:
                return False
            return _append_text(
                path, _outcome_block(entry_id, observed, status))
        finally:
            lock.release()
    except Exception:  # noqa: BLE001 - SIM write: any failure means no outcome, never a failed run
        return False


def _parse_entries(text):
    """Parse the log text into entry dicts. A malformed line or
    block is skipped, never raised; the latest outcome block wins
    for observed/status (the original entry text is untouched).
    Outcome blocks are appended at the END of the file, so they
    are matched to their entry by id — never to whatever entry
    heading came last."""
    entries = []
    by_id = {}
    current = None
    outcome_for = None
    for line in (text or "").splitlines():
        head = re.match(r"^## (SIM-\d+) — (.*?) — (\S+)\s*$", line)
        if head:
            current = {"id": head.group(1),
                       "problem": head.group(2).strip(),
                       "change": "", "rationale": "",
                       "predicted": "", "observed": _PENDING,
                       "model": "", "model_digest": "", "bench": "",
                       "round": "", "proposal_id": "",
                       "prompt_hash": "", "date": "",
                       "status": head.group(3)}
            entries.append(current)
            by_id[current["id"]] = current
            outcome_for = None
            continue
        out_head = re.match(r"^### Outcome for (SIM-\d+)\s*$", line)
        if out_head:
            outcome_for = out_head.group(1)
            continue
        field = re.match(r"^- ([A-Za-z ]+): (.*)$", line)
        if not field:
            continue
        key = {"Problem": "problem", "Change": "change",
               "Rationale": "rationale", "Predicted": "predicted",
               "Observed": "observed", "Model": "model",
               "Model digest": "model_digest", "Bench": "bench",
               "Round": "round", "Proposal": "proposal_id",
               "Prompt hash": "prompt_hash",
               "Date": "date", "Status": "status"}.get(
                   field.group(1))
        if key is None:
            continue
        value = field.group(2).strip()
        if outcome_for is not None:
            target = by_id.get(outcome_for)
            if target is not None \
                    and key in ("observed", "status") and value:
                target[key] = value
        elif current is not None:
            current[key] = value
    return entries


def read_entries(path=None):
    """All SIM entries in file order, with the latest outcome
    merged in. [] when the log is missing or unreadable. Never
    raises."""
    try:
        return _parse_entries(_read_text(sim_path(path)))
    except Exception:  # noqa: BLE001 - SIM read: any failure means no entries, never a raise
        return []


def entries_for_group(entries, problem):
    """The entries for one problem group, failed (reverted) FIRST
    then newest first — the mandatory-read order: the failures are
    what a proposer must see before trying the same change again."""
    group = [e for e in (entries or [])
             if isinstance(e, dict) and e.get("problem") == problem]
    # Reverted first, newest first within each half.
    failed = sorted([e for e in group if e.get("status") == "reverted"],
                    key=lambda e: e.get("date") or "", reverse=True)
    rest = sorted([e for e in group if e.get("status") != "reverted"],
                  key=lambda e: e.get("date") or "", reverse=True)
    return failed + rest


def read_group(problem, model=None, model_digest=None, path=None):
    """The mandatory read before proposing a change for ``problem``:
    the group's entries that apply to this model identity, failed
    first, plus the proposal ids a reverted entry already blocked
    under this model. ``blocked_proposal_ids`` is what a proposer
    must skip — a reverted entry's proposal is not tried again
    under the same model without a new reason."""
    entries = [e for e in entries_for_group(read_entries(path),
                                            problem)
               if entry_applies(e, model, model_digest)]
    blocked = sorted({e.get("proposal_id") for e in entries
                      if e.get("status") == "reverted"
                      and e.get("proposal_id")})
    return {"entries": entries,
            "failed": [e for e in entries
                       if e.get("status") == "reverted"],
            "blocked_proposal_ids": blocked}


def find_by_proposal_id(entries, proposal_id):
    """The latest entry carrying ``proposal_id`` (or None)."""
    wanted = _clean(proposal_id)
    if not wanted:
        return None
    found = None
    for entry in entries or []:
        if isinstance(entry, dict) \
                and entry.get("proposal_id") == wanted:
            found = entry
    return found
