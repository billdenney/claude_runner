"""A dispatch stays a sign of life until it has recorded its run (ADR-0037).

After the worker exits, its dispatch thread still reads the log, checks the
worktree and runs the backend's post-run check before it writes the run's
record. The silent-orphan reaper must not take that time for silence: if it
did, it would find the worker gone and park the task ``possibly_hung``
(``silent_steady_state``, no pid), and the dispatch would then stand down
for that park and lose the run.

Each test runs the per-tick reaper inside the backend's ``after_run``, the
step between the worker's exit and the record, with the clock moved past
``heartbeat_silence_alert_s`` and a monitor tick wherever the real monitor
thread would still be ticking. The monitor here has no thread: the test
calls its tick, so nothing depends on timing. Each exit outcome is checked
for the owned path and the adopted one, on time and past
``RECORD_TICK_LIMIT_S``: then the tick has stopped, the reaper parks the
task, and the late record replaces that park of its attempt (ADR-0025).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import HookSettings, TaskCapsSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import (
    RECORD_TICK_LIMIT_S,
    WorkerProbe,
    adopt_worker,
    dispatch,
)
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.supervisor.reconcile_silent import ReapResult, reap_silent_orphans_tick

from ._fake_backend import RecordingBackend
from ._sidecar_files import make_request, write_request

SHIM = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"

_ALERT_S = 300.0
_POST_EXIT_S = _ALERT_S + 100.0
"""How long the dispatch takes between the worker's exit and its record:
past the alert threshold, as the 5 and 9 minutes seen on a live queue."""

_CAPS = TaskCapsSettings(
    max_tokens_per_task=0,
    max_duration_s_per_task=0,
    heartbeat_silence_alert_s=_ALERT_S,
    heartbeat_silence_kill_s=0,
)
_SETTINGS = load_settings(None)
_HOOKS = HookSettings(
    pre_dispatch_command="",
    pre_dispatch_timeout_s=10,
    post_dispatch_command="",
    post_dispatch_timeout_s=10,
)


class _ThreadlessMonitor(dispatcher_mod._DispatcherAliveMonitor):
    """The dispatch's own monitor with its thread left unstarted; ``tick``
    runs the tick that thread would run."""

    def start(self) -> None:
        self._thread.start = lambda: None  # type: ignore[method-assign]
        super().start()

    def tick(self) -> bool:
        return self._tick()


class _ReapAfterExit(RecordingBackend):
    """Runs the reaper in ``after_run``: the worker has exited, its run is not
    yet recorded. The worker is reported gone, as a reaped child is."""

    monitors: ClassVar[list[_ThreadlessMonitor]] = []

    def __init__(
        self, queue_dir: Path, clock: FakeClock, task_id: str, *, post_exit_s: float = _POST_EXIT_S
    ) -> None:
        super().__init__()
        self.queue_dir = queue_dir
        self.clock = clock
        self.task_id = task_id
        self.post_exit_s = post_exit_s
        self.ticked: list[bool] = []
        self.reaped: list[ReapResult] | None = None

    def after_run(self, config_dir: str, account: str | None, settings: Any) -> str | None:
        self.clock.advance(self.post_exit_s)
        self.ticked = [m.tick() for m in self.monitors]
        self.reaped = reap_silent_orphans_tick(
            self.queue_dir,
            {self.task_id},
            settings=_CAPS,
            clock=self.clock,
            fs_mtime_fn=lambda _path, _now: None,
            stuck_loop_detect_fn=lambda _pid: None,
            terminate_fn=_no_terminate,
            worker_probe_fn=lambda _state: WorkerProbe.DEAD,
        )
        return None


def _no_terminate(pid: int) -> bool:
    raise AssertionError(f"the reaper signalled pid {pid}")


@pytest.fixture(autouse=True)
def threadless_monitor(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in list(os.environ):
        if key.startswith("SHIM_"):
            monkeypatch.delenv(key)
    _ReapAfterExit.monitors.clear()

    def _make(**kwargs: Any) -> _ThreadlessMonitor:
        monitor = _ThreadlessMonitor(**kwargs)
        _ReapAfterExit.monitors.append(monitor)
        return monitor

    monkeypatch.setattr(dispatcher_mod, "_DispatcherAliveMonitor", _make)
    yield
    _ReapAfterExit.monitors.clear()


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _clock() -> FakeClock:
    """Starts at the wall clock's now, so the worker's log, written for
    real, is as old as the time the test moves the clock on by."""
    return FakeClock(datetime.now(UTC))


def _open_sidecar(queue_dir: Path, task_id: str) -> None:
    write_request(queue_dir, make_request(task_id))


def _assert_recorded(
    backend: _ReapAfterExit,
    queue_dir: Path,
    task: Task,
    got: TaskState,
    status: str,
    caplog: pytest.LogCaptureFixture,
    *,
    late: bool,
) -> None:
    """The run is on record with ``status``. On time, the monitor ticked
    and the reaper left the task alone. ``late``, past RECORD_TICK_LIMIT_S,
    the tick had stopped with a WARNING and the reaper parked the task
    silent, and the record then replaced that park of its attempt."""
    if late:
        assert backend.ticked == [False]
        assert backend.reaped is not None
        assert [r.task_id for r in backend.reaped] == [task.id]
        messages = [r.getMessage() for r in caplog.records]
        assert any("its run is still not recorded after 1800s" in m for m in messages)
        assert (
            f"task {task.id}: recording attempt 1 over its silent_steady_state park ({status})"
            in messages
        )
    else:
        assert backend.ticked == [True], "the monitor had stopped before the run was recorded"
        assert backend.reaped == []
    assert got.status == status
    on_disk = load_state(state_path_for(queue_dir, task.id))
    assert on_disk == got
    assert on_disk.stop_reason != "silent_steady_state"
    assert len(on_disk.runs) == 1
    # The monitor's last tick is not written after the record.
    assert backend.monitors[0].tick() is False
    assert load_state(state_path_for(queue_dir, task.id)) == on_disk


_TIMING = [
    pytest.param(False, id="on_time"),
    pytest.param(True, id="past_the_tick_limit"),
]


def _post_exit_s(late: bool) -> float:
    return RECORD_TICK_LIMIT_S + 1 if late else _POST_EXIT_S


@pytest.mark.parametrize("late", _TIMING)
@pytest.mark.parametrize(
    ("env", "sidecar", "status"),
    [
        pytest.param({}, False, "completed", id="completed"),
        pytest.param({"SHIM_FAIL_FAST": "boom"}, False, "failed", id="failed"),
        pytest.param({}, True, "awaiting_sidecar", id="awaiting_sidecar"),
    ],
)
def test_an_owned_dispatch_records_the_run_its_worker_finished(
    queue_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env: dict[str, str],
    sidecar: bool,
    status: str,
    late: bool,
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    task = Task(id="t-owned", title="t", prompt="p", model="claude-opus-5-5")
    if sidecar:
        _open_sidecar(queue_dir, task.id)
    clock = _clock()
    backend = _ReapAfterExit(queue_dir, clock, task.id, post_exit_s=_post_exit_s(late))

    with caplog.at_level("INFO", logger="claude_task_runner.runner.dispatcher"):
        got = dispatch(
            task=task,
            state=TaskState(task_id=task.id),
            plan=SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, []),
            queue_dir=queue_dir,
            clock=clock,
            settings_caps=_CAPS,
            settings_hooks=_HOOKS,
            claude_executable=str(SHIM),
            account="acct",
            backend=backend,
        ).new_state

    _assert_recorded(backend, queue_dir, task, got, status, caplog, late=late)


def _adopted_log(queue_dir: Path, task_id: str, *, result: bool) -> Path:
    log = queue_dir / ".claude_task_runner" / "logs" / task_id / "attempt-1.stream.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    lines = ['{"type":"system","subtype":"init","session_id":"sess-adopt"}']
    if result:
        lines.append(
            '{"type":"result","subtype":"success","stop_reason":"end_turn","is_error":false,'
            '"total_cost_usd":0.07,"duration_ms":1234,'
            '"usage":{"input_tokens":120,"output_tokens":80}}'
        )
    log.write_text("".join(line + "\n" for line in lines))
    return log


@pytest.mark.parametrize("late", _TIMING)
@pytest.mark.parametrize(
    ("result", "sidecar", "status"),
    [
        pytest.param(True, False, "completed", id="completed"),
        pytest.param(False, False, "failed", id="failed"),
        pytest.param(True, True, "awaiting_sidecar", id="awaiting_sidecar"),
    ],
)
def test_an_adoption_records_the_run_its_worker_finished(
    queue_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    result: bool,
    sidecar: bool,
    status: str,
    late: bool,
) -> None:
    task = Task(id="t-adopted", title="t", prompt="p", working_dir=None)
    if sidecar:
        _open_sidecar(queue_dir, task.id)
    clock = _clock()
    log = _adopted_log(queue_dir, task.id, result=result)
    state = TaskState(
        task_id=task.id,
        status="running",
        attempts=1,
        last_started_at=clock.now() - timedelta(seconds=60),
        pid=999_001,
        log_path=str(log),
    )
    write_state_atomic(state, state_path_for(queue_dir, task.id))
    # The worker has exited: the tailer drains the log once and stops.
    monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda _pid: False)
    backend = _ReapAfterExit(queue_dir, clock, task.id, post_exit_s=_post_exit_s(late))

    with caplog.at_level("INFO", logger="claude_task_runner.runner.dispatcher"):
        outcome = adopt_worker(
            task=task,
            state=state,
            queue_dir=queue_dir,
            clock=clock,
            settings_caps=_CAPS,
            settings_dispatch=_SETTINGS.dispatch,
            settings_hooks=_SETTINGS.hooks,
            sleep_fn=lambda _s: None,
            backend=backend,
            linux_user=None,
            claude_config_dir="",
            backend_settings=None,
        )

    _assert_recorded(backend, queue_dir, task, outcome.new_state, status, caplog, late=late)
