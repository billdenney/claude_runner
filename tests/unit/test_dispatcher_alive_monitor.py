"""Tests for the dispatcher's background ``dispatcher_alive_at`` monitor.

The monitor thread writes ``dispatcher_alive_at`` on a fixed cadence
regardless of stream-json event arrival. This gives the supervisor's
per-tick reaper a second liveness signal so it can distinguish "agent
quiet, dispatcher alive" (HEALTHY) from "agent and dispatcher both
silent" (suspect zombie, fall through to filesystem verification).

These tests exercise :class:`_DispatcherAliveMonitor` directly with a
short interval and a real ``threading.Thread``, asserting on the
sequence of persist calls.
"""

from __future__ import annotations

import itertools
import threading
import time
from datetime import UTC, datetime

import pytest

from claude_task_runner.clock import FakeClock, RealClock
from claude_task_runner.runner.dispatcher import RECORD_TICK_LIMIT_S, _DispatcherAliveMonitor


def test_initial_write_happens_on_start() -> None:
    """``start()`` should fire the initial persist on the caller's
    thread BEFORE the background loop begins ticking — otherwise a
    very-fast dispatch could finish before the first wake-up and
    leave ``dispatcher_alive_at`` unset for the whole run."""
    persists: list[datetime] = []

    def persist(when: datetime) -> None:
        persists.append(when)

    monitor = _DispatcherAliveMonitor(
        persist_fn=persist,
        clock=RealClock(),
        # Long interval so the background loop's first wake-up doesn't
        # race the test's stop() — we want to observe only the initial
        # write.
        interval_s=60.0,
        task_id="t-alive-initial",
    )
    monitor.start()
    monitor.stop()

    assert len(persists) >= 1
    assert isinstance(persists[0], datetime)


def test_loop_persists_on_interval() -> None:
    """The background loop should call ``persist_fn`` once per
    ``interval_s``. Two ticks within ~0.4s prove the loop is awake."""
    persists: list[datetime] = []

    def persist(when: datetime) -> None:
        persists.append(when)

    monitor = _DispatcherAliveMonitor(
        persist_fn=persist,
        clock=RealClock(),
        interval_s=0.1,
        task_id="t-alive-loop",
    )
    monitor.start()
    # Initial write + ~3 loop ticks within ~0.35s.
    time.sleep(0.35)
    monitor.stop()

    # Initial + at least one loop tick.
    assert len(persists) >= 2
    # All values are advancing in time (the RealClock returns real
    # wall-clock so consecutive calls are strictly increasing).
    for earlier, later in itertools.pairwise(persists):
        assert later >= earlier


def test_stop_idempotent_and_joins_quickly() -> None:
    """Calling stop() before the first loop tick should still cleanly
    join the thread (initial write already happened on start)."""
    persists: list[datetime] = []

    def persist(when: datetime) -> None:
        persists.append(when)

    monitor = _DispatcherAliveMonitor(
        persist_fn=persist,
        clock=RealClock(),
        interval_s=60.0,
        task_id="t-stop-idempotent",
    )
    monitor.start()
    monitor.stop()
    # A second stop is a no-op (Event.set is idempotent; the thread
    # is already joined).
    monitor.stop()
    assert len(persists) >= 1


def test_stop_after_a_start_whose_thread_could_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``start()`` makes its first write, then raises when its thread cannot
    start; ``stop()`` then has no thread to join and returns."""
    persists: list[datetime] = []
    monitor = _DispatcherAliveMonitor(
        persist_fn=persists.append,
        clock=RealClock(),
        interval_s=60.0,
        task_id="t-alive-unstarted",
    )

    def _cannot_start() -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(monitor._thread, "start", _cannot_start)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        monitor.start()
    monitor.stop()

    assert len(persists) == 1


def test_persist_failure_does_not_crash_thread() -> None:
    """A raising persist function inside the loop must not take the
    monitor thread down — observability is best-effort. The loop
    keeps trying so a transient disk-full clears on the next tick."""
    counts = {"calls": 0, "raises": 0}

    def flaky_persist(_when: datetime) -> None:
        counts["calls"] += 1
        if counts["calls"] in (2, 3):  # raise on a couple of ticks
            counts["raises"] += 1
            raise OSError("transient disk full")

    monitor = _DispatcherAliveMonitor(
        persist_fn=flaky_persist,
        clock=RealClock(),
        interval_s=0.05,
        task_id="t-flaky",
    )
    monitor.start()
    time.sleep(0.3)
    monitor.stop()

    # The flaky tick raised, but the monitor kept running and recorded
    # several additional successful writes after the failure window.
    assert counts["raises"] >= 1
    assert counts["calls"] > counts["raises"]


def test_initial_persist_failure_does_not_block_start() -> None:
    """A raising initial persist must not prevent the loop from
    starting — the field will catch up on the first interval tick."""

    state = {"initial_called": False, "loop_calls": 0}

    def persist(_when: datetime) -> None:
        if not state["initial_called"]:
            state["initial_called"] = True
            raise OSError("first write failed")
        state["loop_calls"] += 1

    monitor = _DispatcherAliveMonitor(
        persist_fn=persist,
        clock=RealClock(),
        interval_s=0.05,
        task_id="t-initial-fail",
    )
    monitor.start()
    time.sleep(0.2)
    monitor.stop()

    assert state["initial_called"]
    assert state["loop_calls"] >= 1


def test_clock_is_consulted_per_write() -> None:
    """Each persist call should receive the clock's current value, not
    a cached one — proves the monitor reads ``clock.now()`` afresh."""

    class _StepClock:
        def __init__(self) -> None:
            self._n = 0

        def now(self) -> datetime:
            self._n += 1
            # Deterministic UTC timestamps stepping forward by one
            # second per call.
            return datetime(2026, 6, 13, 12, self._n // 60, self._n % 60, tzinfo=UTC)

        def monotonic(self) -> float:
            return float(self._n)

    persists: list[datetime] = []

    def persist(when: datetime) -> None:
        persists.append(when)

    monitor = _DispatcherAliveMonitor(
        persist_fn=persist,
        clock=_StepClock(),
        interval_s=0.05,
        task_id="t-step",
    )
    monitor.start()
    time.sleep(0.2)
    monitor.stop()

    # Each call advanced the step clock, so consecutive timestamps
    # differ by 1s.
    assert len(persists) >= 2
    deltas = [(later - earlier).total_seconds() for earlier, later in itertools.pairwise(persists)]
    # All deltas are positive integers (1s each).
    assert all(d >= 1.0 for d in deltas)


def _unstarted(persists: list[datetime]) -> _DispatcherAliveMonitor:
    """A monitor whose thread is never started: the test runs its ticks."""
    return _DispatcherAliveMonitor(
        persist_fn=persists.append, clock=RealClock(), interval_s=60.0, task_id="t-final"
    )


def test_the_final_write_runs_with_no_tick_during_or_after_it() -> None:
    """A tick that read the state before the final write and wrote after it
    would put the task back to ``running``: ticks wait for the write, and
    none follows it."""
    persists: list[datetime] = []
    monitor = _unstarted(persists)
    assert monitor._tick() is True
    held: list[bool] = []

    def write() -> str:
        held.append(monitor._write_lock.locked())
        return "recorded"

    assert monitor.record_final(write) == "recorded"
    assert held == [True]
    assert monitor._tick() is False
    assert len(persists) == 1


def test_a_final_write_that_raises_still_stops_the_ticks() -> None:
    persists: list[datetime] = []
    monitor = _unstarted(persists)

    def write() -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        monitor.record_final(write)
    assert monitor._tick() is False
    assert not monitor._write_lock.locked()
    assert persists == []


def test_the_thread_ends_at_the_final_write() -> None:
    monitor = _DispatcherAliveMonitor(
        persist_fn=lambda _when: None, clock=RealClock(), interval_s=60.0, task_id="t-ends"
    )
    monitor.start()
    monitor.record_final(lambda: None)
    assert not monitor._thread.is_alive()


def test_after_the_worker_exits_the_ticks_last_the_record_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A dispatch that never records its run stops looking alive
    RECORD_TICK_LIMIT_S after its worker's exit, with a WARNING."""
    clock = FakeClock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
    persists: list[datetime] = []
    monitor = _DispatcherAliveMonitor(
        persist_fn=persists.append, clock=clock, interval_s=60.0, task_id="t-limit"
    )
    clock.advance(3600)
    assert monitor._tick() is True  # no limit while the worker runs
    monitor.worker_exited()
    clock.advance(RECORD_TICK_LIMIT_S)
    monitor.worker_exited()  # the first exit is the one counted from
    assert monitor._tick() is True
    clock.advance(1)
    with caplog.at_level("WARNING", logger="claude_task_runner.runner.dispatcher"):
        assert monitor._tick() is False
    assert monitor._tick() is False
    assert len(persists) == 2
    assert [r.getMessage() for r in caplog.records] == [
        "task t-limit: its worker exited at 2026-12-14T13:00:00+00:00 and its run is still "
        "not recorded after 1800s; the dispatcher-alive tick stops, so the silent-orphan "
        "reaper can park the task"
    ]


class _HungTickLock:
    """The monitor's lock as a tick stuck in its persist holds it: never
    granted. It records the timeout each acquire asks for; an acquire with
    no timeout, or a ``with``, blocks until the test lets it go."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.released = threading.Event()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.timeouts.append(timeout)
        if timeout < 0:
            self.released.wait()
        return False

    def release(self) -> None:
        raise AssertionError("released a lock that was never acquired")

    def locked(self) -> bool:
        return True

    def __enter__(self) -> bool:
        self.released.wait()
        return False

    def __exit__(self, *exc: object) -> None:
        return None


def test_a_tick_that_hangs_holds_the_final_write_up_for_one_interval_and_a_second(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A persist that never returns would otherwise leave the run
    unrecorded: the final write asks for the lock for exactly one interval
    and a second, as ``stop`` waits for the thread, then writes without it,
    with a WARNING."""
    monitor = _DispatcherAliveMonitor(
        persist_fn=lambda _when: None, clock=RealClock(), interval_s=0.25, task_id="t-hang"
    )
    hung = _HungTickLock()
    monitor._write_lock = hung  # type: ignore[assignment]
    got: list[str] = []
    final = threading.Thread(
        target=lambda: got.append(monitor.record_final(lambda: "recorded")), daemon=True
    )
    try:
        with caplog.at_level("WARNING", logger="claude_task_runner.runner.dispatcher"):
            final.start()
            final.join(10.0)
        assert not final.is_alive(), "the final write waited on the hung tick without limit"
    finally:
        hung.released.set()
    assert got == ["recorded"]
    assert hung.timeouts == [1.25]
    assert monitor._stop_event.is_set()
    assert [r.getMessage() for r in caplog.records] == [
        "task t-hang: a dispatcher-alive write has not finished after 1s; "
        "recording the run without waiting for it"
    ]
