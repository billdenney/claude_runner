"""A task whose worker still runs is never dispatched beside it.

Two workers in one worktree corrupt its branch. Several paths can leave a
task dispatchable while its worker runs: a state set ``failed`` with the
pid still on record, a worker whose pid was never written
(``UNTRACKED-PID``), a running task's state lost to the corrupt-state
quarantine. The consumers refuse such a task whatever produced it: the
selector and the pre-spawn backstop in ``_dispatch_one_safely`` park it
with its worker on record, and ``queue force-dispatch`` refuses it unless
given ``--allow-live-worker``. The producers that can do so (startup
reconciliation, the quarantine) park it themselves.

A worker is found by its recorded pid (``probe_recorded_worker``) or, when
no state records it, by its stdout being one of the task's stream logs
(``find_live_log_writer``).
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_defaults, load_settings
from claude_task_runner.config.schema import (
    AccountConcurrencyPolicy,
    AccountPolicy,
    AccountSettings,
    ResolvedAccount,
)
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.dispatcher import (
    LIVE_WORKER_STOP_REASON,
    find_live_log_writer,
    task_logs_dir,
)
from claude_task_runner.runner.in_flight import DispatchSlot
from claude_task_runner.supervisor.reconcile import ParkedWorker, reconcile_orphans
from claude_task_runner.supervisor.reconcile_corrupt import (
    quarantine_corrupt_state_files,
    salvage_backend,
)
from claude_task_runner.supervisor.states import (
    AccountState,
    SupervisorSnapshot,
    SupervisorState,
)

from ._routing_settings import ROUTING
from ._worker_probe_stubs import fake_proc

_NOW = datetime(2026, 10, 16, 14, 0, tzinfo=UTC)
_PID = 4_400_009
_TASK = "t-live"


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    write_task_atomic(Task(id=_TASK, title="t", prompt="p"), task_path_for(qd, _TASK))
    return qd


def _log(queue_dir: Path, attempt: int = 1) -> Path:
    log = task_logs_dir(queue_dir, _TASK) / f"attempt-{attempt}.stream.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"type":"system","subtype":"init","session_id":"s"}\n')
    return log


@pytest.fixture
def live_worker(queue_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``_PID`` runs with the task's attempt-1 log as its stdout; returns the log."""
    log = _log(queue_dir)
    monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda pid: pid == _PID)
    monkeypatch.setattr(
        dispatcher_mod,
        "_PROC_ROOT",
        fake_proc(
            tmp_path / "proc",
            _PID,
            started=_NOW - timedelta(minutes=30),
            boot=_NOW - timedelta(days=1),
            stdout=log,
        ),
    )
    return log


def _settings() -> Any:
    return SimpleNamespace(
        concurrency=SimpleNamespace(initial_concurrency=None, max_concurrency=None),
        task_caps=load_settings(None).task_caps,
        agent_of=lambda _account: None,
        pool_of=lambda _account: None,
        session=SimpleNamespace(),
        effort_levels=load_defaults()["effort_levels"],
        **ROUTING,
        hooks=SimpleNamespace(),
        failure_classifier=None,
        backends={},
        claude=SimpleNamespace(executable="claude", config_dir=""),
        dispatch=SimpleNamespace(
            auto_detect_paths_in_prompt=False,
            force_dispatch_max_refiles=3,
            worker_preamble=False,
            worker_preamble_text=None,
        ),
        accounts=[AccountSettings(name="default", config_dir="")],
    )


def _tick(queue_dir: Path) -> tuple[list[str], dict[str, DispatchSlot]]:
    """One orchestrator tick with the dispatcher stubbed; returns the task
    ids ``dispatcher.dispatch`` was called for, and the slots."""
    called: list[str] = []
    slots: dict[str, DispatchSlot] = {}
    with patch(
        "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
        side_effect=lambda **kw: called.append(kw["task"].id),
    ):
        orch_mod.tick_dispatch(
            queue_dir=queue_dir,
            settings=_settings(),
            clock=FakeClock(_NOW),
            snapshot=SupervisorSnapshot(
                state=SupervisorState.DISPATCHING,
                since=_NOW,
                accounts={"default": AccountState(state=SupervisorState.DISPATCHING, since=_NOW)},
            ),
            in_flight_slots=slots,
            accounts=[
                ResolvedAccount(
                    name="default",
                    config_dir="",
                    linux_user=None,
                    policy=AccountPolicy(concurrency=AccountConcurrencyPolicy(max_concurrency=4)),
                )
            ],
        )
        for slot in slots.values():
            slot.thread.join(timeout=5)
    return called, slots


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def _assert_parked(queue_dir: Path, log: Path) -> TaskState:
    state = load_state(state_path_for(queue_dir, _TASK))
    assert (state.status, state.stop_reason, state.pid, state.log_path) == (
        "possibly_hung",
        LIVE_WORKER_STOP_REASON,
        _PID,
        str(log),
    )
    return state


# ---------------------------------------------------------------------------
# Finding a worker no state records
# ---------------------------------------------------------------------------


def test_finds_the_process_writing_the_tasks_log(queue_dir: Path, live_worker: Path) -> None:
    assert find_live_log_writer(task_logs_dir(queue_dir, _TASK)) == (_PID, str(live_worker))


def test_a_process_writing_another_tasks_log_is_not_this_tasks_worker(
    queue_dir: Path, live_worker: Path
) -> None:
    assert find_live_log_writer(task_logs_dir(queue_dir, "t-other")) is None


@pytest.mark.usefixtures("real_proc")
def test_finds_a_real_worker_by_its_log(queue_dir: Path) -> None:
    log = _log(queue_dir, attempt=2)
    with open(log, "ab") as out:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=out,
            start_new_session=True,
        )
    try:
        assert find_live_log_writer(task_logs_dir(queue_dir, _TASK)) == (child.pid, str(log))
    finally:
        child.kill()
        child.wait(timeout=10)
    assert find_live_log_writer(task_logs_dir(queue_dir, _TASK)) is None


# ---------------------------------------------------------------------------
# The selector and the pre-spawn backstop
# ---------------------------------------------------------------------------


def test_selector_parks_a_failed_task_whose_worker_still_runs(
    queue_dir: Path, live_worker: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A task set failed with its live worker's pid still on record (an
    older runner's restart, or any other producer) is not dispatched."""
    write_state_atomic(
        TaskState(task_id=_TASK, status="failed", pid=_PID, log_path=str(live_worker)),
        state_path_for(queue_dir, _TASK),
    )
    with caplog.at_level(logging.WARNING):
        called, slots = _tick(queue_dir)

    assert called == []
    assert slots == {}
    _assert_parked(queue_dir, live_worker)
    assert (
        f"refusing to dispatch task {_TASK}: its worker pid={_PID} is still running "
        f"(log={live_worker}); parked possibly_hung (stop_reason=worker_still_running) "
        "so it is not dispatched a second time"
    ) in _warnings(caplog)


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(None, id="no-state"),
        pytest.param(TaskState(task_id=_TASK, status="pending"), id="pending"),
        pytest.param(
            TaskState(task_id=_TASK, status="failed", stop_reason="orphaned_by_supervisor_restart"),
            id="failed-without-pid",
        ),
    ],
)
def test_backstop_refuses_a_task_whose_unrecorded_worker_writes_its_log(
    queue_dir: Path, live_worker: Path, state: TaskState | None
) -> None:
    """No state records the worker (its pid was never written, or its state
    was lost), so the selector admits the task. The backstop finds the
    worker by its log, parks the task with it on record, and spawns nothing."""
    if state is not None:
        write_state_atomic(state, state_path_for(queue_dir, _TASK))

    called, _slots = _tick(queue_dir)

    assert called == []
    parked = _assert_parked(queue_dir, live_worker)
    # The found worker's own attempt and start: its log is attempt-1, and
    # the fake process started 30 minutes before now.
    assert parked.attempts == 1
    assert parked.last_started_at == _NOW - timedelta(minutes=30)


def test_backstop_dispatches_with_the_operators_override(
    queue_dir: Path, live_worker: Path
) -> None:
    write_state_atomic(
        TaskState(task_id=_TASK, status="failed", pid=_PID, log_path=str(live_worker)),
        state_path_for(queue_dir, _TASK),
    )
    with patch(
        "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None
    ) as dispatch:
        orch_mod._dispatch_one_safely(
            Task(id=_TASK, title="t", prompt="p"),
            queue_dir,
            _settings(),
            FakeClock(_NOW),
            "claude",
            "",
            None,
            "default",
            allow_live_worker=True,
        )
    dispatch.assert_called_once()


def test_backstop_dispatches_when_no_worker_runs(queue_dir: Path, live_worker: Path) -> None:
    """The worker exited: nothing holds the task back."""
    with (
        patch.object(dispatcher_mod, "_pid_alive", lambda _pid: False),
        patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None
        ) as dispatch,
    ):
        orch_mod._dispatch_one_safely(
            Task(id=_TASK, title="t", prompt="p"),
            queue_dir,
            _settings(),
            FakeClock(_NOW),
            "claude",
            "",
            None,
            "default",
        )
    dispatch.assert_called_once()


def test_dispatch_gets_the_park_callback(queue_dir: Path) -> None:
    """dispatch() parks a worker it cannot stop after its loop failed, and
    reports that park through the same callback as the backstop's."""

    def _on_park(_state: TaskState, _why: str) -> None:
        raise AssertionError("not called here")

    with patch(
        "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None
    ) as dispatch:
        orch_mod._dispatch_one_safely(
            Task(id=_TASK, title="t", prompt="p"),
            queue_dir,
            _settings(),
            FakeClock(_NOW),
            "claude",
            "",
            None,
            "default",
            on_park=_on_park,
        )
    assert dispatch.call_args.kwargs["on_park"] is _on_park


# ---------------------------------------------------------------------------
# Producers: startup reconciliation and the corrupt-state quarantine
# ---------------------------------------------------------------------------


def test_untracked_worker_is_parked_at_restart_and_not_dispatched(
    queue_dir: Path, live_worker: Path
) -> None:
    """``UNTRACKED-PID``: the running state has no pid because writing it
    failed. reconcile_orphans finds the worker by its log and parks the
    task with that pid instead of setting it failed; the next tick
    dispatches nothing."""
    write_state_atomic(
        TaskState(task_id=_TASK, status="running", attempts=1, last_started_at=_NOW),
        state_path_for(queue_dir, _TASK),
    )

    _snap, demoted, parked = reconcile_orphans(
        queue_dir, SupervisorSnapshot(state=SupervisorState.IDLE, since=_NOW)
    )
    called, _slots = _tick(queue_dir)

    assert demoted == []
    assert parked == [ParkedWorker(_TASK, _PID, str(live_worker), "and was not adopted")]
    assert called == []
    _assert_parked(queue_dir, live_worker)


def _corrupt(queue_dir: Path, head: str) -> None:
    """A running task's state file whose head is readable and whose tail is
    garbage, as a write cut short leaves it."""
    state_path_for(queue_dir, _TASK).write_text(head + "runs:\n- [unterminated\n  ]: {\n")


def test_quarantine_finds_a_worker_by_its_salvaged_pid_alone(
    queue_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another Linux user's worker: its stdout cannot be read, so no search
    of the logs finds it. The pid and start time read from the corrupt
    file's head do, and the task is parked with that worker."""
    log = _log(queue_dir)
    started = _NOW - timedelta(minutes=30)
    monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda pid: pid == _PID)
    monkeypatch.setattr(
        dispatcher_mod,
        "_PROC_ROOT",
        fake_proc(tmp_path / "proc", _PID, started=started, boot=_NOW - timedelta(days=1)),
    )
    _corrupt(
        queue_dir,
        f"task_id: {_TASK}\nstatus: running\nlast_started_at: '{started.isoformat()}'\n"
        f"pid: {_PID}\nlog_path: {log}\n",
    )

    results = quarantine_corrupt_state_files(queue_dir, now=_NOW)

    assert [(r.task_id, r.preserved_status) for r in results] == [(_TASK, "possibly_hung")]
    _assert_parked(queue_dir, log)


@pytest.mark.parametrize(
    "bad_line",
    [
        "last_started_at: '2026-13-45T99:00:00Z'",  # parses, but not a time
        "attempts: -3",  # a number TaskState refuses
        "log_path: [unterminated",  # not YAML
    ],
)
def test_quarantine_keeps_the_salvaged_pid_past_a_bad_line(
    queue_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_line: str
) -> None:
    """One unreadable worker field costs that field, not the pid: the worker
    (another user's, found by its pid alone) is still parked."""
    log = _log(queue_dir)
    monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda pid: pid == _PID)
    monkeypatch.setattr(
        dispatcher_mod,
        "_PROC_ROOT",
        fake_proc(
            tmp_path / "proc",
            _PID,
            started=_NOW - timedelta(minutes=30),
            boot=_NOW - timedelta(days=1),
        ),
    )
    _corrupt(queue_dir, f"task_id: {_TASK}\nstatus: running\n{bad_line}\npid: {_PID}\n")

    results = quarantine_corrupt_state_files(queue_dir, now=_NOW)

    assert [(r.task_id, r.preserved_status) for r in results] == [(_TASK, "possibly_hung")]
    state = load_state(state_path_for(queue_dir, _TASK))
    assert (state.status, state.pid) == ("possibly_hung", _PID)
    assert log.exists()


@pytest.mark.parametrize("pid_on_record", [True, False])
def test_quarantine_parks_a_task_whose_worker_still_runs(
    queue_dir: Path, live_worker: Path, pid_on_record: bool
) -> None:
    """The quarantine would revert the task to pending. Its worker still
    runs, found by the pid in the readable head or, without one, by its
    log, so the task is parked with that worker instead, and the next tick
    dispatches nothing."""
    head = f"schema_version: 2\ntask_id: {_TASK}\nstatus: running\nattempts: 1\n"
    if pid_on_record:
        head += f"pid: {_PID}\nlog_path: {live_worker}\n"
    _corrupt(queue_dir, head)

    results = quarantine_corrupt_state_files(queue_dir, now=_NOW)
    called, _slots = _tick(queue_dir)

    assert [(r.task_id, r.preserved_status) for r in results] == [(_TASK, "possibly_hung")]
    assert called == []
    parked = _assert_parked(queue_dir, live_worker)
    assert parked.error == (
        f"worker pid={_PID} is still running and its state file was unreadable; "
        "parked so the task is not dispatched again while it runs"
    )


def test_quarantine_parks_the_worker_with_the_backend_that_started_it(
    queue_dir: Path, live_worker: Path
) -> None:
    """A worker of another backend writes another stream format: the parked state
    keeps the backend read from the corrupt file's head, so adoption reads the log
    with its parser."""
    _corrupt(
        queue_dir,
        f"schema_version: 2\ntask_id: {_TASK}\nstatus: running\nbackend: recording\n"
        f"attempts: 1\npid: {_PID}\nlog_path: {live_worker}\n",
    )

    quarantine_corrupt_state_files(queue_dir, now=_NOW)

    parked = _assert_parked(queue_dir, live_worker)
    assert parked.backend == "recording"


def test_quarantine_parks_a_claude_worker_without_a_backend_key(
    queue_dir: Path, live_worker: Path
) -> None:
    _corrupt(
        queue_dir,
        f"schema_version: 2\ntask_id: {_TASK}\nstatus: running\nattempts: 1\n"
        f"pid: {_PID}\nlog_path: {live_worker}\n",
    )
    quarantine_corrupt_state_files(queue_dir, now=_NOW)
    assert _assert_parked(queue_dir, live_worker).backend is None


def test_a_written_state_has_its_backend_in_the_head_the_salvage_reads(queue_dir: Path) -> None:
    """The salvage reads the first lines of the file; what the runner writes puts the
    backend there, whatever the state holds below it."""
    write_state_atomic(
        TaskState(
            task_id=_TASK,
            status="running",
            backend="recording",
            pid=_PID,
            error="x" * 50,
            deferred_reason="y\n" * 40,
        ),
        state_path_for(queue_dir, _TASK),
    )
    path = state_path_for(queue_dir, _TASK)
    path.write_text(path.read_text() + "runs:\n- [unterminated\n  ]: {\n")
    assert salvage_backend(path) == "recording"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("task_id: t\nstatus: running\n", None),
        ("task_id: t\nbackend: agy\n", "agy"),
        ("task_id: t\nbackend: [unterminated\n", None),
        ("task_id: t\nbackend: 3\n", None),
    ],
    ids=["none-recorded", "agy", "unreadable-line", "not-a-name"],
)
def test_salvage_backend_reads_a_name_or_nothing(
    queue_dir: Path, text: str, expected: str | None
) -> None:
    path = state_path_for(queue_dir, _TASK)
    path.write_text(text)
    assert salvage_backend(path) == expected


def test_salvage_backend_of_a_missing_file_is_none(queue_dir: Path) -> None:
    assert salvage_backend(state_path_for(queue_dir, "ghost")) is None


def test_backstop_parks_a_live_worker_of_an_unreadable_state_with_its_backend(
    queue_dir: Path, live_worker: Path
) -> None:
    """The pre-spawn backstop builds a fresh state when the file does not parse; the
    worker it finds by its log is parked with the backend the file's head names."""
    _corrupt(
        queue_dir,
        f"schema_version: 2\ntask_id: {_TASK}\nstatus: running\nbackend: recording\nattempts: 1\n",
    )
    with patch(
        "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None
    ) as dispatch:
        orch_mod._dispatch_one_safely(
            Task(id=_TASK, title="t", prompt="p"),
            queue_dir,
            _settings(),
            FakeClock(_NOW),
            "claude",
            "",
            None,
            "default",
        )
    dispatch.assert_not_called()
    assert _assert_parked(queue_dir, live_worker).backend == "recording"


def test_quarantine_still_reverts_a_task_whose_worker_is_gone(
    queue_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda _pid: False)
    _corrupt(queue_dir, f"task_id: {_TASK}\nstatus: running\npid: {_PID}\n")

    results = quarantine_corrupt_state_files(queue_dir, now=_NOW)

    assert [(r.task_id, r.preserved_status) for r in results] == [(_TASK, None)]
    assert not state_path_for(queue_dir, _TASK).exists()


# ---------------------------------------------------------------------------
# queue force-dispatch
# ---------------------------------------------------------------------------


def test_force_dispatch_cli_refuses_a_live_worker(queue_dir: Path, live_worker: Path) -> None:
    from claude_task_runner.cli.queue_cmd import app

    write_state_atomic(
        TaskState(task_id=_TASK, status="failed", pid=_PID, log_path=str(live_worker)),
        state_path_for(queue_dir, _TASK),
    )
    with (
        patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=False),
        patch("claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously") as sync,
    ):
        result = CliRunner().invoke(
            app, ["force-dispatch", _TASK, "--queue", str(queue_dir), "--json"]
        )

    assert result.exit_code == 2
    assert json.loads(result.stdout) == {
        "ok": False,
        "error": (
            f"task {_TASK}: its worker pid={_PID} is still running (log={live_worker}); "
            "a second worker would share its worktree. Pass --allow-live-worker to "
            "dispatch anyway"
        ),
        "pid": _PID,
    }
    sync.assert_not_called()


def test_force_dispatch_cli_override_reaches_both_paths(queue_dir: Path, live_worker: Path) -> None:
    from claude_task_runner.cli.queue_cmd import app

    write_state_atomic(
        TaskState(task_id=_TASK, status="failed", pid=_PID, log_path=str(live_worker)),
        state_path_for(queue_dir, _TASK),
    )
    done = TaskState(task_id=_TASK, status="completed", attempts=1, stop_reason="end_turn")
    with (
        patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=False),
        patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously", return_value=done
        ) as sync,
    ):
        result = CliRunner().invoke(
            app,
            ["force-dispatch", _TASK, "--queue", str(queue_dir), "--allow-live-worker", "--json"],
        )
    assert result.exit_code == 0, result.stdout
    assert sync.call_args.kwargs["allow_live_worker"] is True

    with patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=True):
        result = CliRunner().invoke(
            app,
            [
                "force-dispatch",
                _TASK,
                "--queue",
                str(queue_dir),
                "--allow-live-worker",
                "--wait-seconds",
                "0",
            ],
        )
    assert result.exit_code == 0, result.stdout
    assert [r.allow_live_worker for r in fd_mod.list_requests(queue_dir)] == [True]


@pytest.mark.parametrize("allow", [False, True])
def test_supervisor_honours_a_force_request_only_with_the_override(
    queue_dir: Path, live_worker: Path, allow: bool
) -> None:
    write_state_atomic(
        TaskState(task_id=_TASK, status="failed", pid=_PID, log_path=str(live_worker)),
        state_path_for(queue_dir, _TASK),
    )
    fd_mod.write_request(queue_dir, _TASK, allow_live_worker=allow)
    slots: dict[str, DispatchSlot] = {}
    with patch(
        "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None
    ) as dispatch:
        n = fd_mod.tick_consume(
            queue_dir=queue_dir, settings=_settings(), clock=FakeClock(_NOW), in_flight_slots=slots
        )
        for slot in slots.values():
            slot.thread.join(timeout=5)

    assert not fd_mod.request_path(queue_dir, _TASK).exists()
    assert n == (1 if allow else 0)
    assert dispatch.call_count == (1 if allow else 0)


def test_synchronous_force_dispatch_refuses_a_live_worker(
    queue_dir: Path, live_worker: Path
) -> None:
    write_state_atomic(
        TaskState(task_id=_TASK, status="failed", pid=_PID, log_path=str(live_worker)),
        state_path_for(queue_dir, _TASK),
    )
    with pytest.raises(fd_mod.ForceDispatchError, match=f"its worker pid={_PID} is still running"):
        fd_mod.dispatch_synchronously(
            task_id=_TASK, queue_dir=queue_dir, settings=_settings(), clock=FakeClock(_NOW)
        )


# ---------------------------------------------------------------------------
# A parked worker: force-dispatch names it and how to release it
# ---------------------------------------------------------------------------


def _parked(queue_dir: Path, log: Path) -> None:
    write_state_atomic(
        dispatcher_mod.park_live_worker(
            TaskState(task_id=_TASK, status="running", attempts=1, pid=_PID, log_path=str(log)),
            why="and was not adopted by this supervisor",
        ),
        state_path_for(queue_dir, _TASK),
    )


_PARKED_MESSAGE = (
    f"task {_TASK}: its worker pid={_PID} is still running, parked possibly_hung "
    "(worker_still_running); a second worker would share its worktree. It is released, "
    "and its run recorded, when it exits or reaches its duration cap; to release it "
    f"sooner, kill -TERM -{_PID} (its process group) and the supervisor records the run "
    "within a tick"
)


@pytest.mark.parametrize("override", [[], ["--allow-live-worker"]])
def test_force_dispatch_cli_refuses_a_parked_worker_even_with_the_override(
    queue_dir: Path, live_worker: Path, override: list[str]
) -> None:
    from claude_task_runner.cli.queue_cmd import app

    _parked(queue_dir, live_worker)
    with (
        patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=False),
        patch("claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously") as sync,
    ):
        result = CliRunner().invoke(
            app, ["force-dispatch", _TASK, "--queue", str(queue_dir), "--json", *override]
        )

    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"ok": False, "error": _PARKED_MESSAGE, "pid": _PID}
    sync.assert_not_called()


def test_supervisor_drops_a_force_request_for_a_parked_worker(
    queue_dir: Path, live_worker: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _parked(queue_dir, live_worker)
    fd_mod.write_request(queue_dir, _TASK, allow_live_worker=True)
    slots: dict[str, DispatchSlot] = {}
    with (
        caplog.at_level(logging.WARNING),
        patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None
        ) as dispatch,
    ):
        n = fd_mod.tick_consume(
            queue_dir=queue_dir, settings=_settings(), clock=FakeClock(_NOW), in_flight_slots=slots
        )

    assert (n, slots, dispatch.call_count) == (0, {}, 0)
    assert not fd_mod.request_path(queue_dir, _TASK).exists()
    assert f"force-dispatch: {_PARKED_MESSAGE}; dropping request" in _warnings(caplog)


def test_synchronous_force_dispatch_refuses_a_parked_worker(
    queue_dir: Path, live_worker: Path
) -> None:
    _parked(queue_dir, live_worker)
    with pytest.raises(fd_mod.ForceDispatchError) as exc_info:
        fd_mod.dispatch_synchronously(
            task_id=_TASK,
            queue_dir=queue_dir,
            settings=_settings(),
            clock=FakeClock(_NOW),
            allow_live_worker=True,
        )
    assert str(exc_info.value) == _PARKED_MESSAGE
