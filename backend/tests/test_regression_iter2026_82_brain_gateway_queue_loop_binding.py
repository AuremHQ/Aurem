"""tests/test_regression_iter2026_82_brain_gateway_queue_loop_binding.py

ORA Brain gateway — loop-bound queue wedge (found 2026-12-07 while
triaging test_phase2c_chat_router.py).

Root cause: services/brain_gateway.py keeps ONE module-global
asyncio.Queue (`_write_queue`) shared by the drain worker. In
CPython 3.12 asyncio.Queue binds to the first loop that uses it
(_LoopBoundMixin): a later .get()/.put_nowait() from a DIFFERENT
loop raises RuntimeError instantly instead of suspending. Each
TestClient spins up its own portal loop (and anyio runs it via
asyncio.run, which cancels pending tasks on exit), so the SECOND
TestClient in one process got a fresh worker whose get() raised on
every iteration; _drain_forever's `except Exception: continue`
swallowed it with no yield, so the worker's __step__ never
returned — the whole loop wedged (~380k dropped/sec) and the
client's close (lifespan shutdown) hung forever. pytest-timeout
could not fire: the main thread was parked in a futex inside
portal.call.

The fix (same change): _ensure_queue() replaces a queue bound to
a dead loop with a fresh one for the current loop, and the drain
worker's except path yields (sleep 0.05) so no synchronous error
can ever wedge the loop again.

These tests drive TWO real event loops in one process (asyncio.run
per loop, exactly like the portal teardown) — a single-loop test
cannot reproduce the bug. The end-to-end test runs the second loop
in a daemon thread with a hard join timeout, so the pre-fix
behaviour FAILS the test instead of hanging the suite.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

import services.brain_gateway as bg
from cto_services import db as _dbmod


class _FakeColl:
    def __init__(self):
        self.rows = []

    async def insert_one(self, row):
        self.rows.append(row)


class _FakeDB:
    def __init__(self):
        self._coll = _FakeColl()

    def __getitem__(self, name):
        return self._coll


def _record_kwargs():
    return dict(
        user_id="u1", project_id="p1", task_type="fix", model="claude",
        latency_ms=1.0, surface="test",
    )


@pytest.fixture(autouse=True)
def _reset_gateway_state(monkeypatch):
    monkeypatch.setattr(bg, "_write_queue", None)
    monkeypatch.setattr(bg, "_worker_task", None)
    monkeypatch.setattr(bg, "_dropped_count", 0)
    yield
    # asyncio.run() already cancels the worker when its loop exits,
    # so this is normally a no-op; only cancel if a worker somehow
    # survived on a still-open loop.
    task = bg._worker_task
    if task is not None and not task.done():
        try:
            if not task.get_loop().is_closed():
                task.cancel()
        except Exception:  # noqa: BLE001 - teardown best-effort only
            pass


class TestQueueReboundToSecondLoop:
    def test_second_loop_worker_drains_instead_of_spinning(self):
        """End-to-end repro: worker + queue on loop 1, then a fresh
        worker on loop 2 must replace the dead-loop-bound queue and
        drain rows — not spin forever and wedge loop 2."""
        # Loop 1: real worker binds the global queue to this loop.
        # asyncio.run() cancels the pending worker on exit — the same
        # teardown the anyio portal performs.
        async def _loop1():
            bg.start_worker()
            await bg.record_call(**_record_kwargs())
            await asyncio.sleep(0.05)  # let the worker run get() once

        asyncio.run(_loop1())
        assert bg._worker_task is not None and bg._worker_task.done()

        # Loop 2 runs in a daemon thread: if the worker wedges the
        # loop, run_until_complete never returns and the join times
        # out — a FAIL, not a hung suite.
        fake_db = _FakeDB()
        old_get_db = _dbmod.get_db
        _dbmod.get_db = lambda: fake_db
        result: dict = {}

        def _loop2():
            try:
                async def _run():
                    bg.start_worker()  # must spawn a NEW worker here
                    before = bg.dropped_count()
                    await bg.record_call(**_record_kwargs())
                    await asyncio.sleep(0.5)
                    result["dropped_delta"] = bg.dropped_count() - before
                    result["rows"] = list(fake_db._coll.rows)
                    result["worker_alive"] = bg.worker_alive()

                asyncio.run(_run())
                result["ok"] = True
            except Exception as e:  # noqa: BLE001 - reported via result
                result["error"] = repr(e)

        try:
            t = threading.Thread(target=_loop2, daemon=True)
            t.start()
            t.join(timeout=10)
            assert not t.is_alive(), (
                "loop 2 never finished — the drain worker wedged the "
                "event loop (pre-fix hang)"
            )
            assert result.get("ok"), result
            # Pre-fix the worker spun at ~380k dropped/sec.
            assert result["dropped_delta"] < 100, result
            assert result["rows"], "no row reached Mongo on loop 2"
            assert result["rows"][0]["user_id"] == "u1"
            assert result["worker_alive"]
        finally:
            _dbmod.get_db = old_get_db

    def test_ensure_queue_replaces_queue_bound_to_dead_loop(self):
        """Unit level: after loop 1 binds the queue, _ensure_queue()
        on loop 2 must return a DIFFERENT queue object (bound to
        loop 2), not the stale one."""
        async def _loop1():
            q = bg._ensure_queue()
            try:
                await asyncio.wait_for(q.get(), timeout=0.05)
            except asyncio.TimeoutError:
                pass  # get() was attempted — that binds the queue
            return q

        q1 = asyncio.run(_loop1())
        assert getattr(q1, "_loop", None) is not None

        seen: dict = {}

        async def _loop2():
            # A fresh queue is unbound until first use; exercise get()
            # so it binds to THIS loop (pre-fix this get() raised
            # RuntimeError — the queue was still loop 1's).
            q2 = bg._ensure_queue()
            try:
                await asyncio.wait_for(q2.get(), timeout=0.05)
            except asyncio.TimeoutError:
                pass
            seen["q"] = q2
            seen["loop"] = asyncio.get_running_loop()

        asyncio.run(_loop2())
        assert seen["q"] is not q1
        assert getattr(seen["q"], "_loop", None) is seen["loop"]
        assert getattr(seen["q"], "_loop", None) is not None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
