"""``dispatch()`` holds the supervisor's spawn gate while it starts a worker.

It enters the gate before it writes the attempt's running state, and leaves
once the worker's pid (and, when file-backed, its log path) is in the
task's state YAML. A stopping supervisor waits for the gate, so it never
exits leaving a worker that no one can find (see :mod:`runner.spawn_gate`).
A worker that fails to start leaves the gate too, so the stop does not
wait for it. Once the stop is asked for, the gate refuses the attempt
before its running write, and nothing is written or started. These drive the real ``dispatch()`` against the bundled fake
``claude`` shim.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.clock import RealClock
from claude_task_runner.config.schema import HookSettings, TaskCapsSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import DispatchOutcome, StartRefused, dispatch
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.runner.spawn_gate import SpawnGate

SHIM_PATH = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"

# (call, stdout log exists, status, pid and log_path in the state YAML; None for no file)
_Call = tuple[str, bool, str | None, int | None, str | None]


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "queue"
    qd.mkdir()
    queue_runtime_dir(qd)
    return qd


@pytest.fixture
def task() -> Task:
    return Task(id="001-gate", title="Gate", prompt="Do the thing", working_dir=None)


@pytest.fixture(autouse=True)
def _reset_shim_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("SHIM_"):
            monkeypatch.delenv(key)


def _stdout_log(queue_dir: Path, task_id: str) -> Path:
    """The first attempt's stdout log, spelled out: ``_attempt_log_paths``
    would create its directory."""
    return queue_dir / ".claude_task_runner" / "logs" / task_id / "attempt-1.stream.jsonl"


class _RecordingGate(SpawnGate):
    """Records, at each enter and leave, whether the attempt's stdout log
    exists and which pid and log path the task's state YAML holds."""

    def __init__(self, queue_dir: Path, task_id: str) -> None:
        super().__init__()
        self._queue_dir = queue_dir
        self._task_id = task_id
        self.calls: list[_Call] = []

    def _record(self, call: str) -> None:
        path = state_path_for(self._queue_dir, self._task_id)
        exists = _stdout_log(self._queue_dir, self._task_id).exists()
        if not path.exists():
            self.calls.append((call, exists, None, None, None))
            return
        state = load_state(path)
        self.calls.append((call, exists, state.status, state.pid, state.log_path))

    def enter(self, task_id: str) -> None:
        self._record("enter")
        super().enter(task_id)

    def leave(self, task_id: str) -> None:
        self._record("leave")
        super().leave(task_id)


def _dispatch(
    queue_dir: Path,
    task: Task,
    *,
    adopt: bool,
    gate: SpawnGate,
    state: TaskState | None = None,
    plan: SpawnPlan | None = None,
) -> DispatchOutcome:
    return dispatch(
        backend=ClaudeBackend(),
        task=task,
        state=state if state is not None else TaskState(task_id=task.id),
        plan=plan
        or SpawnPlan(
            strategy=ResumeStrategy.FRESH, session_id=None, prompt=task.prompt, extra_args=[]
        ),
        queue_dir=queue_dir,
        clock=RealClock(),
        settings_caps=TaskCapsSettings(
            max_tokens_per_task=0,
            max_duration_s_per_task=0,
            heartbeat_silence_alert_s=600,
            heartbeat_silence_kill_s=0,
        ),
        settings_hooks=HookSettings(
            pre_dispatch_command="",
            pre_dispatch_timeout_s=10,
            post_dispatch_command="",
            post_dispatch_timeout_s=10,
        ),
        claude_executable=str(SHIM_PATH),
        adopt_workers=adopt,
        spawn_gate=gate,
    )


def test_a_file_backed_attempt_holds_the_gate_from_its_log_files_to_its_recorded_pid(
    queue_dir: Path, task: Task
) -> None:
    gate = _RecordingGate(queue_dir, task.id)

    outcome = _dispatch(queue_dir, task, adopt=True, gate=gate)

    assert outcome.new_state.status == "completed"
    assert gate.calls == [
        ("enter", False, None, None, None),
        ("leave", True, "running", outcome.run_record.pid, str(_stdout_log(queue_dir, task.id))),
    ]
    assert gate.close(0.0) == []


def test_a_pipe_backed_attempt_holds_the_gate_until_its_pid_is_recorded(
    queue_dir: Path, task: Task
) -> None:
    """With adoption off there are no log files, and still a pid to record."""
    gate = _RecordingGate(queue_dir, task.id)

    outcome = _dispatch(queue_dir, task, adopt=False, gate=gate)

    assert outcome.new_state.status == "completed"
    assert gate.calls == [
        ("enter", False, None, None, None),
        ("leave", False, "running", outcome.run_record.pid, None),
    ]
    assert gate.close(0.0) == []


def test_a_worker_that_fails_to_start_leaves_the_gate(
    queue_dir: Path, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a stop would wait out the whole bound for a worker that
    never started, and report it as abandoned. The task is parked, not left
    ``running`` (``tests/unit/test_dispatch_unstartable.py``)."""

    def failing_popen(*_args: object, **_kwargs: object) -> subprocess.Popen[str]:
        raise OSError("exec failed")

    monkeypatch.setattr(subprocess, "Popen", failing_popen)
    gate = _RecordingGate(queue_dir, task.id)

    outcome = _dispatch(queue_dir, task, adopt=True, gate=gate)

    assert gate.calls == [
        ("enter", False, None, None, None),
        ("leave", True, "running", None, None),
    ]
    assert gate.close(0.0) == []
    assert (outcome.new_state.status, outcome.new_state.deferred_reason) == (
        "deferred",
        "cannot start the worker: exec failed",
    )
    assert load_state(state_path_for(queue_dir, task.id)) == outcome.new_state


@pytest.mark.parametrize("adopt", [True, False], ids=["file-backed", "pipe"])
def test_a_stop_during_the_dispatch_s_preparation_starts_nothing_and_writes_nothing(
    queue_dir: Path, task: Task, monkeypatch: pytest.MonkeyPatch, adopt: bool
) -> None:
    """The restart of 2026-12-18: a dispatch thread was past selection, running
    its preparation (the pre-dispatch hook, the git checks), when SIGTERM came.
    The gate refuses it before its running write: no worker is started, and
    the state is the one the dispatch was handed (here a resumable attempt 2),
    so the next supervisor selects and resumes the task once."""
    flag = {"stop": False}
    gate = _RecordingGate(queue_dir, task.id)
    gate._stopping = lambda: flag["stop"]
    real_pre_sha = dispatcher_mod._snapshot_pre_dispatch_sha

    def stop_meanwhile(working_dir: Path | None, *, git_user: str | None = None) -> str | None:
        flag["stop"] = True  # what the SIGTERM handler does
        return real_pre_sha(working_dir, git_user=git_user)

    monkeypatch.setattr(dispatcher_mod, "_snapshot_pre_dispatch_sha", stop_meanwhile)
    started: list[object] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    before = TaskState(
        task_id=task.id,
        status="failed",
        attempts=2,
        stop_reason="orphaned",
        session_id="sess-2",
        session_account="personal",
        session_backend="claude",
    )
    write_state_atomic(before, state_path_for(queue_dir, task.id))

    with pytest.raises(
        StartRefused,
        match=r"^the supervisor is stopping; task 001-gate not started; its state is left as it is$",
    ):
        _dispatch(
            queue_dir,
            task,
            adopt=adopt,
            gate=gate,
            state=before,
            plan=SpawnPlan(
                strategy=ResumeStrategy.RESUME, session_id="sess-2", prompt="go on", extra_args=[]
            ),
        )

    assert started == []
    assert load_state(state_path_for(queue_dir, task.id)) == before
    assert not _stdout_log(queue_dir, task.id).parent.exists()
    assert gate.calls == [("enter", False, "failed", None, None)]
    assert gate.close(0.0) == []


def test_a_raise_after_the_running_write_leaves_the_gate_and_puts_the_state_back(
    queue_dir: Path, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the running write and the worker's start, anything that raises
    leaves the gate (so a stop does not wait its whole bound) and puts back the
    state the dispatch was handed (so the task is not left running with no worker)."""

    def failing(_paths: object) -> str:
        raise RuntimeError("logging failed")

    monkeypatch.setattr(dispatcher_mod, "_truncate_paths_for_log", failing)
    started: list[object] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    before = TaskState(task_id=task.id, status="failed", attempts=2, stop_reason="orphaned")
    write_state_atomic(before, state_path_for(queue_dir, task.id))
    gate = _RecordingGate(queue_dir, task.id)

    with pytest.raises(RuntimeError, match=r"^logging failed$"):
        _dispatch(queue_dir, task, adopt=True, gate=gate, state=before)

    assert started == []
    assert load_state(state_path_for(queue_dir, task.id)) == before
    assert gate.calls == [
        ("enter", False, "failed", None, None),
        # Put back before the gate is left, so a stop never sees it running.
        ("leave", False, "failed", None, None),
    ]
    assert gate.close(0.0) == []
