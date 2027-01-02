"""Retry escalates to the Council only for a capability failure.

ORA spend incident 2027-01-01 ($4.86, 777 calls, 399 failed, Council
73% of cost): attempt >= 2 always ran the full Council, even when the
first attempt failed because the balance was gone, the provider timed
out or rate-limited. Those failures cannot be fixed by more models.

  blocked    (balance / cost cap / key rejected) -> no retry at all
  transient  (timeout / 429 / 5xx / network)      -> retry, single model
  capability (bad output, syntax, placeholders)   -> retry, Council (as before)
"""
import pytest

from core.parliament import routing
from services import loop_retry_policy as pol

BLOCKED = [
    "OpenRouter credits are exhausted.",
    "OpenRouter daily budget is exhausted. It resets at 2027-01-02T00:00:00Z",
    "429: llm_cost_cap_hit",
    "HTTP 402 Payment Required",
    "OpenRouter rejected the API key (auth error).",
]
TRANSIENT = [
    "timed out waiting on parliament",
    "HTTP 429 Too Many Requests",
    "503 Service Unavailable",
    "connection reset by peer",
    "network unreachable",
]
CAPABILITY = [
    "generated body failed syntax gate",
    "emitted elision marker",
    "no usable content",
    "",
    None,
]


@pytest.mark.parametrize("msg", BLOCKED)
def test_blocked_failures(msg):
    assert pol.classify_failure(msg) == "blocked"
    assert pol.retry_decision("blocked", 1) == {"retry": False, "council": False}


@pytest.mark.parametrize("msg", TRANSIENT)
def test_transient_failures(msg):
    assert pol.classify_failure(msg) == "transient"


@pytest.mark.parametrize("msg", CAPABILITY)
def test_capability_is_the_safe_default(msg):
    assert pol.classify_failure(msg) == "capability"


def test_exceptions_are_classified_by_type_and_text():
    assert pol.classify_failure(TimeoutError("x")) == "transient"
    assert pol.classify_failure(RuntimeError("credits are exhausted")) == "blocked"
    assert pol.classify_failure(RuntimeError("boom")) == "capability"


def test_cost_cap_wins_over_429_wording():
    assert pol.classify_failure("429 llm_cost_cap_hit") == "blocked"


def test_retry_decisions():
    assert pol.retry_decision("transient", 1) == {"retry": True, "council": False}
    assert pol.retry_decision("capability", 1) == {"retry": True, "council": True}
    assert pol.retry_decision("nonsense", 1) == {"retry": True, "council": True}


def test_regression_iter2027_transient_retry_stays_single_model():
    kw = {"mode": "swift", "task_type": "code_fix"}
    assert routing.should_use_single_model(attempt=2, **kw) is False
    d = pol.retry_decision("transient", 1)
    route_attempt = 2 if d["council"] else 1
    assert routing.should_use_single_model(attempt=route_attempt, **kw) is True


@pytest.mark.parametrize("flag,expect", [
    ("1", True), ("true", True), ("", False), ("0", False), ("no", False)])
def test_council_kill_switch(monkeypatch, flag, expect):
    monkeypatch.setenv("LOOP_COUNCIL_DISABLED", flag)
    assert routing.council_disabled() is expect
    got = routing.should_use_single_model(
        mode="maxx", task_type="code_fix", attempt=2)
    assert (got is True) is expect


def test_kill_switch_default_is_council_on(monkeypatch):
    monkeypatch.delenv("LOOP_COUNCIL_DISABLED", raising=False)
    assert routing.council_disabled() is False
    assert routing.should_use_single_model(
        mode="maxx", task_type="code_fix", attempt=2) is False


def test_kill_switch_never_touches_non_code_tasks(monkeypatch):
    monkeypatch.setenv("LOOP_COUNCIL_DISABLED", "1")
    assert routing.should_use_single_model(
        mode="maxx", task_type="advice", attempt=1) is False


def test_engine_retry_loop_uses_the_policy():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1]
           / "services" / "loop_engine.py").read_text()
    assert "loop_retry_policy" in src
    assert "retry_decision(" in src and "classify_failure" in src
