"""ORA speed plan, Phase 3: total fallback deadline + per-model breaker.

Problem: call_openrouter_model walks 1 primary + 5 free models serially at
up to 25 s each (~150 s) when a provider is sick, and keeps hammering a
model that failed a minute ago.

Fix (flag LLM_FALLBACK_DEADLINE, default OFF):
  * one TOTAL time budget for the whole chain (default 40 s, max 120 s);
    each call gets min(its normal timeout, what is left);
  * a per-model breaker: after N consecutive fallback-worthy failures the
    model is parked for a cooldown, then given exactly one probe. Parked
    models are moved to the END of the list (standby), never dropped.
Process-local state, bounded memory. OFF = zero behaviour change.
"""
from __future__ import annotations

import math
import os
import time
from collections import OrderedDict
from collections.abc import Callable

DEFAULT_TOTAL_S = 40.0
MAX_TOTAL_S = 120.0
MIN_CALL_TIMEOUT_S = 3.0
MAX_TRACKED_MODELS = 256

_clock: Callable[[], float] = time.monotonic


def is_enabled() -> bool:
    return os.environ.get("LLM_FALLBACK_DEADLINE", "").strip().lower() in ("1", "true")


def total_budget_s() -> float:
    try:
        v = float(os.environ.get("LLM_FALLBACK_TOTAL_S", ""))
    except ValueError:
        return DEFAULT_TOTAL_S
    if not math.isfinite(v) or v <= 0:
        return DEFAULT_TOTAL_S
    return min(v, MAX_TOTAL_S)


class Deadline:
    def __init__(self, total_s: float, clock: Callable[[], float] | None = None):
        self._clock = clock or _clock
        self._end = self._clock() + total_s

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def call_timeout(self, default_s: float) -> float:
        return max(MIN_CALL_TIMEOUT_S, min(float(default_s), self.remaining()))


def new_deadline() -> Deadline | None:
    return Deadline(total_budget_s()) if is_enabled() else None


class _Entry:
    __slots__ = ("fails", "opened_at", "probing")

    def __init__(self):
        self.fails, self.opened_at, self.probing = 0, None, False


class ModelBreaker:
    def __init__(self, threshold: int = 3, cooldown_s: float = 60.0,
                 clock: Callable[[], float] | None = None):
        self.threshold, self.cooldown_s = threshold, cooldown_s
        self._clock = clock or _clock
        self._m: OrderedDict[str, _Entry] = OrderedDict()

    @staticmethod
    def _ok_name(model) -> bool:
        return isinstance(model, str) and bool(model)

    def _entry(self, model: str) -> _Entry:
        e = self._m.get(model)
        if e is None:
            e = self._m[model] = _Entry()
            while len(self._m) > MAX_TRACKED_MODELS:
                self._m.popitem(last=False)
        return e

    def _cooled(self, e: _Entry) -> bool:
        return e.opened_at is not None and self._clock() - e.opened_at >= self.cooldown_s

    def state(self, model: str) -> str:
        e = self._m.get(model) if self._ok_name(model) else None
        if e is None or e.opened_at is None:
            return "closed"
        return "half_open" if self._cooled(e) else "open"

    def peek_allows(self, model: str) -> bool:
        """Would allow() say yes? Does NOT consume the half-open probe."""
        e = self._m.get(model) if self._ok_name(model) else None
        if e is None or e.opened_at is None:
            return True
        return self._cooled(e) and not e.probing

    def allow(self, model: str) -> bool:
        if not self.peek_allows(model):
            return False
        e = self._m.get(model) if self._ok_name(model) else None
        if e is not None and e.opened_at is not None:
            e.probing = True            # the one probe
        return True

    def record_ok(self, model: str) -> None:
        if self._ok_name(model) and model in self._m:
            del self._m[model]

    def record_fail(self, model: str) -> None:
        if not self._ok_name(model):
            return
        e = self._entry(model)
        e.fails += 1
        e.probing = False
        if e.fails >= self.threshold:
            e.opened_at = self._clock()

    def release(self, model: str) -> None:
        """A non-model failure (bad prompt) ended a probe: neither ok nor sick."""
        e = self._m.get(model) if self._ok_name(model) else None
        if e is not None:
            e.probing = False


BREAKER = ModelBreaker()


def order_candidates(candidates: list[str], breaker: ModelBreaker | None = None) -> list[str]:
    """Healthy models first, parked ones last (standby). All parked or all
    healthy: unchanged. Never consumes a half-open probe."""
    b = breaker or BREAKER
    healthy = [m for m in candidates if b.peek_allows(m)]
    if not healthy or len(healthy) == len(candidates):
        return list(candidates)
    return healthy + [m for m in candidates if m not in healthy]
