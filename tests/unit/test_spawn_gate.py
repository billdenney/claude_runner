"""Unit tests for :class:`runner.spawn_gate.SpawnGate`.

The gate counts the dispatch threads that have started a worker but not
yet recorded its pid. A stopping supervisor closes it: that waits, for at
most a bound, for the threads inside, and a daemon thread that reaches it
afterwards starts nothing. Once the supervisor's stop flag is set, it admits no
thread at all. ``test_dispatcher_spawn_gate`` checks where
``dispatch()`` enters and leaves it, and ``test_stop_waits_for_worker_start``
checks the supervisor's side.
"""

from __future__ import annotations

import math
import threading
import time

import pytest

from claude_task_runner.runner.spawn_gate import SpawnGate, StopRequested

# How long a test watches for something that must not happen.
_WATCH_S = 0.5


def test_close_with_nothing_starting_returns_at_once() -> None:
    gate = SpawnGate()
    started = time.monotonic()
    assert gate.close(5.0) == []
    assert time.monotonic() - started < 1.0


def test_close_waits_for_a_thread_inside_until_it_leaves() -> None:
    gate = SpawnGate()
    gate.enter("t1")
    timer = threading.Timer(0.3, gate.leave, args=("t1",))
    timer.start()
    started = time.monotonic()

    starting = gate.close(5.0)

    waited = time.monotonic() - started
    timer.join()
    assert starting == []
    assert 0.25 <= waited < 4.0


def test_close_returns_the_tasks_still_starting_when_the_bound_expires() -> None:
    gate = SpawnGate()
    gate.enter("t2")
    gate.enter("t1")
    started = time.monotonic()

    assert gate.close(0.2) == ["t1", "t2"]
    assert time.monotonic() - started >= 0.15


def test_a_task_entered_twice_counts_until_both_leave() -> None:
    gate = SpawnGate()
    gate.enter("t1")
    gate.enter("t1")
    gate.leave("t1")
    assert gate.close(0.0) == ["t1"]
    gate.leave("t1")
    assert gate.close(0.0) == []


def test_leave_without_enter_is_an_error() -> None:
    gate = SpawnGate()
    with pytest.raises(
        ValueError, match=r"^no dispatch thread is starting a worker for task 't1'$"
    ):
        gate.leave("t1")


def _enter_in_thread(gate: SpawnGate, task_id: str, *, daemon: bool) -> threading.Event:
    """Call ``gate.enter`` from a new thread; the event is set once it returns."""
    entered = threading.Event()

    def run() -> None:
        gate.enter(task_id)
        entered.set()

    threading.Thread(target=run, daemon=daemon, name=f"enter-{task_id}").start()
    return entered


def test_a_daemon_thread_reaching_a_closed_gate_never_gets_in() -> None:
    """With adoption on, dispatch threads are daemon threads. One that gets
    to the gate after the stop began waits there until the process exits,
    so it never starts its worker."""
    gate = SpawnGate()
    assert gate.close(0.0) == []

    entered = _enter_in_thread(gate, "late", daemon=True)

    assert not entered.wait(_WATCH_S)
    assert gate.close(0.0) == []


def test_a_non_daemon_thread_reaching_a_closed_gate_is_refused() -> None:
    """With adoption off, dispatch threads are non-daemon, and the
    interpreter joins them at exit; parking one would hang the exit, so it is
    refused and starts nothing."""
    gate = SpawnGate()
    assert gate.close(0.0) == []
    refused: list[BaseException] = []

    def run() -> None:
        try:
            gate.enter("late")
        except StopRequested as exc:
            refused.append(exc)

    thread = threading.Thread(target=run, daemon=False, name="enter-late")
    thread.start()
    thread.join(5.0)

    assert [str(e) for e in refused] == ["the supervisor is stopping; task late not started"]
    assert gate.close(0.0) == []


def test_once_the_stop_is_asked_for_the_gate_admits_nothing() -> None:
    """The supervisor's SIGTERM handler sets the flag ``stopping`` reads. From
    then on a dispatch thread already past selection is refused at the gate,
    whether or not the gate has closed yet, so it writes and starts nothing."""
    flag = {"stop": False}
    gate = SpawnGate(stopping=lambda: flag["stop"])
    assert not gate.stopping()
    gate.enter("before")

    flag["stop"] = True

    assert gate.stopping()
    with pytest.raises(
        StopRequested, match=r"^the supervisor is stopping; task after not started$"
    ):
        gate.enter("after")
    # The thread inside when the stop came is still waited for.
    assert gate.close(0.0) == ["before"]
    gate.leave("before")
    assert gate.close(0.0) == []


def test_a_closed_gate_says_it_is_stopping() -> None:
    gate = SpawnGate()
    assert not gate.stopping()
    gate.close(0.0)
    assert gate.stopping()


@pytest.mark.parametrize("timeout_s", [-1.0, math.nan, math.inf])
def test_close_rejects_a_timeout_that_is_not_a_finite_non_negative_number(
    timeout_s: float,
) -> None:
    """Rejected before anything changes: the gate stays open."""
    gate = SpawnGate()
    with pytest.raises(ValueError, match="timeout_s"):
        gate.close(timeout_s)

    entered = _enter_in_thread(gate, "t1", daemon=True)

    assert entered.wait(5.0)
    assert gate.close(0.0) == ["t1"]
    gate.leave("t1")


# -- claims: a forced request from its consume until its dispatch enters the gate --


def test_a_claim_is_refused_once_the_stop_is_asked_for() -> None:
    gate = SpawnGate(stopping=lambda: True)
    with pytest.raises(
        StopRequested, match=r"^the supervisor is stopping; task t1's request is left on file$"
    ):
        gate.claim("t1", lambda: None)
    assert gate.refile_claims() == []


def test_entering_the_gate_takes_the_claim_over() -> None:
    refiled: list[str] = []
    gate = SpawnGate()
    gate.claim("t1", lambda: refiled.append("t1"))
    gate.enter("t1")
    gate.leave("t1")
    assert gate.close(0.0) == []
    assert (gate.refile_claims(), refiled) == ([], [])


def test_close_waits_for_a_claim_until_it_is_released() -> None:
    gate = SpawnGate()
    gate.claim("t1", lambda: None)
    releaser = threading.Timer(0.2, gate.release_claim, args=("t1",))
    releaser.start()
    began = time.monotonic()
    assert gate.close(5.0) == []
    assert 0.1 < time.monotonic() - began < 4.0
    assert gate.refile_claims() == []


def test_a_claim_still_held_after_close_is_filed_again_by_refile_claims() -> None:
    refiled: list[str] = []
    gate = SpawnGate()
    gate.claim("t2", lambda: refiled.append("t2"))
    gate.claim("t1", lambda: refiled.append("t1"))
    assert gate.close(0.0) == []
    assert gate.refile_claims() == ["t1", "t2"]
    assert refiled == ["t1", "t2"]
    # Each is filed once.
    assert gate.refile_claims() == []


def test_releasing_a_claim_no_one_holds_is_a_no_op() -> None:
    gate = SpawnGate()
    gate.release_claim("t1")
    assert gate.close(0.0) == []


def test_a_daemon_thread_parked_at_the_closed_gate_hands_its_claim_to_refile_claims() -> None:
    """A forced dispatch was in its pre-dispatch hook when the stop came; it reaches
    the gate after close began. It parks for good, and its claim no longer holds
    close up: refile_claims files the request again."""
    refiled: list[str] = []
    flag = {"stop": False}
    gate = SpawnGate(stopping=lambda: flag["stop"])
    gate.claim("t1", lambda: refiled.append("t1"))
    flag["stop"] = True
    closed: list[float] = []

    def close() -> None:
        began = time.monotonic()
        gate.close(10.0)
        closed.append(time.monotonic() - began)

    closer = threading.Thread(target=close, daemon=True)
    closer.start()
    time.sleep(0.2)  # close is waiting for the claim
    _enter_in_thread(gate, "t1", daemon=True)
    closer.join(timeout=5)

    assert closed and closed[0] < 2.0
    assert gate.refile_claims() == ["t1"]
    assert refiled == ["t1"]


def test_the_stopping_supervisor_files_again_a_claim_still_held(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """supervisor.daemon._wait_for_worker_starts closes the gate and then files
    again, from its own thread, each forced request no thread settled."""
    import logging

    from claude_task_runner.supervisor import daemon as daemon_mod

    monkeypatch.setattr(daemon_mod, "WORKER_START_WAIT_S", 0.1)
    refiled: list[str] = []
    gate = SpawnGate()
    gate.claim("t1", lambda: refiled.append("t1"))

    with caplog.at_level(logging.INFO, logger="claude_task_runner.supervisor.daemon"):
        daemon_mod._wait_for_worker_starts(gate)

    assert refiled == ["t1"]
    assert [
        r.getMessage() for r in caplog.records if r.name == "claude_task_runner.supervisor.daemon"
    ] == [
        "supervisor exiting: 1 forced request(s) whose dispatch had not started are on file "
        "again for the next supervisor: ['t1']"
    ]
