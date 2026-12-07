"""
Regression iter414 (2026-12-07) — brain_gateway's process-global
asyncio.Queue bound itself to the first event loop that waited on it,
and the drain worker spun the loop dead on the second loop.

Mechanism: services/brain_gateway.py keeps one module-global
asyncio.Queue (_write_queue) plus one drain task (_drain_forever).
Queue.get() on an empty queue binds the queue to that loop. A process
that runs many loops — every TestClient spins up a fresh portal loop,
every asyncio.run() a fresh loop — therefore left the queue bound to
a dead loop. On the next loop, record_call() restarted the worker
(_restart_worker_if_dead), and the worker's queue.get() raised
"bound to a different event loop" synchronously on every iteration;
_drain_forever's outer net caught it and retried immediately, a tight
synchronous spin that never yielded, so the event loop starved: the
ASGI request never completed, the TestClient portal never closed,
the main thread parked in the portal join forever, and pytest
--timeout never fired (main thread blocked in a C futex join).

Observed: tests/test_phase2c_chat_router_wave3.py::
TestSmallRemainingBranches::test_draft_support_email_created_at_conversion_crash_falls_back_to_unknown
hung (>90 s, killed) when run after
test_draft_support_email_projects_fetch_crash_swallowed — the first
draft_support_email call creates the queue + worker on its portal
loop; the second test's portal loop then deadlocked. Each test
passed alone. The draft endpoint is the first wave3 caller of
record_wrap (routers/chat/misc.py:891).

Fix (services/brain_gateway.py): _ensure_queue() drops a queue bound
to a different running loop and starts a fresh one on this loop
(queued rows are best-effort and counted as dropped); _drain_forever
sleeps 0.1 s after a swallowed failure so a synchronous raise can
never spin the loop dead again.
"""
from __future__ import annotations

import asyncio
import threading


def test_regression_iter414_brain_gateway_queue_survives_loop_change():
    from services import brain_gateway

    # Isolate from whatever loop earlier tests bound the globals to.
    brain_gateway._write_queue = None
    brain_gateway._worker_task = None

    async def _record():
        return await brain_gateway.record_call(
            user_id="u_iter414",
            project_id=None,
            task_type="t",
            model="m",
            latency_ms=1.0,
        )

    # Loop 1: creates the queue + drain worker, bound to loop 1.
    assert asyncio.run(_record()) is not None

    # Loop 2 in a daemon thread with a hard join timeout: if the bug
    # regresses, the worker spin starves loop 2 and this fails in
    # ~10 s instead of hanging the suite forever.
    result: dict = {}

    def _run_loop2():
        result["call_id"] = asyncio.run(_record())

    thread = threading.Thread(target=_run_loop2, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), (
        "record_call hung on a second event loop — "
        "brain_gateway queue still bound to a dead loop"
    )
    assert result.get("call_id") is not None
