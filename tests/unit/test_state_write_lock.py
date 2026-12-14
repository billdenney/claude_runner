"""The state file's lock between the dispatch's writes and the reaper's.

Both read the state, decide, and write. Without a lock shared between them,
one's write could land between the other's read and write and be
overwritten: a finished run's record under a reaper's park, or a reaper's
park under a monitor tick's ``running``. ``queue.store.state_write_lock``
is held around each read-and-write. The race tests hold the first writer
inside its read, run the second in a thread, and check that the second
waits for the first, then that the record on disk is the one the precedence
rules choose. A broken lock lets the second write go through at once.
"""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.schema import TaskCapsSettings
from claude_task_runner.filelock import flock_exclusive
from claude_task_runner.queue import store
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    iter_state_files,
    list_state_files,
    load_state,
    queue_runtime_dir,
    state_lock_path,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import (
    WorkerProbe,
    _write_running,
    _write_unless_finalized,
)
from claude_task_runner.supervisor import reconcile_silent
from claude_task_runner.supervisor.reconcile_silent import (
    _demote_if_still_running,
    reap_silent_orphans_tick,
)

_PID = 4242
_AT = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_BLOCKED_S = 0.5
"""How long the second writer is given to get past a lock it must wait for."""


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    queue_dir = tmp_path / "q"
    queue_dir.mkdir()
    queue_runtime_dir(queue_dir)
    return state_path_for(queue_dir, "t-lock")


@pytest.fixture
def short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "STATE_LOCK_WAIT_S", 0.05)


def _running() -> TaskState:
    return TaskState(
        task_id="t-lock",
        status="running",
        attempts=1,
        last_started_at=_AT,
        pid=_PID,
        log_path="/q/logs/t-lock/attempt-1.stream.jsonl",
    )


def _park(state: TaskState) -> TaskState:
    """The per-tick reaper's silent park of a task whose worker is gone."""
    return state.model_copy(
        update={
            "status": "possibly_hung",
            "stop_reason": "silent_steady_state",
            "error": f"silent_steady_state: no sign of life; its worker pid={_PID} is gone",
            "pid": None,
            "log_path": None,
        }
    )


def _record(state: TaskState) -> TaskState:
    return state.model_copy(
        update={"status": "completed", "stop_reason": "end_turn", "pid": None, "log_path": None}
    )


def test_a_record_cannot_land_between_the_reapers_recheck_and_its_park(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reaper rechecks ``running`` and parks. A record of the run that
    came in between would be overwritten by the park, and the run lost.
    With the lock the record waits, and then replaces the park of its own
    attempt."""
    state = _running()
    write_state_atomic(state, state_path)
    record = _record(state)
    recorded: list[tuple[TaskState, bool]] = []
    waited: list[bool] = []

    real_load = reconcile_silent.load_state  # type: ignore[attr-defined]
    threads: list[threading.Thread] = []

    def load_and_race(path: Path) -> TaskState:
        current = real_load(path)
        thread = threading.Thread(
            target=lambda: recorded.append(
                _write_unless_finalized(record, state_path, worker_pid=_PID)
            )
        )
        threads.append(thread)
        thread.start()
        thread.join(_BLOCKED_S)
        waited.append(thread.is_alive())
        return current

    monkeypatch.setattr(reconcile_silent, "load_state", load_and_race)

    assert _demote_if_still_running(state_path, _park(state), require_recheck=True) == "demoted"
    threads[0].join()

    assert waited == [True], "the record was written inside the reaper's recheck and write"
    assert recorded == [(record, True)]
    assert load_state(state_path) == record


def test_the_reapers_park_cannot_land_between_a_ticks_recheck_and_its_write(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A monitor tick rechecks ``running`` and writes the running state. A
    park that came in between would be overwritten by ``running``. With the
    lock the park waits, and then finds the task still running and parks
    it."""
    state = _running()
    write_state_atomic(state, state_path)
    parked = _park(state)
    outcomes: list[str] = []
    waited: list[bool] = []

    real_load = dispatcher_mod.load_state  # type: ignore[attr-defined]
    threads: list[threading.Thread] = []

    def load_and_race(path: Path) -> TaskState:
        current = real_load(path)
        thread = threading.Thread(
            target=lambda: outcomes.append(
                _demote_if_still_running(state_path, parked, require_recheck=True)
            )
        )
        threads.append(thread)
        thread.start()
        thread.join(_BLOCKED_S)
        waited.append(thread.is_alive())
        return current

    monkeypatch.setattr(dispatcher_mod, "load_state", load_and_race)

    ticked = _write_running(state, state_path, {"dispatcher_alive_at": _AT})
    threads[0].join()

    assert waited == [True], "the park was written inside the tick's recheck and write"
    assert ticked == state.model_copy(update={"dispatcher_alive_at": _AT})
    assert outcomes == ["demoted"]
    assert load_state(state_path) == parked


def _held_elsewhere(state_path: Path) -> AbstractContextManager[None]:
    """Another writer's hold on the lock: a separate open file, so it
    excludes this thread too."""
    return flock_exclusive(state_lock_path(state_path), 1.0)


@pytest.mark.usefixtures("short_wait")
def test_a_record_that_cannot_have_the_lock_is_written_with_an_error(
    state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The run's record is never dropped for want of the lock."""
    state = _running()
    write_state_atomic(state, state_path)
    record = _record(state)

    with _held_elsewhere(state_path), caplog.at_level(logging.WARNING):
        assert _write_unless_finalized(record, state_path, worker_pid=_PID) == (record, True)

    assert load_state(state_path) == record
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "ERROR",
            f"task t-lock: could not lock its state ({state_lock_path(state_path)} still "
            "held after 0.05s); recording the run without the lock",
        )
    ]


@pytest.mark.usefixtures("short_wait")
def test_a_running_write_that_cannot_have_the_lock_is_skipped(
    state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A tick is written again at the next interval; one that waited past
    the lock could write ``running`` over a park."""
    state = _running()
    write_state_atomic(state, state_path)

    with _held_elsewhere(state_path), caplog.at_level(logging.WARNING):
        assert _write_running(state, state_path, {"dispatcher_alive_at": _AT}) == state

    assert load_state(state_path) == state
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "WARNING",
            f"task t-lock: could not lock its state ({state_lock_path(state_path)} still "
            "held after 0.05s); skipping this write",
        )
    ]


@pytest.mark.usefixtures("short_wait")
def test_the_per_tick_reaper_without_the_lock_parks_nothing_this_pass(
    state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state = _running()
    write_state_atomic(state, state_path)

    with _held_elsewhere(state_path), caplog.at_level(logging.WARNING):
        outcome = _demote_if_still_running(state_path, _park(state), require_recheck=True)

    assert outcome == "lock_failed"
    assert load_state(state_path) == state
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "ERROR",
            f"silent-orphan reaper: could not lock the state of t-lock "
            f"({state_lock_path(state_path)} still held after 0.05s); skipping this pass",
        )
    ]


@pytest.mark.usefixtures("short_wait")
def test_the_startup_reaper_without_the_lock_writes_with_an_error(
    state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The startup pass runs once: a park it skipped would not come again."""
    state = _running()
    write_state_atomic(state, state_path)

    with _held_elsewhere(state_path), caplog.at_level(logging.WARNING):
        outcome = _demote_if_still_running(state_path, _park(state), require_recheck=False)

    assert outcome == "demoted"
    assert load_state(state_path) == _park(state)
    assert [r.levelname for r in caplog.records] == ["ERROR"]
    assert caplog.records[0].getMessage().endswith("writing without the lock")


def test_a_lock_file_is_never_listed_as_a_state_file(state_path: Path) -> None:
    write_state_atomic(_running(), state_path)
    with store.state_write_lock(state_path):
        pass
    queue_dir = state_path.parents[2]

    assert state_lock_path(state_path).exists()
    assert list(list_state_files(queue_dir)) == [state_path]
    assert list(iter_state_files(queue_dir)) == [state_path]


def _reaper_queue(tmp_path: Path, task_id: str, **fields: Any) -> tuple[Path, TaskState]:
    queue_dir = tmp_path / "rq"
    queue_dir.mkdir()
    queue_runtime_dir(queue_dir)
    todo_dir(queue_dir)
    write_task_atomic(
        Task(id=task_id, title=task_id, prompt="p"), task_path_for(queue_dir, task_id)
    )
    state = TaskState(task_id=task_id, status="running", attempts=1, pid=_PID, **fields)
    write_state_atomic(state, state_path_for(queue_dir, task_id))
    return queue_dir, state


def _reaper_caps(*, kill: float = 0.0) -> TaskCapsSettings:
    return TaskCapsSettings(
        max_tokens_per_task=0,
        max_duration_s_per_task=0,
        heartbeat_silence_alert_s=300,
        heartbeat_silence_kill_s=kill,
        stuck_sleep_loop_kill_threshold_s=600,
        bash_poll_antipattern_kill=True,
    )


def _kills(pids: list[int]) -> Callable[[int], bool]:
    def terminate(pid: int) -> bool:
        pids.append(pid)
        return True

    return terminate


@pytest.mark.usefixtures("short_wait")
def test_a_kill_whose_record_cannot_have_the_lock_reports_nothing(tmp_path: Path) -> None:
    """The worker is signalled before the lock is taken; without the lock
    the pass records nothing and reports no reap, the task stays running,
    and the dispatch that owns the worker records its end."""
    queue_dir, state = _reaper_queue(
        tmp_path,
        "t-kill-lock",
        last_started_at=_AT - timedelta(seconds=3600),
        last_heartbeat_at=_AT - timedelta(seconds=1000),
    )
    killed: list[int] = []
    path = state_path_for(queue_dir, "t-kill-lock")

    with _held_elsewhere(path):
        results = reap_silent_orphans_tick(
            queue_dir,
            {"t-kill-lock"},
            settings=_reaper_caps(kill=900),
            clock=FakeClock(_AT),
            fs_mtime_fn=lambda _p, _n: None,
            terminate_fn=_kills(killed),
            worker_probe_fn=lambda _s: WorkerProbe.ALIVE,
        )

    assert killed == [_PID]
    assert results == []
    assert load_state(path) == state


@pytest.mark.usefixtures("short_wait")
def test_a_stuck_loop_kill_whose_record_cannot_have_the_lock_reports_nothing(
    tmp_path: Path,
) -> None:
    queue_dir, state = _reaper_queue(
        tmp_path,
        "t-loop-lock",
        last_started_at=_AT - timedelta(seconds=3600),
        last_heartbeat_at=_AT - timedelta(seconds=1000),
        dispatcher_alive_at=_AT - timedelta(seconds=10),
    )
    killed: list[int] = []
    path = state_path_for(queue_dir, "t-loop-lock")

    with _held_elsewhere(path):
        results = reap_silent_orphans_tick(
            queue_dir,
            {"t-loop-lock"},
            settings=_reaper_caps(),
            clock=FakeClock(_AT),
            stuck_loop_detect_fn=lambda _pid: (99999, "bash -c while true; do sleep 5; done"),
            terminate_fn=_kills(killed),
            worker_probe_fn=lambda _s: WorkerProbe.ALIVE,
        )

    assert killed == [_PID]
    assert results == []
    assert load_state(path) == state


@pytest.mark.usefixtures("short_wait")
def test_a_silent_park_that_cannot_have_the_lock_waits_for_the_next_pass(
    tmp_path: Path,
) -> None:
    queue_dir, state = _reaper_queue(
        tmp_path,
        "t-park-lock",
        last_started_at=_AT - timedelta(seconds=3600),
        last_heartbeat_at=_AT - timedelta(seconds=1000),
    )
    path = state_path_for(queue_dir, "t-park-lock")
    reap = functools.partial(
        reap_silent_orphans_tick,
        queue_dir,
        {"t-park-lock"},
        settings=_reaper_caps(),
        clock=FakeClock(_AT),
        fs_mtime_fn=lambda _p, _n: None,
        terminate_fn=_kills([]),
        worker_probe_fn=lambda _s: WorkerProbe.DEAD,
    )

    with _held_elsewhere(path):
        assert reap() == []
    assert load_state(path) == state

    assert [r.task_id for r in reap()] == ["t-park-lock"]
    assert load_state(path).stop_reason == "silent_steady_state"
