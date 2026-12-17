"""Every write of a task's state takes the state file's lock.

``queue.store.state_write_lock`` keeps one writer's read and write whole:
no other writer's write lands between them and is then overwritten. It
excludes only writers that take it, so each one must. For each writer
these tests check that its read and its write both run with the lock held
(a probe asks for the lock with no wait and must be refused), and what it
does when the lock is held by someone else: the selector's bookkeeping
skips the write until a later tick, the startup reconciliation and the
dispatch's own records write all the same with an ERROR, the corrupt-state
quarantine keeps the file for the next scan, and a queue command exits 2
having changed nothing. The selector's writes are also made only while the
state on disk is still the one they were decided from.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_defaults, resolve_accounts
from claude_task_runner.config.schema import HookSettings, Settings, TaskCapsSettings
from claude_task_runner.filelock import LockTimeout, flock_exclusive
from claude_task_runner.queue import store
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_lock_path,
    state_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import hooks as hooks_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.holds import input_hold, released, review_hold
from claude_task_runner.runner.hooks import HookResult
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.supervisor import reconcile as reconcile_mod
from claude_task_runner.supervisor import reconcile_corrupt as corrupt_mod
from claude_task_runner.supervisor.states import AccountState, SupervisorSnapshot, SupervisorState

from ._concurrency_fixtures import invoke_cli
from ._fake_backend import RecordingBackend

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_T = "t-lock"
SHIM = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


@pytest.fixture
def sp(queue_dir: Path) -> Path:
    return state_path_for(queue_dir, _T)


@pytest.fixture
def held_elsewhere(sp: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The lock held by another writer for the whole test, and waited for
    briefly. ``flock`` belongs to the open file, so this holder excludes the
    code under test as another process would."""
    monkeypatch.setattr(store, "STATE_LOCK_WAIT_S", 0.05)
    with store.state_write_lock(sp):
        yield


def _lock_held(sp: Path) -> bool:
    """Whether someone holds ``sp``'s lock: a request with no wait is refused."""
    try:
        with flock_exclusive(state_lock_path(sp), 0.0):
            return False
    except LockTimeout:
        return True


def _spy(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, sp: Path, *names: str
) -> list[tuple[str, bool]]:
    """Record, for each call of ``module``'s ``names`` on ``sp``, whether the
    lock was held at that moment. A spy that lost the lock leaves ``False``.
    ``load_state`` is watched in :mod:`queue.store` too, where the writers'
    shared recheck (``store.recheck_state``) calls it."""
    seen: list[tuple[str, bool]] = []
    for name in names:
        homes = [module, store] if name == "load_state" and module is not store else [module]
        for home in homes:
            real: Callable[..., Any] = getattr(home, name)

            def spy(*args: Any, _name: str = name, _real: Callable[..., Any] = real) -> Any:
                if sp in args:
                    seen.append((_name, _lock_held(sp)))
                return _real(*args)

            monkeypatch.setattr(home, name, spy)
    return seen


def _write(sp: Path, state: TaskState) -> TaskState:
    write_state_atomic(state, sp)
    return state


def _messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


# ---------------------------------------------------------------------------
# The selector's writes (runner.orchestrator)
# ---------------------------------------------------------------------------


def _with_session() -> TaskState:
    return TaskState(
        task_id=_T,
        status="failed",
        session_id="sess-1",
        session_account="a",
        resume_attempts=2,
        last_finished_at=NOW - timedelta(days=1),
    )


def test_clearing_an_expired_session_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(sp, _with_session())
    seen = _spy(monkeypatch, orch_mod, sp, "load_state", "write_state_atomic")
    assert orch_mod._clear_session_for_fresh_dispatch(queue_dir, _T) is True
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp).session_id is None


def test_an_expired_session_is_not_cleared_without_the_lock(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    before = _write(sp, _with_session())
    with caplog.at_level(logging.WARNING):
        assert orch_mod._clear_session_for_fresh_dispatch(queue_dir, _T) is False
    assert load_state(sp) == before
    (line,) = _messages(caplog, logging.WARNING)
    assert line.startswith(f"task {_T}: could not lock its state (")
    assert line.endswith("); its expired session is cleared on a later tick")


def test_an_expired_session_that_cannot_be_written_is_logged(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A state that cannot be written keeps the task on its session's
    account every tick; the WARNING is what says why."""
    before = _write(sp, _with_session())

    def refuse(_state: TaskState, _path: Path) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(orch_mod, "write_state_atomic", refuse)
    with caplog.at_level(logging.WARNING):
        assert orch_mod._clear_session_for_fresh_dispatch(queue_dir, _T) is False
    assert load_state(sp) == before
    assert _messages(caplog, logging.WARNING) == [
        f"task {_T}: could not clear its expired session ([Errno 13] Permission denied); "
        "it stays on its session's account"
    ]


def _two_accounts(tmp_path: Path) -> Settings:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    data = load_defaults()
    data["accounts"] = [
        {"name": "a", "config_dir": str(tmp_path / "a")},
        {"name": "b", "config_dir": str(tmp_path / "b")},
    ]
    return Settings.model_validate(data)


def _route(queue_dir: Path, settings: Settings) -> str | None:
    """Where the task goes with its session's host, ``a``, paused."""
    states = {
        name: AccountState(state=SupervisorState.DISPATCHING, since=NOW, paused=name == "a")
        for name in ("a", "b")
    }
    return orch_mod._route(
        Task(id=_T, title="t", prompt="p"),
        queue_dir=queue_dir,
        settings=settings,
        accounts_by_name={a.name: a for a in resolve_accounts(settings).accounts},
        account_states=states,
        in_flight=[],
        broken=None,
        now=NOW,
        read_only=False,
    ).account


def test_a_session_past_its_ttl_is_cleared_and_the_task_goes_to_another_account(
    queue_dir: Path, sp: Path, tmp_path: Path
) -> None:
    _write(sp, _with_session())
    assert _route(queue_dir, _two_accounts(tmp_path)) == "b"
    assert load_state(sp).session_id is None


def test_a_session_that_cannot_be_cleared_keeps_the_task_off_another_account(
    queue_dir: Path, sp: Path, tmp_path: Path, held_elsewhere: None
) -> None:
    """Dispatched elsewhere with the session still on record, the task would
    resume a session that lives under the other account's config."""
    before = _write(sp, _with_session())
    assert _route(queue_dir, _two_accounts(tmp_path)) is None
    assert load_state(sp) == before


def _pending() -> TaskState:
    return TaskState(task_id=_T, status="pending", attempts=1)


def _operator_park() -> TaskState:
    return TaskState(task_id=_T, status="deferred", deferred_reason="operator: wait", attempts=1)


def test_a_gates_park_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _write(sp, _pending())
    seen = _spy(monkeypatch, orch_mod, sp, "load_state", "write_state_atomic")
    orch_mod._park_deferred(queue_dir, _T, state, "invalid effort: x")
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp).deferred_reason == "invalid effort: x"


def test_a_gates_park_of_a_task_with_no_state_is_written(queue_dir: Path, sp: Path) -> None:
    orch_mod._park_deferred(queue_dir, _T, None, "invalid effort: x")
    assert load_state(sp) == TaskState(
        task_id=_T, status="deferred", deferred_reason="invalid effort: x"
    )


def test_a_gates_park_is_not_written_without_the_lock(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    state = _write(sp, _pending())
    with caplog.at_level(logging.WARNING):
        orch_mod._park_deferred(queue_dir, _T, state, "invalid effort: x")
    assert load_state(sp) == state
    (line,) = _messages(caplog, logging.WARNING)
    assert line.endswith("); its park is not written this tick")


def test_a_gates_park_leaves_a_state_written_since_it_was_read(
    queue_dir: Path, sp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    seen = _pending()
    operator = _write(sp, _operator_park())
    with caplog.at_level(logging.INFO):
        orch_mod._park_deferred(queue_dir, _T, seen, "invalid effort: x")
    assert load_state(sp) == operator
    assert (
        f"task {_T}: its state changed since it was read; its park is not written, and the "
        "state is left as it is now" in _messages(caplog, logging.INFO)
    )


def _gate_park() -> TaskState:
    return TaskState(task_id=_T, status="deferred", deferred_reason="invalid effort: x", attempts=1)


def _is_gate_reason(reason: str | None) -> bool:
    return reason == "invalid effort: x"


def test_an_unpark_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _write(sp, _gate_park())
    seen = _spy(monkeypatch, orch_mod, sp, "load_state", "write_state_atomic")
    got = orch_mod._unpark(queue_dir, _T, state, _is_gate_reason)
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert got == load_state(sp) == _pending()


def test_an_unpark_without_the_lock_writes_nothing_and_returns_the_state_on_disk(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    state = _write(sp, _gate_park())
    with caplog.at_level(logging.WARNING):
        got = orch_mod._unpark(queue_dir, _T, state, _is_gate_reason)
    assert got == load_state(sp) == state
    (line,) = _messages(caplog, logging.WARNING)
    assert line.endswith("); its un-park is not written this tick")


def test_a_park_after_an_unpark_whose_write_failed_is_checked_against_the_disk(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The next gate's park is decided from what the un-park returned. Had
    it returned the un-parked state that was never written, the park would
    find the disk changed and be dropped, with an INFO line that says so
    wrongly."""
    state = _write(sp, _gate_park())
    real_write = orch_mod.write_state_atomic  # type: ignore[attr-defined]
    calls: list[int] = []

    def fail_first(new: TaskState, path: Path) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        real_write(new, path)

    monkeypatch.setattr(orch_mod, "write_state_atomic", fail_first)
    with caplog.at_level(logging.INFO):
        got = orch_mod._unpark(queue_dir, _T, state, _is_gate_reason)
        orch_mod._park_deferred(queue_dir, _T, got, "missing dependency: x")
    assert got == state
    assert load_state(sp).deferred_reason == "missing dependency: x"
    assert not [m for m in _messages(caplog, logging.INFO) if "changed since it was read" in m]


def test_an_unpark_returns_and_keeps_a_state_written_since_it_was_read(
    queue_dir: Path, sp: Path
) -> None:
    seen = _gate_park()
    operator = _write(sp, _operator_park())
    assert orch_mod._unpark(queue_dir, _T, seen, _is_gate_reason) == operator
    assert load_state(sp) == operator


def _input_held() -> TaskState:
    hold = input_hold(("/q/in.pdf",), "awaits the paper", NOW)
    return TaskState(task_id=_T, status="deferred", hold=hold, deferred_reason="input hold: x")


def test_a_hold_refresh_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _write(sp, _input_held())
    refreshed = input_hold(("/q/in.pdf",), "awaits the paper", NOW + timedelta(hours=1))
    seen = _spy(monkeypatch, orch_mod, sp, "load_state", "write_state_atomic")
    orch_mod._write_hold_refresh(queue_dir, state, refreshed)
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp).hold == refreshed


def test_a_hold_refresh_is_not_written_without_the_lock(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    state = _write(sp, _input_held())
    refreshed = input_hold(("/q/in.pdf",), "awaits the paper", NOW + timedelta(hours=1))
    with caplog.at_level(logging.WARNING):
        orch_mod._write_hold_refresh(queue_dir, state, refreshed)
    assert load_state(sp) == state
    (line,) = _messages(caplog, logging.WARNING)
    assert line.endswith("); its input hold is not refreshed this tick")


def test_an_input_hold_release_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _write(sp, _input_held())
    seen = _spy(monkeypatch, orch_mod, sp, "load_state", "write_state_atomic")
    got = orch_mod._release_input_hold(queue_dir, state, ["/q/in.pdf appeared"])
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert got == load_state(sp) == released(state)


def test_an_input_hold_stays_without_the_lock_until_a_later_tick(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    state = _write(sp, _input_held())
    with caplog.at_level(logging.WARNING):
        got = orch_mod._release_input_hold(queue_dir, state, ["/q/in.pdf appeared"])
    assert got == state
    assert load_state(sp) == state
    (line,) = _messages(caplog, logging.WARNING)
    assert line.endswith("); its input hold is released on a later tick")


def _live() -> TaskState:
    return TaskState(
        task_id=_T,
        status="failed",
        attempts=1,
        last_started_at=NOW,
        pid=4242,
        log_path="/q/logs/t-lock/attempt-1.stream.jsonl",
    )


def test_a_live_worker_park_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _write(sp, _live())
    parks: list[str] = []
    seen = _spy(monkeypatch, orch_mod, sp, "load_state", "write_state_atomic")
    orch_mod._park_live_worker(queue_dir, state, state, "why", lambda _p, why: parks.append(why))
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp) == dispatcher_mod.park_live_worker(state, why="why")
    assert parks == ["why"]


@pytest.mark.parametrize("cause", ["lock_held", "changed"])
def test_a_live_worker_park_not_written_is_not_reported(
    queue_dir: Path,
    sp: Path,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    """The task is still not dispatched (the caller returns either way); the
    park is neither written nor reported, and the next tick looks again."""
    seen = _live()
    on_disk = _write(sp, seen if cause == "lock_held" else _operator_park())
    parks: list[str] = []
    if cause == "lock_held":
        monkeypatch.setattr(store, "STATE_LOCK_WAIT_S", 0.05)
        holder: AbstractContextManager[None] = store.state_write_lock(sp)
    else:
        holder = _no_lock()
    with holder:
        orch_mod._park_live_worker(queue_dir, seen, seen, "why", lambda _p, why: parks.append(why))
    assert load_state(sp) == on_disk
    assert parks == []


class _no_lock(AbstractContextManager[None]):
    def __exit__(self, *exc: object) -> None:
        return None


# ---------------------------------------------------------------------------
# Startup reconciliation (supervisor.reconcile)
# ---------------------------------------------------------------------------


_SNAPSHOT = SupervisorSnapshot(state=SupervisorState.IDLE, since=NOW)


def _orphan() -> TaskState:
    return TaskState(task_id=_T, status="running", attempts=1, last_started_at=NOW)


def test_reconciling_an_orphan_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(sp, _orphan())
    seen = _spy(monkeypatch, reconcile_mod, sp, "load_state", "write_state_atomic")
    _, demoted, parked = reconcile_mod.reconcile_orphans(queue_dir, _SNAPSHOT)
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert (demoted, parked) == ([_T], [])
    assert load_state(sp).status == "failed"


def test_an_orphan_is_reconciled_without_the_lock_with_an_error(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    """It runs once, before any dispatch: an orphan left ``running`` would
    hold its task until the silent-orphan reaper parked it."""
    _write(sp, _orphan())
    with caplog.at_level(logging.ERROR):
        _, demoted, _ = reconcile_mod.reconcile_orphans(queue_dir, _SNAPSHOT)
    assert demoted == [_T]
    assert load_state(sp).status == "failed"
    (line,) = _messages(caplog, logging.ERROR)
    assert line.startswith(f"reconcile_orphans: could not lock {sp} (")
    assert line.endswith("); reconciling it without the lock")


# ---------------------------------------------------------------------------
# The corrupt-state quarantine (supervisor.reconcile_corrupt)
# ---------------------------------------------------------------------------

_CORRUPT = f"task_id: {_T}\nstatus: completed\nruns:\n- [unterminated\n  ]: {{\n"


@pytest.fixture(autouse=True)
def _forget_stuck_files() -> Iterator[None]:
    corrupt_mod._STUCK_LOGGED.clear()
    yield
    corrupt_mod._STUCK_LOGGED.clear()


def test_a_corrupt_state_is_read_again_and_rebuilt_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sp.write_text(_CORRUPT)
    seen = _spy(monkeypatch, corrupt_mod, sp, "load_state", "write_state_atomic")
    results = corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW)
    # The first read finds it corrupt without the lock; the second, under it,
    # decides, and the rebuilt state is written under it.
    assert seen == [
        ("load_state", False),
        ("load_state", True),
        ("write_state_atomic", True),
    ]
    assert [r.preserved_status for r in results] == ["completed"]


def test_a_corrupt_state_is_kept_for_the_next_scan_without_the_lock(
    queue_dir: Path, sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    sp.write_text(_CORRUPT)
    with caplog.at_level(logging.ERROR):
        assert corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW) == []
    assert sp.read_text() == _CORRUPT
    assert not (sp.parent / corrupt_mod.CORRUPT_DIRNAME).exists()
    (line,) = _messages(caplog, logging.ERROR)
    assert line.startswith(f"corrupt-state quarantine: could not lock {sp} (")
    assert line.endswith("); the file is kept and looked at again on the next scan")


def test_a_state_written_over_a_corrupt_one_since_the_scan_read_it_is_left_alone(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sp.write_text(_CORRUPT)
    good = TaskState(task_id=_T, status="running", attempts=2, last_started_at=NOW)
    real_load = corrupt_mod.load_state  # type: ignore[attr-defined]

    def load_then_rewrite(path: Path) -> TaskState:
        try:
            return real_load(path)
        except Exception:
            write_state_atomic(good, path)  # a dispatch's write, between the reads
            raise

    monkeypatch.setattr(corrupt_mod, "load_state", load_then_rewrite)
    assert corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW) == []
    assert load_state(sp) == good
    assert not (sp.parent / corrupt_mod.CORRUPT_DIRNAME).exists()


def _reread_fails_with(
    monkeypatch: pytest.MonkeyPatch, sp: Path, failure: Callable[[], None]
) -> None:
    """The scan's first read finds ``sp`` corrupt; ``failure`` then happens
    before the read under the lock."""
    real_load = corrupt_mod.load_state  # type: ignore[attr-defined]

    def load(path: Path) -> TaskState:
        try:
            return real_load(path)
        except store.QueueSchemaError:
            failure()
            raise

    monkeypatch.setattr(corrupt_mod, "load_state", load)


def test_a_corrupt_state_gone_since_the_scan_read_it_is_skipped_quietly(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sp.write_text(_CORRUPT)
    _reread_fails_with(monkeypatch, sp, sp.unlink)
    with caplog.at_level(logging.WARNING):
        assert corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW) == []
    assert not sp.exists()
    assert not (sp.parent / corrupt_mod.CORRUPT_DIRNAME).exists()
    assert _messages(caplog, logging.ERROR) == []
    assert str(sp) not in corrupt_mod._STUCK_LOGGED


def test_a_corrupt_state_unreadable_under_the_lock_is_kept_and_logged(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Not gone: what it holds cannot be looked at (it may name a running
    worker), so it stays, and is logged as any other file kept."""
    sp.write_text(_CORRUPT)
    reads: list[int] = []
    real_load = corrupt_mod.load_state  # type: ignore[attr-defined]

    def load(path: Path) -> TaskState:
        if reads:
            raise store.QueueIOError(f"failed to read {path}: denied") from PermissionError(
                13, "Permission denied"
            )
        try:
            return real_load(path)
        except store.QueueSchemaError:
            reads.append(1)  # the read under the lock is refused
            raise

    monkeypatch.setattr(corrupt_mod, "load_state", load)
    with caplog.at_level(logging.ERROR):
        assert corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW) == []
    assert sp.read_text() == _CORRUPT
    assert not (sp.parent / corrupt_mod.CORRUPT_DIRNAME).exists()
    assert _messages(caplog, logging.ERROR) == [
        f"corrupt-state quarantine: could not read {sp} again (failed to read {sp}: denied); "
        "the file is kept and looked at again on the next scan"
    ]
    assert corrupt_mod._STUCK_LOGGED[str(sp)][0] == ("read", "PermissionError", 13)


# ---------------------------------------------------------------------------
# The dispatch's own records (runner.dispatcher)
# ---------------------------------------------------------------------------


_STARTED = TaskState(task_id=_T, status="running", attempts=1, last_started_at=NOW)
_WITH_PID = _STARTED.model_copy(update={"pid": 4242})


def test_a_pid_write_without_the_lock_is_written_with_an_error(
    sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Its worker already runs, and nothing else records its pid."""
    _write(sp, _STARTED)
    with caplog.at_level(logging.ERROR):
        dispatcher_mod._write_dispatch_state(_STARTED, _WITH_PID, sp, "its worker pid=4242")
    assert load_state(sp) == _WITH_PID
    (line,) = _messages(caplog, logging.ERROR)
    assert line.startswith(f"task {_T}: could not lock its state (")
    assert line.endswith("); recording its worker pid=4242 without the lock")


def test_a_pid_write_over_its_start_is_written_under_the_lock_quietly(
    sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write(sp, _STARTED)
    seen = _spy(monkeypatch, dispatcher_mod, sp, "load_state", "write_state_atomic")
    with caplog.at_level(logging.WARNING):
        dispatcher_mod._write_dispatch_state(_STARTED, _WITH_PID, sp, "its worker pid=4242")
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp) == _WITH_PID
    assert _messages(caplog, logging.WARNING) == _messages(caplog, logging.ERROR) == []


def test_a_pid_write_over_a_state_changed_since_its_start_is_written_with_an_error(
    sp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A park made between the start and the pid write: the worker runs all
    the same, and the dispatch watching it records its pid over the park."""
    _write(sp, dispatcher_mod.park_live_worker(_STARTED, why="test"))
    with caplog.at_level(logging.ERROR):
        dispatcher_mod._write_dispatch_state(_STARTED, _WITH_PID, sp, "its worker pid=4242")
    assert load_state(sp) == _WITH_PID
    assert _messages(caplog, logging.ERROR) == [
        f"task {_T}: its state changed since its start (status possibly_hung); recording "
        "its worker pid=4242 over it, since the worker runs"
    ]


def test_a_pid_write_whose_state_cannot_be_read_again_is_written_with_an_error(
    sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write(sp, _STARTED)

    def denied(path: Path) -> TaskState:
        raise store.QueueIOError(f"failed to read {path}: denied") from PermissionError(
            13, "denied"
        )

    monkeypatch.setattr(store, "load_state", denied)
    with caplog.at_level(logging.ERROR):
        dispatcher_mod._write_dispatch_state(_STARTED, _WITH_PID, sp, "its worker pid=4242")
    assert load_state(sp) == _WITH_PID
    assert _messages(caplog, logging.ERROR) == [
        f"task {_T}: could not read its state again (failed to read {sp}: denied); "
        "recording its worker pid=4242 all the same"
    ]


_PLAN = SpawnPlan(ResumeStrategy.FRESH, None, "p", [])


def test_a_deferral_is_written_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy(monkeypatch, dispatcher_mod, sp, "write_state_atomic")
    got = dispatcher_mod._record_deferral(
        task=Task(id=_T, title="t", prompt="p"),
        state=TaskState(task_id=_T),
        plan=_PLAN,
        queue_dir=queue_dir,
        reason="no slot",
        stop_reason="deferred",
        clock=FakeClock(NOW),
        persist_state=True,
        cooldown_s=60.0,
        account="a",
    ).new_state
    assert seen == [("write_state_atomic", True)]
    assert load_state(sp) == got


def test_a_pre_dispatch_failure_is_written_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy(monkeypatch, dispatcher_mod, sp, "write_state_atomic")
    got = dispatcher_mod._record_pre_dispatch_failure(
        task=Task(id=_T, title="t", prompt="p"),
        state=TaskState(task_id=_T),
        plan=_PLAN,
        queue_dir=queue_dir,
        hook_result=HookResult(
            command="hook", exit_code=2, stdout="", stderr="bad", duration_s=0.0, timed_out=False
        ),
        clock=FakeClock(NOW),
        persist_state=True,
    ).new_state
    assert seen == [("write_state_atomic", True)]
    assert load_state(sp) == got


def _dispatch(queue_dir: Path, state: TaskState) -> TaskState:
    """One run of the shim, with no hook and no timed monitor tick."""
    task = Task(id=_T, title="t", prompt="p", model="claude-opus-5-5")
    return dispatcher_mod.dispatch(
        task=task,
        state=state,
        plan=SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, []),
        queue_dir=queue_dir,
        clock=FakeClock(datetime.now(UTC)),
        settings_caps=TaskCapsSettings(
            max_tokens_per_task=0,
            max_duration_s_per_task=0,
            heartbeat_silence_alert_s=7200.0,
            heartbeat_silence_kill_s=0,
            # No timed monitor tick within the run, so the count of writes is the run's.
            dispatcher_alive_write_interval_s=3600.0,
        ),
        settings_hooks=HookSettings(
            pre_dispatch_command="",
            pre_dispatch_timeout_s=10,
            post_dispatch_command="",
            post_dispatch_timeout_s=10,
        ),
        claude_executable=str(SHIM),
        account="a",
        backend=RecordingBackend(),
    ).new_state


def test_every_write_of_a_dispatch_is_made_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Six for this run: its start, its worker's pid, the alive monitor's
    first tick, the two running-state writes the stream's session and
    heartbeat bring, and its record."""
    seen = _spy(monkeypatch, dispatcher_mod, sp, "write_state_atomic", "load_state")
    with caplog.at_level(logging.WARNING, logger="claude_task_runner.runner.dispatcher"):
        got = _dispatch(queue_dir, TaskState(task_id=_T))
    assert got.status == "completed"
    # The pid write is checked against the start it follows: nothing changed in between.
    assert _messages(caplog, logging.ERROR) == []
    assert seen[0] == ("load_state", True)  # the start's recheck
    assert [s for s in seen if s[0] == "write_state_atomic"] == [("write_state_atomic", True)] * 6
    assert load_state(sp) == got


# The start of a run (dispatcher._write_start_state)


def _start_of(seen: TaskState) -> TaskState:
    return seen.model_copy(update={"status": "running", "attempts": seen.attempts + 1})


def _refused(caplog: pytest.LogCaptureFixture) -> None:
    """Nothing about a refused start is logged by the dispatch itself; its caller says it."""
    assert _messages(caplog, logging.WARNING) == []
    assert _messages(caplog, logging.ERROR) == []


def test_a_start_reads_the_state_again_and_writes_under_the_lock(
    sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_state = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))
    seen = _spy(monkeypatch, dispatcher_mod, sp, "load_state", "write_state_atomic")
    dispatcher_mod._write_start_state(seen_state, _start_of(seen_state), sp)
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp) == _start_of(seen_state)


def test_the_start_of_a_new_task_is_written_where_no_state_is(sp: Path) -> None:
    fresh = TaskState(task_id=_T)
    dispatcher_mod._write_start_state(fresh, _start_of(fresh), sp)
    assert load_state(sp) == _start_of(fresh)


def test_a_release_made_after_the_dispatch_read_the_state_stands(
    sp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The operator's ``queue release`` (or ``restart-fresh``, or a park)
    landed while the hook ran: the start would put the old state back."""
    held = TaskState(task_id=_T, status="deferred", hold=review_hold("dup", NOW))
    _write(sp, released(held))
    with caplog.at_level(logging.WARNING), pytest.raises(dispatcher_mod.StartRefused) as refused:
        dispatcher_mod._write_start_state(held, _start_of(held), sp)
    assert str(refused.value) == (
        f"task {_T}: its state changed after the dispatch read it; not started, "
        "and the state is left as it is now"
    )
    assert load_state(sp) == released(held)
    _refused(caplog)


def test_a_start_whose_state_was_removed_since_it_was_read_is_refused(sp: Path) -> None:
    seen_state = TaskState(task_id=_T, status="failed", attempts=1)
    with pytest.raises(dispatcher_mod.StartRefused, match="its state changed"):
        dispatcher_mod._write_start_state(seen_state, _start_of(seen_state), sp)
    assert not sp.exists()


def test_a_start_replaces_a_state_that_does_not_load(
    sp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sp.write_text("status: [unterminated\n", encoding="utf-8")
    seen_state = TaskState(task_id=_T)
    with caplog.at_level(logging.WARNING):
        dispatcher_mod._write_start_state(seen_state, _start_of(seen_state), sp)
    assert load_state(sp) == _start_of(seen_state)
    (line,) = _messages(caplog, logging.WARNING)
    assert line.startswith(f"task {_T}: its state does not load (")
    assert line.endswith("); its start replaces it")


def test_a_start_without_the_lock_is_refused_and_writes_nothing(
    sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    seen_state = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))
    with caplog.at_level(logging.WARNING), pytest.raises(dispatcher_mod.StartRefused) as refused:
        dispatcher_mod._write_start_state(seen_state, _start_of(seen_state), sp)
    assert str(refused.value) == (
        f"task {_T}: could not lock its state ({state_lock_path(sp)} still held after "
        "0.05s); not started"
    )
    assert load_state(sp) == seen_state
    _refused(caplog)


def test_a_start_whose_state_cannot_be_read_again_is_refused(
    sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_state = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))

    def denied(path: Path) -> TaskState:
        raise store.QueueIOError(f"failed to read {path}: denied") from PermissionError(
            13, "denied"
        )

    monkeypatch.setattr(store, "load_state", denied)
    with pytest.raises(dispatcher_mod.StartRefused) as refused:
        dispatcher_mod._write_start_state(seen_state, _start_of(seen_state), sp)
    assert str(refused.value) == (
        f"task {_T}: could not read its state again (failed to read {sp}: denied); not started"
    )
    assert load_state(sp) == seen_state


def test_a_dispatch_whose_state_changes_during_its_hook_starts_no_worker(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _write(sp, TaskState(task_id=_T, status="deferred", hold=review_hold("dup", NOW)))

    def hook_while_released(*_args: Any, **_kwargs: Any) -> None:
        write_state_atomic(released(held), sp)

    def no_worker(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a worker was started")

    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", hook_while_released)
    monkeypatch.setattr(subprocess, "Popen", no_worker)
    with pytest.raises(dispatcher_mod.StartRefused, match="its state changed"):
        _dispatch(queue_dir, held)
    assert load_state(sp) == released(held)


# The records of an attempt that started no worker (dispatcher._write_record_state)


def _hook_exits(
    code: int, state_meanwhile: TaskState | None, sp: Path
) -> Callable[..., HookResult]:
    """A pre-dispatch hook exiting ``code``, while which ``state_meanwhile``
    (an operator's release, say) is written."""

    def hook(*_args: Any, **_kwargs: Any) -> HookResult:
        if state_meanwhile is not None:
            write_state_atomic(state_meanwhile, sp)
        return HookResult(
            command="hook", exit_code=code, stdout="", stderr="no", duration_s=0.0, timed_out=False
        )

    return hook


def _not_written(what: str) -> str:
    return (
        f"task {_T}: its state changed after the dispatch read it; {what} is not written, "
        "and the state is left as it is now"
    )


@pytest.mark.parametrize(
    ("code", "what"), [(1, "its deferral"), (2, "its pre-dispatch failure")], ids=["defer", "fail"]
)
def test_a_release_made_while_the_hook_ran_stands_over_its_record(
    queue_dir: Path,
    sp: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: int,
    what: str,
) -> None:
    held = _write(sp, TaskState(task_id=_T, status="deferred", hold=review_hold("dup", NOW)))
    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", _hook_exits(code, released(held), sp))
    with caplog.at_level(logging.WARNING, logger="claude_task_runner.runner.dispatcher"):
        got = _dispatch(queue_dir, held)
    assert load_state(sp) == got == released(held)
    assert _not_written(what) in _messages(caplog, logging.WARNING)


@pytest.mark.parametrize(
    ("code", "status"), [(1, "deferred"), (2, "failed")], ids=["defer", "fail"]
)
def test_a_hooks_record_over_an_unchanged_state_is_written_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, code: int, status: str
) -> None:
    before = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))
    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", _hook_exits(code, None, sp))
    seen = _spy(monkeypatch, dispatcher_mod, sp, "load_state", "write_state_atomic")
    got = _dispatch(queue_dir, before)
    assert got.status == status
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp) == got


def _popen_fails_after(sp: Path, state_meanwhile: TaskState | None) -> Callable[..., None]:
    def popen(*_args: Any, **_kwargs: Any) -> None:
        if state_meanwhile is not None:
            write_state_atomic(state_meanwhile, sp)
        raise OSError(2, "no such file")

    return popen


def test_a_worker_that_fails_to_start_is_deferred_over_its_running_write(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file holds the start's ``running`` state by then, not the state the
    dispatch was handed; the deferral is checked against that one."""
    before = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))
    monkeypatch.setattr(subprocess, "Popen", _popen_fails_after(sp, None))
    got = _dispatch(queue_dir, before)
    assert got.status == "deferred"
    assert got.stop_reason == dispatcher_mod.UNSTARTABLE_STOP_REASON
    assert got.attempts == 1
    assert load_state(sp) == got


def test_a_change_made_between_the_start_and_a_failed_spawn_stands(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    before = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))
    parked = TaskState(task_id=_T, status="deferred", hold=review_hold("operator", NOW))
    monkeypatch.setattr(subprocess, "Popen", _popen_fails_after(sp, parked))
    with caplog.at_level(logging.WARNING, logger="claude_task_runner.runner.dispatcher"):
        got = _dispatch(queue_dir, before)
    assert load_state(sp) == got == parked
    assert _not_written("its deferral") in _messages(caplog, logging.WARNING)


def _deferred(seen: TaskState) -> TaskState:
    return seen.model_copy(update={"status": "deferred", "deferred_reason": "r"})


def test_a_record_without_the_lock_is_written_with_an_error(
    sp: Path, held_elsewhere: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing else records the attempt."""
    seen_state = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))
    with caplog.at_level(logging.ERROR):
        got = dispatcher_mod._write_record_state(
            seen_state, _deferred(seen_state), sp, "its deferral"
        )
    assert load_state(sp) == got == _deferred(seen_state)
    (line,) = _messages(caplog, logging.ERROR)
    assert line == (
        f"task {_T}: could not lock its state ({state_lock_path(sp)} still held after 0.05s); "
        "recording its deferral without the lock"
    )


def test_a_record_whose_state_cannot_be_read_again_is_written_with_an_error(
    sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seen_state = _write(sp, TaskState(task_id=_T, status="failed", attempts=1))

    def denied(path: Path) -> TaskState:
        raise store.QueueIOError(f"failed to read {path}: denied") from PermissionError(
            13, "denied"
        )

    monkeypatch.setattr(store, "load_state", denied)
    with caplog.at_level(logging.ERROR):
        got = dispatcher_mod._write_record_state(
            seen_state, _deferred(seen_state), sp, "its deferral"
        )
    assert load_state(sp) == got == _deferred(seen_state)
    assert _messages(caplog, logging.ERROR) == [
        f"task {_T}: could not read its state again (failed to read {sp}: denied); "
        "recording its deferral all the same"
    ]


def test_a_record_whose_state_was_removed_meanwhile_is_not_written(
    sp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No file is a new task's empty state, which is what is returned."""
    seen_state = TaskState(task_id=_T, status="failed", attempts=1)
    with caplog.at_level(logging.WARNING):
        got = dispatcher_mod._write_record_state(
            seen_state, _deferred(seen_state), sp, "its deferral"
        )
    assert got == TaskState(task_id=_T)
    assert not sp.exists()
    assert _messages(caplog, logging.WARNING) == [_not_written("its deferral")]


def test_a_record_replaces_a_state_that_does_not_load(
    sp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sp.write_text("status: [unterminated\n", encoding="utf-8")
    seen_state = TaskState(task_id=_T)
    with caplog.at_level(logging.WARNING):
        got = dispatcher_mod._write_record_state(
            seen_state, _deferred(seen_state), sp, "its deferral"
        )
    assert load_state(sp) == got == _deferred(seen_state)
    (line,) = _messages(caplog, logging.WARNING)
    assert line.startswith(f"task {_T}: its state does not load (")
    assert line.endswith("); its deferral replaces it")


# Lock files (queue.store.remove_state_lock, remove_orphan_state_locks)


def test_a_quarantined_state_takes_its_lock_file_with_it(queue_dir: Path, sp: Path) -> None:
    sp.write_text("status: pending\nruns: [unterminated\n", encoding="utf-8")
    (result,) = corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW)
    assert result.preserved_status is None
    assert not sp.exists()
    assert not state_lock_path(sp).exists()


def test_a_rebuilt_corrupt_state_keeps_its_lock_file(queue_dir: Path, sp: Path) -> None:
    sp.write_text(_CORRUPT, encoding="utf-8")
    (result,) = corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW)
    assert result.preserved_status == "completed"
    assert state_lock_path(sp).exists()


def test_a_lock_file_that_cannot_be_removed_with_its_state_is_logged(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sp.write_text("status: pending\nruns: [unterminated\n", encoding="utf-8")

    def refuse(_state_path: Path) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(corrupt_mod, "remove_state_lock", refuse)
    with caplog.at_level(logging.WARNING):
        (result,) = corrupt_mod.quarantine_corrupt_state_files(queue_dir, now=NOW)
    assert result.preserved_status is None
    assert not sp.exists()
    assert (
        f"corrupt-state quarantine: could not remove the lock file of {sp} ([Errno 13] "
        "denied); the next start removes it"
    ) in _messages(caplog, logging.WARNING)


def test_the_sweep_removes_only_lock_files_whose_state_is_gone(queue_dir: Path) -> None:
    kept = state_path_for(queue_dir, "kept")
    gone = state_path_for(queue_dir, "gone")
    _write(kept, TaskState(task_id="kept"))
    for path in (kept, gone):
        with store.state_write_lock(path):
            pass
    assert store.remove_orphan_state_locks(queue_dir) == [state_lock_path(gone)]
    assert state_lock_path(kept).exists()
    assert not state_lock_path(gone).exists()


def test_the_sweep_leaves_a_lock_file_another_writer_holds(queue_dir: Path, sp: Path) -> None:
    with store.state_write_lock(sp):
        assert store.remove_orphan_state_locks(queue_dir) == []
    assert state_lock_path(sp).exists()


def test_the_sweep_leaves_a_lock_whose_state_appears_once_it_has_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.state_write_lock(sp):
        pass
    real = flock_exclusive

    def state_written_meanwhile(path: Path, wait_s: float) -> AbstractContextManager[None]:
        _write(sp, TaskState(task_id=_T))
        return real(path, wait_s)

    monkeypatch.setattr(store, "flock_exclusive", state_written_meanwhile)
    assert store.remove_orphan_state_locks(queue_dir) == []
    assert state_lock_path(sp).exists()


def test_the_sweep_logs_a_lock_file_it_cannot_remove_and_goes_on(
    queue_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = state_path_for(queue_dir, "a"), state_path_for(queue_dir, "b")
    for path in (first, second):
        with store.state_write_lock(path):
            pass
    real = store.remove_state_lock

    def refuse_first(state_path: Path) -> None:
        if state_path == first:
            raise PermissionError(13, "denied")
        real(state_path)

    monkeypatch.setattr(store, "remove_state_lock", refuse_first)
    with caplog.at_level(logging.WARNING):
        assert store.remove_orphan_state_locks(queue_dir) == [state_lock_path(second)]
    assert _messages(caplog, logging.WARNING) == [
        f"could not remove the lock file {state_lock_path(first)} of a state that is gone: "
        "[Errno 13] denied"
    ]
    assert state_lock_path(first).exists()


def test_the_sweep_of_a_queue_with_no_state_directory_finds_none(tmp_path: Path) -> None:
    qd = tmp_path / "q"
    qd.mkdir()
    assert store.remove_orphan_state_locks(qd) == []
    assert not store.runtime_path(qd).exists()


# ---------------------------------------------------------------------------
# Queue commands (cli.queue_cmd)
# ---------------------------------------------------------------------------


def _run(argv: list[str]) -> tuple[int, str]:
    result = invoke_cli(argv)
    return result.exit_code, result.stdout


def test_restart_fresh_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.cli import queue_cmd

    _write(sp, _with_session())
    seen = _spy(monkeypatch, queue_cmd, sp, "load_state", "write_state_atomic")
    code, _ = _run(["queue", "restart-fresh", _T, "--queue", str(queue_dir)])
    assert code == 0
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp).session_id is None


def test_release_reads_and_writes_under_the_lock(
    queue_dir: Path, sp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.cli import queue_cmd

    state = _write(sp, TaskState(task_id=_T, status="deferred", hold=review_hold("dup", NOW)))
    seen = _spy(monkeypatch, queue_cmd, sp, "load_state", "write_state_atomic")
    code, _ = _run(["queue", "release", _T, "--queue", str(queue_dir)])
    assert code == 0
    assert seen == [("load_state", True), ("write_state_atomic", True)]
    assert load_state(sp) == released(state)


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("command", ["restart-fresh", "release"])
def test_a_queue_command_exits_2_and_changes_nothing_without_the_lock(
    queue_dir: Path, sp: Path, held_elsewhere: None, command: str, as_json: bool
) -> None:
    state = (
        _with_session()
        if command == "restart-fresh"
        else TaskState(task_id=_T, status="deferred", hold=review_hold("dup", NOW))
    )
    _write(sp, state)
    code, out = _run(
        ["queue", command, _T, "--queue", str(queue_dir), *(["--json"] if as_json else [])]
    )
    assert code == 2
    lock_message = f"{state_lock_path(sp)} still held after 0.05s"
    expected = (
        f"cannot lock the state of task {_T!r}: {lock_message}. Another writer (the "
        "supervisor, or another queue command) holds it; nothing was changed. Run the "
        "command again."
    )
    if as_json:
        assert json.loads(out) == {"ok": False, "error": expected}
    else:
        assert " ".join(out.split()) == expected
    assert load_state(sp) == state
