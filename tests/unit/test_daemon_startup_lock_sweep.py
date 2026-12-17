"""A supervisor start removes the state lock files whose state is gone
(``queue.store.remove_orphan_state_locks``), and keeps the others."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_settings
from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import (
    queue_runtime_dir,
    state_lock_path,
    state_path_for,
    state_write_lock,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.supervisor import daemon as daemon_mod
from claude_task_runner.supervisor.daemon import start_daemon
from claude_task_runner.usage.models import UsageReading, WindowReading
from claude_task_runner.usage.source import FakeUsageSource

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _reading() -> UsageReading:
    window = WindowReading(
        utilization_pct=10, resets_at_raw="x", resets_at=NOW + timedelta(hours=5)
    )
    return UsageReading(captured_at=NOW, five_hour=window, seven_day=window)


def test_a_start_removes_the_lock_files_of_states_that_are_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    monkeypatch.setattr(
        "claude_task_runner.supervisor.pidfile.global_lock_path", lambda: tmp_path / "lock"
    )
    monkeypatch.setattr(orch_mod, "tick_dispatch", lambda **kw: kw["snapshot"])
    monkeypatch.setattr(fd_mod, "tick_consume", lambda **kw: None)
    monkeypatch.setattr(daemon_mod, "sleep_for_next_poll", lambda **kw: None)
    kept, gone = state_path_for(qd, "kept"), state_path_for(qd, "gone")
    write_state_atomic(TaskState(task_id="kept", status="completed"), kept)
    for path in (kept, gone):
        with state_write_lock(path):
            pass

    with caplog.at_level(logging.INFO, logger="claude_task_runner.supervisor.daemon"):
        start_daemon(
            queue_dir=qd,
            settings=load_settings(None),
            source=FakeUsageSource([_reading()]),
            pending_count_fn=lambda: 0,
            in_flight_count_fn=lambda: 0,
            clock=FakeClock(NOW),
            install_signal_handlers=False,
            max_ticks=1,
        )

    assert state_lock_path(kept).exists()
    assert not state_lock_path(gone).exists()
    assert "removed 1 lock file(s) of state files that are gone: ['gone.yaml.lock']" in [
        r.getMessage() for r in caplog.records
    ]
