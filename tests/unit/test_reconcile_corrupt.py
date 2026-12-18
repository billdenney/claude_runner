"""Tests for the corrupt-state-file quarantine (ADR-0028).

A ``TaskState`` YAML left unparseable by a crash / power-loss mid-write
is silently skipped by every recovery sweep, wedging the task forever (a
"corrupt-state zombie"). :func:`quarantine_corrupt_state_files` moves the
file into ``state/.corrupt/`` so the task reverts to pending and
re-dispatches; a salvageable ``completed`` status is preserved.
"""

from __future__ import annotations

import errno
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.queue.schema import RunRecord, TaskState
from claude_task_runner.queue.store import (
    QueueSchemaError,
    load_state,
    queue_runtime_dir,
    state_dir,
    state_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.supervisor.reconcile_corrupt import (
    CORRUPT_DIRNAME,
    CORRUPT_STOP_REASON,
    quarantine_corrupt_state_files,
)

_NOW = datetime(2026, 6, 29, 1, 30, tzinfo=UTC)

# A faithful copy of the corruption observed in the wild: valid top-level
# scalar fields (so the real status is recoverable), then a stale
# multi-line-string fragment wedged before ``runs:`` — exactly what a
# truncation-less rewrite of a shorter ``error:`` leaves behind. The lone
# ``:`` in the fragment is what makes PyYAML raise "mapping values are not
# allowed here".
_CORRUPT_TEMPLATE = """\
schema_version: 2
task_id: {task_id}
status: {status}
session_id: null
session_account: null
attempts: 0
resume_attempts: 0
last_started_at: null
last_finished_at: null
last_heartbeat_at: null
stop_reason: null
error: null
  \\ \\u2014 input awaits re-acquisition: /home/u/papers/{task_id}.pdf"
runs: []
"""


def _queue(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    state_dir(qd).mkdir(parents=True, exist_ok=True)
    return qd


def _seed_valid(qd: Path, task_id: str, *, status: str = "pending") -> None:
    write_state_atomic(TaskState(task_id=task_id, status=status), state_path_for(qd, task_id))


def _seed_corrupt(qd: Path, task_id: str, *, status: str = "pending") -> Path:
    p = state_path_for(qd, task_id)
    p.write_text(_CORRUPT_TEMPLATE.format(task_id=task_id, status=status), encoding="utf-8")
    return p


def test_corrupt_template_is_actually_unparseable(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-bad")
    with pytest.raises(QueueSchemaError):
        load_state(p)


def test_clean_state_dir_is_noop(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    _seed_valid(qd, "t-ok-1")
    _seed_valid(qd, "t-ok-2", status="completed")
    results = quarantine_corrupt_state_files(qd, now=_NOW)
    assert results == []
    # both valid files still present and parseable
    assert load_state(state_path_for(qd, "t-ok-1")).status == "pending"
    assert load_state(state_path_for(qd, "t-ok-2")).status == "completed"
    assert not (state_dir(qd) / CORRUPT_DIRNAME).exists()


def test_corrupt_pending_reverts_to_pending(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    _seed_corrupt(qd, "t-bad", status="pending")
    results = quarantine_corrupt_state_files(qd, now=_NOW)

    assert len(results) == 1
    assert results[0].task_id == "t-bad"
    assert results[0].preserved_status is None
    # original gone from the state dir => no-state == pending == dispatchable
    assert not state_path_for(qd, "t-bad").exists()
    # quarantined copy preserved for forensics
    corrupt_dir = state_dir(qd) / CORRUPT_DIRNAME
    parked = list(corrupt_dir.glob("t-bad.*.yaml"))
    assert len(parked) == 1
    assert "input awaits re-acquisition" in parked[0].read_text()


def test_corrupt_completed_is_salvaged(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    _seed_corrupt(qd, "t-done", status="completed")
    results = quarantine_corrupt_state_files(qd, now=_NOW)

    assert len(results) == 1
    assert results[0].preserved_status == "completed"
    # a fresh VALID state replaced the corrupt one, preserving completion
    sp = state_path_for(qd, "t-done")
    assert sp.exists()
    rebuilt = load_state(sp)
    assert rebuilt.status == "completed"
    assert rebuilt.stop_reason == CORRUPT_STOP_REASON
    # and the corrupt original is quarantined
    assert list((state_dir(qd) / CORRUPT_DIRNAME).glob("t-done.*.yaml"))


def test_corrupt_failed_reverts_to_pending_not_preserved(tmp_path: Path) -> None:
    # Only ``completed`` is salvaged; a corrupt ``failed`` reverts to
    # pending (re-dispatch is harmless / desirable after corruption).
    qd = _queue(tmp_path)
    _seed_corrupt(qd, "t-failed", status="failed")
    results = quarantine_corrupt_state_files(qd, now=_NOW)
    assert results[0].preserved_status is None
    assert not state_path_for(qd, "t-failed").exists()


def test_mixed_dir_only_corrupt_files_touched(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    _seed_valid(qd, "t-ok", status="running")
    _seed_corrupt(qd, "t-bad-1")
    _seed_corrupt(qd, "t-bad-2")
    results = quarantine_corrupt_state_files(qd, now=_NOW)

    assert {r.task_id for r in results} == {"t-bad-1", "t-bad-2"}
    # the valid file is untouched
    assert load_state(state_path_for(qd, "t-ok")).status == "running"


def test_idempotent_second_pass_is_noop(tmp_path: Path) -> None:
    # The quarantine dir is a dot-subdir; list_state_files globs *.yaml
    # non-recursively, so a re-run must NOT re-scan parked files.
    qd = _queue(tmp_path)
    _seed_corrupt(qd, "t-bad")
    first = quarantine_corrupt_state_files(qd, now=_NOW)
    assert len(first) == 1
    second = quarantine_corrupt_state_files(qd, now=_NOW)
    assert second == []
    # still exactly one parked copy (not re-quarantined)
    assert len(list((state_dir(qd) / CORRUPT_DIRNAME).glob("t-bad.*.yaml"))) == 1


def test_repeat_corruption_same_task_keeps_both_copies(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    _seed_corrupt(qd, "t-bad")
    quarantine_corrupt_state_files(qd, now=_NOW)
    # task re-dispatches, corrupts again at the same wall-clock stamp
    _seed_corrupt(qd, "t-bad")
    quarantine_corrupt_state_files(qd, now=_NOW)
    parked = list((state_dir(qd) / CORRUPT_DIRNAME).glob("t-bad.*.yaml"))
    assert len(parked) == 2  # unique-suffix collision avoidance


@pytest.mark.parametrize("pid", [2**31, 10**20], ids=["2**31", "10**20"])
def test_a_pid_no_process_can_have_is_quarantined(tmp_path: Path, pid: int) -> None:
    """A running state recording a pid above the C ``pid_t`` maximum fails
    to load (``os.kill`` would raise ``OverflowError`` on it), so it is
    quarantined like any corrupt state, and the task reverts to pending."""
    qd = _queue(tmp_path)
    p = state_path_for(qd, "t-pid")
    write_state_atomic(TaskState(task_id="t-pid", status="running", pid=4242), p)
    p.write_text(p.read_text().replace("pid: 4242\n", f"pid: {pid}\n"), encoding="utf-8")
    original = p.read_bytes()

    results = quarantine_corrupt_state_files(qd, now=_NOW)

    assert [(r.task_id, r.preserved_status) for r in results] == [("t-pid", None)]
    assert not p.exists()
    assert Path(results[0].quarantined_path).read_bytes() == original


def test_a_completed_state_with_such_a_run_pid_keeps_completed(tmp_path: Path) -> None:
    """A run record's pid has the same bound; a completed task whose history
    holds one is quarantined with its completion preserved, and only that:
    the rebuilt state has no runs and no session id."""
    qd = _queue(tmp_path)
    p = state_path_for(qd, "t-run-pid")
    run = RunRecord(
        attempt=1, started_at=_NOW, finished_at=_NOW, stop_reason="end_turn", duration_s=1, pid=4242
    )
    write_state_atomic(
        TaskState(task_id="t-run-pid", status="completed", session_id="sess-1", runs=[run]), p
    )
    p.write_text(p.read_text().replace("pid: 4242\n", f"pid: {10**20}\n"), encoding="utf-8")
    original = p.read_bytes()

    results = quarantine_corrupt_state_files(qd, now=_NOW)

    assert [(r.task_id, r.preserved_status) for r in results] == [("t-run-pid", "completed")]
    assert load_state(p) == TaskState(
        task_id="t-run-pid", status="completed", stop_reason=CORRUPT_STOP_REASON
    )
    assert Path(results[0].quarantined_path).read_bytes() == original


def test_the_rebuilt_state_replaces_the_file_before_it_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task is never left without a state file while one is being worked out: the
    replacement is written over the corrupt file, which a copy in the quarantine dir has
    already kept."""
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-done", status="completed")
    seen: list[tuple[bool, list[str]]] = []
    real = rc.write_state_atomic

    def spy(state: TaskState, path: Path) -> None:
        seen.append(
            (path.exists(), sorted(f.name for f in (state_dir(qd) / CORRUPT_DIRNAME).glob("*")))
        )
        real(state, path)

    monkeypatch.setattr(rc, "write_state_atomic", spy)
    quarantine_corrupt_state_files(qd, now=_NOW)
    [(existed, kept)] = seen
    assert existed is True
    assert len(kept) == 1 and kept[0].startswith("t-done.")
    assert load_state(p).status == "completed"


def test_a_rebuilt_state_that_cannot_be_written_reverts_the_task_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-done", status="completed")

    def full_disk(state: TaskState, path: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rc, "write_state_atomic", full_disk)
    with caplog.at_level("ERROR"):
        results = quarantine_corrupt_state_files(qd, now=_NOW)
    assert [(r.task_id, r.preserved_status) for r in results] == [("t-done", None)]
    assert not p.exists()
    assert "could not write t-done's rebuilt state" in caplog.text
    assert len(list((state_dir(qd) / CORRUPT_DIRNAME).glob("t-done.*"))) == 1


@pytest.fixture(autouse=True)
def _nothing_logged_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    monkeypatch.setattr(rc, "_STUCK_LOGGED", {})


def test_a_failed_look_for_the_worker_keeps_the_file_for_the_next_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The worker may be running: the file is not retired (the task would read as pending with
    it running), nothing is copied, and the next scan looks again."""
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-bad")
    original = p.read_bytes()

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("proc is unreadable")

    monkeypatch.setattr(rc, "_live_worker_state", boom)
    with caplog.at_level("ERROR"):
        assert quarantine_corrupt_state_files(qd, now=_NOW) == []
        assert quarantine_corrupt_state_files(qd, now=_NOW) == []
    assert p.read_bytes() == original
    assert not (state_dir(qd) / CORRUPT_DIRNAME).exists()  # no copy per scan
    assert "could not look for t-bad's worker" in caplog.text
    assert "kept and looked at again on the next scan" in caplog.text


def test_the_next_scan_deals_with_it_once_the_look_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-bad")
    real = rc._live_worker_state

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("proc is unreadable")

    monkeypatch.setattr(rc, "_live_worker_state", boom)
    assert quarantine_corrupt_state_files(qd, now=_NOW) == []
    monkeypatch.setattr(rc, "_live_worker_state", real)
    assert [r.task_id for r in quarantine_corrupt_state_files(qd, now=_NOW)] == ["t-bad"]
    assert not p.exists()


def test_a_live_workers_state_that_cannot_be_written_keeps_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The claim's own scenario: a worker is found, its state cannot be recorded, and the file
    stays, so the task does not read as pending while that worker runs."""
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-live")
    original = p.read_bytes()
    parked = TaskState(task_id="t-live", status="possibly_hung", pid=4242)
    monkeypatch.setattr(rc, "_live_worker_state", lambda *a, **k: parked)

    def full_disk(state: TaskState, path: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rc, "write_state_atomic", full_disk)
    with caplog.at_level("ERROR"):
        assert quarantine_corrupt_state_files(qd, now=_NOW) == []
    assert p.read_bytes() == original
    assert list((state_dir(qd) / CORRUPT_DIRNAME).glob("t-live.*")) == []  # the copy is dropped
    assert "although its worker pid=4242 runs" in caplog.text


def test_a_copy_that_fails_leaves_the_corrupt_file_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.supervisor import reconcile_corrupt as rc

    qd = _queue(tmp_path)
    p = _seed_corrupt(qd, "t-bad")

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(rc.shutil, "copy2", refuse)
    assert quarantine_corrupt_state_files(qd, now=_NOW) == []
    assert p.exists()


def test_the_first_of_two_worker_lines_is_the_one_salvaged() -> None:
    from claude_task_runner.supervisor.reconcile_corrupt import _salvage_worker

    got = _salvage_worker("task_id: t\npid: 2000\nattempts: 2\npid: 1000\nattempts: 1\n")
    assert got == {"pid": 2000, "attempts": 2}


class TestAFileThatStaysStuckIsLoggedOnceAnHour:
    """The scan runs every tick: the same reason for the same file is one ERROR, not one per
    tick, and the file is kept and looked at on every scan all the same."""

    @pytest.fixture
    def stuck(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path, dict[str, Any]]:
        from claude_task_runner.supervisor import reconcile_corrupt as rc

        qd = _queue(tmp_path)
        path = _seed_corrupt(qd, "t-bad")
        why: dict[str, Any] = {"exc": RuntimeError("proc is unreadable")}

        def boom(*args: object, **kwargs: object) -> None:
            raise why["exc"]

        monkeypatch.setattr(rc, "_live_worker_state", boom)
        return qd, path, why

    @staticmethod
    def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]

    def test_the_same_reason_is_one_error_within_the_hour_and_the_file_is_kept(
        self,
        stuck: tuple[Path, Path, dict[str, Any]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        qd, path, _ = stuck
        original = path.read_bytes()
        with caplog.at_level("ERROR"):
            for minutes in (0, 1, 2, 30, 59):
                when = _NOW + timedelta(minutes=minutes)
                assert quarantine_corrupt_state_files(qd, now=when) == []
                assert path.read_bytes() == original
        assert len(self._errors(caplog)) == 1
        assert "could not look for t-bad's worker (proc is unreadable)" in self._errors(caplog)[0]

    def test_it_is_logged_again_once_an_hour_later(
        self, stuck: tuple[Path, Path, dict[str, Any]], caplog: pytest.LogCaptureFixture
    ) -> None:
        qd, _, _ = stuck
        with caplog.at_level("ERROR"):
            for minutes in (0, 59, 60, 61, 119, 120):
                quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=minutes))
        assert len(self._errors(caplog)) == 3  # at 0, 60 and 120 minutes

    def test_a_message_that_varies_does_not_defeat_the_throttle(
        self, stuck: tuple[Path, Path, dict[str, Any]], caplog: pytest.LogCaptureFixture
    ) -> None:
        """The key is the kind of failure, the exception's type and its errno; the text (a pid, a
        counter, a timestamp) is in the line and not in the key."""
        qd, _, why = stuck
        with caplog.at_level("ERROR"):
            for minute in range(5):
                why["exc"] = RuntimeError(f"proc {1000 + minute} is unreadable")
                quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=minute))
        errors = self._errors(caplog)
        assert len(errors) == 1
        assert "proc 1000 is unreadable" in errors[0]  # the full text of the first

    def test_another_type_of_failure_is_logged_at_once(
        self, stuck: tuple[Path, Path, dict[str, Any]], caplog: pytest.LogCaptureFixture
    ) -> None:
        qd, _, why = stuck
        with caplog.at_level("ERROR"):
            quarantine_corrupt_state_files(qd, now=_NOW)
            why["exc"] = ValueError("no such process table")
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=1))
        errors = self._errors(caplog)
        assert len(errors) == 2
        assert "proc is unreadable" in errors[0]
        assert "no such process table" in errors[1]

    def test_another_errno_is_logged_at_once_and_the_same_one_is_not(
        self, stuck: tuple[Path, Path, dict[str, Any]], caplog: pytest.LogCaptureFixture
    ) -> None:
        """Only the errno differs: EIO and ENOSPC are both a plain ``OSError`` (an errno such as
        EACCES makes a ``PermissionError``, whose type alone would tell them apart)."""
        qd, _, why = stuck
        assert type(OSError(errno.EIO, "x")) is type(OSError(errno.ENOSPC, "x")) is OSError
        with caplog.at_level("ERROR"):
            for minute, number in enumerate((errno.EIO, errno.EIO, errno.ENOSPC, errno.ENOSPC)):
                why["exc"] = OSError(number, f"error {number} at {minute}")
                quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=minute))
        assert len(self._errors(caplog)) == 2  # EIO once, then ENOSPC once

    def test_the_kind_of_reason_is_part_of_the_key(
        self,
        stuck: tuple[Path, Path, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The same exception type for a different step (the look, then the copy) is another line."""
        import shutil

        qd, _, why = stuck
        with caplog.at_level("ERROR"):
            why["exc"] = OSError(13, "denied")
            quarantine_corrupt_state_files(qd, now=_NOW)
            from claude_task_runner.supervisor import reconcile_corrupt as rc

            monkeypatch.setattr(rc, "_live_worker_state", lambda *a, **k: None)

            def no_copy(*args: object, **kwargs: object) -> None:
                raise OSError(13, "denied")

            monkeypatch.setattr(shutil, "copy2", no_copy)
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=1))
        errors = self._errors(caplog)
        assert len(errors) == 2
        assert "could not look for" in errors[0]
        assert "FAILED to copy" in errors[1]

    def test_a_clock_that_steps_back_logs_at_once_instead_of_staying_muted(
        self, stuck: tuple[Path, Path, dict[str, Any]], caplog: pytest.LogCaptureFixture
    ) -> None:
        qd, _, _ = stuck
        with caplog.at_level("ERROR"):
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(hours=5))
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(hours=5, minutes=1))
            quarantine_corrupt_state_files(qd, now=_NOW)  # five hours earlier: due
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=1))  # muted again
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=61))  # an hour later
        assert len(self._errors(caplog)) == 3

    def test_a_file_that_is_dealt_with_and_then_sticks_again_is_logged_as_the_first(
        self,
        stuck: tuple[Path, Path, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from claude_task_runner.supervisor import reconcile_corrupt as rc

        qd, path, _ = stuck
        failing = rc._live_worker_state  # the fixture's, which raises
        with caplog.at_level("ERROR"):
            quarantine_corrupt_state_files(qd, now=_NOW)
            monkeypatch.setattr(rc, "_live_worker_state", lambda *a, **k: None)
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=1))
            assert not path.exists()  # dealt with
            _seed_corrupt(qd, "t-bad")
            monkeypatch.setattr(rc, "_live_worker_state", failing)
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=2))
        assert len(self._errors(caplog)) == 2

    def test_two_files_are_throttled_separately(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from claude_task_runner.supervisor import reconcile_corrupt as rc

        qd = _queue(tmp_path)
        _seed_corrupt(qd, "t-a")
        _seed_corrupt(qd, "t-b")

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("proc is unreadable")

        monkeypatch.setattr(rc, "_live_worker_state", boom)
        with caplog.at_level("ERROR"):
            quarantine_corrupt_state_files(qd, now=_NOW)
            quarantine_corrupt_state_files(qd, now=_NOW + timedelta(minutes=1))
        assert sorted(self._errors(caplog)) == sorted(
            [
                "corrupt-state quarantine: could not look for t-a's worker (proc is unreadable); "
                "the file is kept and looked at again on the next scan",
                "corrupt-state quarantine: could not look for t-b's worker (proc is unreadable); "
                "the file is kept and looked at again on the next scan",
            ]
        )


def test_a_corrupt_state_with_a_lease_on_record_is_kept(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An agent may still run the task's worker on its lease: the task is not rebuilt as
    pending (it would be dispatched again beside it). A released lease holds nothing."""
    from claude_task_runner.supervisor.leases import lease_path

    qd = _queue(tmp_path)
    held = _seed_corrupt(qd, "t-held", status="running")
    _seed_corrupt(qd, "t-released", status="running")
    for task_id, phase in (("t-held", "held"), ("t-released", "released")):
        path = lease_path(qd, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{{"version": 1, "attempt": 1, "phase": "{phase}"}}')

    results = quarantine_corrupt_state_files(qd, now=_NOW)

    assert [r.task_id for r in results] == ["t-released"]
    assert held.exists()
    assert "t-held has a lease on record" in caplog.text
