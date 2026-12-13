"""Tests for cli.watchdog_cmd — its subcommands and the tick's decision wiring.

The registry the tick walks is tested in ``test_cron_registry.py``."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.cli import watchdog_cmd
from claude_task_runner.cli.install_cmd import _watchdog_script_path
from claude_task_runner.cli.watchdog_cmd import _spawn_supervisor, app
from claude_task_runner.clock import FakeClock
from claude_task_runner.cron.backoff import (
    WatchdogState,
    load_state,
    watchdog_state_path,
    write_state_atomic,
)
from claude_task_runner.cron.registry import (
    load_registered_queues,
    queues_registry_path,
    register_queue,
)
from claude_task_runner.supervisor.pidfile import acquire_global_lock


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``Path.home()`` for every test in this file so we never
    touch the real ``~/.claude_task_runner``."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


class TestRegisterCommand:
    def test_register_via_cli(self, runner: CliRunner, isolated_home: Path) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        result = runner.invoke(app, ["register", "--queue", str(queue)])
        assert result.exit_code == 0
        assert str(queue) in result.stdout
        assert load_registered_queues() == [queue.resolve()]

    def test_register_missing_directory_fails_loudly(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        missing = isolated_home / "no-such-queue"
        result = runner.invoke(app, ["register", "--queue", str(missing)])
        assert result.exit_code == 2
        expected = f"register failed: not an existing directory: {missing.resolve()}"
        assert expected in result.stderr
        assert "registered:" not in result.stdout
        assert not queues_registry_path().exists()

    def test_register_replaces_the_registered_queue(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        """One supervisor runs per user, so the watchdog manages one queue."""
        a, b = isolated_home / "a", isolated_home / "b"
        a.mkdir()
        b.mkdir()
        register_queue(a)
        result = runner.invoke(app, ["register", "--queue", str(b)])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"registered: {b.resolve()}\nreplaced: {a.resolve()}\n"
        assert load_registered_queues() == [b.resolve()]

    def test_register_the_registered_queue_again(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        result = runner.invoke(app, ["register", "--queue", str(queue)])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"registered: {queue.resolve()}\n"

    def test_register_collapses_an_older_list(self, runner: CliRunner, isolated_home: Path) -> None:
        a, b, c = (isolated_home / name for name in ("a", "b", "c"))
        c.mkdir()
        _write_older_registry([a, b, a])
        result = runner.invoke(app, ["register", "--queue", str(c)])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"registered: {c.resolve()}\nreplaced: {a}\nreplaced: {b}\n"
        assert load_registered_queues() == [c.resolve()]

    def test_register_says_how_to_hand_over_from_the_running_supervisor(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        """Ticks start none until the replaced queue's supervisor exits."""
        a, b = isolated_home / "a", isolated_home / "b"
        (a / ".claude_task_runner").mkdir(parents=True)
        b.mkdir()
        register_queue(a)
        (a / ".claude_task_runner" / "supervisor.pid").write_text(f"{os.getpid()}\n")
        with acquire_global_lock():
            result = runner.invoke(app, ["register", "--queue", str(b)])
        assert result.exit_code == 0, result.output
        assert result.stdout.splitlines() == [
            f"registered: {b.resolve()}",
            f"replaced: {a.resolve()}",
            f"The supervisor for {a.resolve()} (pid {os.getpid()}) still holds global.lock, "
            "so the watchdog starts this queue's supervisor once it exits. To hand over now, "
            f"run: claude-task-runner supervisor drain --queue {a.resolve()}",
        ]

    def test_register_records_the_config(self, runner: CliRunner, isolated_home: Path) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        toml = isolated_home / "cfg" / "b.toml"
        toml.parent.mkdir()
        toml.write_text("[watchdog]\ncrash_loop_threshold = 7\n", encoding="utf-8")
        result = runner.invoke(app, ["register", "--queue", str(queue), "--config", str(toml)])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"registered: {queue.resolve()}\nconfig: {toml}\n"
        assert json.loads(queues_registry_path().read_text(encoding="utf-8")) == {
            "queues": [str(queue.resolve())],
            "configs": {str(queue.resolve()): str(toml)},
        }

    def test_register_records_a_relative_config_as_absolute(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tick runs in cron's working directory, not the one register ran in."""
        queue = isolated_home / "q"
        queue.mkdir()
        work = isolated_home / "work"
        work.mkdir()
        (work / "rel.toml").write_text("", encoding="utf-8")
        monkeypatch.chdir(work)
        result = runner.invoke(app, ["register", "--queue", str(queue), "--config", "rel.toml"])
        assert result.exit_code == 0, result.output
        registry = json.loads(queues_registry_path().read_text(encoding="utf-8"))
        assert registry["configs"] == {str(queue.resolve()): str(Path.cwd() / "rel.toml")}

    def test_register_without_config_drops_a_recorded_one(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        toml = isolated_home / "b.toml"
        toml.write_text("", encoding="utf-8")
        register_queue(queue, config=toml)
        result = runner.invoke(app, ["register", "--queue", str(queue)])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"registered: {queue.resolve()}\n"
        assert json.loads(queues_registry_path().read_text(encoding="utf-8")) == {
            "queues": [str(queue.resolve())]
        }

    @pytest.mark.parametrize("given", [True, False], ids=["with-config", "queue-toml"])
    def test_register_refuses_a_config_that_does_not_load(
        self, runner: CliRunner, isolated_home: Path, given: bool
    ) -> None:
        """Every tick would fail on it, so nothing is registered."""
        queue = isolated_home / "q"
        queue.mkdir()
        toml = (isolated_home / "b.toml") if given else (queue / "claude_runner.toml")
        toml.write_text("[watchdog\n", encoding="utf-8")
        args = ["register", "--queue", str(queue)] + (["--config", str(toml)] if given else [])
        result = runner.invoke(app, args)
        assert result.exit_code == 78
        assert result.stderr.startswith(f"register failed: Invalid TOML in {toml}: ")
        assert result.stdout == ""
        assert not queues_registry_path().exists()


def _write_older_registry(queues: list[Path]) -> None:
    """Write ``queues.json`` listing several queues, as an older version could."""
    path = queues_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"queues": [str(q) for q in queues]}), encoding="utf-8")


class TestUnregisterCommand:
    def test_unregister_a_deleted_queue(self, runner: CliRunner, isolated_home: Path) -> None:
        """From a list an older version wrote, so another entry is there to keep."""
        queue = isolated_home / "q"
        keep = isolated_home / "keep"
        keep.mkdir()
        _write_older_registry([queue, keep])

        result = runner.invoke(app, ["unregister", "--queue", str(queue)])

        assert result.exit_code == 0, result.output
        assert result.stdout == f"unregistered: {queue}\n"
        assert result.stderr == ""
        assert load_registered_queues() == [keep]
        assert not queue.exists()

    def test_unregister_defaults_to_the_current_directory(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        monkeypatch.chdir(queue)
        result = runner.invoke(app, ["unregister"])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"unregistered: {queue.resolve()}\n"
        assert load_registered_queues() == []

    def test_unregister_is_idempotent(self, runner: CliRunner, isolated_home: Path) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        assert runner.invoke(app, ["unregister", "--queue", str(queue)]).exit_code == 0

        result = runner.invoke(app, ["unregister", "--queue", str(queue)])

        assert result.exit_code == 0, result.output
        assert result.stdout == f"not registered: {queue.resolve()}\n"
        assert load_registered_queues() == []

    def test_unregister_with_no_registry(self, runner: CliRunner, isolated_home: Path) -> None:
        missing = isolated_home / "never-registered"
        result = runner.invoke(app, ["unregister", "--queue", str(missing)])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"not registered: {missing.resolve()}\n"
        assert not queues_registry_path().exists()

    def test_unregister_corrupt_registry_fails_loudly(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        registry = queues_registry_path()
        registry.parent.mkdir(parents=True)
        registry.write_text("{not json", encoding="utf-8")

        result = runner.invoke(app, ["unregister", "--queue", str(isolated_home / "q")])

        assert result.exit_code == 2
        assert result.stdout == ""
        assert result.stderr.startswith(
            f"unregister failed: corrupt queues registry at {registry} ("
        )
        assert registry.read_text(encoding="utf-8") == "{not json"
        assert sorted(p.name for p in registry.parent.iterdir()) == ["queues.json"]

    def test_unregister_write_failure_fails_loudly(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)

        def _deny(_src: object, _dst: object) -> None:
            raise PermissionError(13, "Permission denied", str(queues_registry_path()))

        monkeypatch.setattr(watchdog_cmd.registry_mod.os, "replace", _deny)
        result = runner.invoke(app, ["unregister", "--queue", str(queue)])

        assert result.exit_code == 2
        assert result.stderr == (
            f"unregister failed: [Errno 13] Permission denied: '{queues_registry_path()}'\n"
        )
        assert "unregistered:" not in result.stdout
        assert load_registered_queues() == [queue.resolve()]
        # The temporary file the failed rename left is cleaned up.
        assert sorted(p.name for p in queues_registry_path().parent.iterdir()) == ["queues.json"]


def _missing_warning(queue: Path) -> str:
    return (
        f"warning: {queue} is not an existing directory, so the watchdog skips it. "
        f"To stop managing it, run: claude-task-runner watchdog unregister --queue {queue}\n"
    )


def _ignored_warning(managed: Path, ignored: list[Path]) -> str:
    return (
        "warning: one supervisor runs per user, so the watchdog manages only the last "
        f"queue, {managed}, and ignores {', '.join(str(q) for q in ignored)}. To register "
        "just one, run: claude-task-runner watchdog register --queue <queue>\n"
    )


class TestQueuesCommand:
    def test_queues_lists_the_registered_queue(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        for name in ("a", "b"):
            (isolated_home / name).mkdir()
            register_queue(isolated_home / name)
        result = runner.invoke(app, ["queues"])
        assert result.exit_code == 0, result.output
        assert result.stdout == f"{(isolated_home / 'b').resolve()}\n"
        assert result.stderr == ""

    def test_queues_with_an_empty_registry(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["queues"])
        assert result.exit_code == 0, result.output
        assert result.stdout == ""
        assert result.stderr == ""

    def test_queues_lists_an_older_list_and_warns_about_the_ignored(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        """Stdout stays one path per line, so a script reading it is unaffected."""
        a, b = isolated_home / "a", isolated_home / "b"
        a.mkdir()
        b.mkdir()
        _write_older_registry([a, b, a, b])

        result = runner.invoke(app, ["queues"])

        assert result.exit_code == 0, result.output
        assert result.stdout == f"{a}\n{b}\n{a}\n{b}\n"
        assert result.stderr == _ignored_warning(b, [a])

    def test_queues_warns_about_a_missing_queue_on_stderr(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        gone = isolated_home / "gone"
        gone.mkdir()
        register_queue(gone)
        gone.rmdir()

        result = runner.invoke(app, ["queues"])

        assert result.exit_code == 0, result.output
        assert result.stdout == f"{gone.resolve()}\n"
        assert result.stderr == _missing_warning(gone.resolve())

    def test_queues_warns_only_about_the_managed_queue_being_missing(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        """An ignored entry that is gone gets no warning of its own."""
        live, gone, also_gone = (isolated_home / n for n in ("live", "gone", "also-gone"))
        live.mkdir()
        _write_older_registry([also_gone, live, gone])

        result = runner.invoke(app, ["queues"])

        assert result.exit_code == 0, result.output
        assert result.stdout == f"{also_gone}\n{live}\n{gone}\n"
        assert result.stderr == _ignored_warning(gone, [also_gone, live]) + _missing_warning(gone)


class TestTickCommand:
    def test_tick_with_no_queues_is_safe(self, runner: CliRunner, isolated_home: Path) -> None:
        result = runner.invoke(app, ["tick", "--dry-run"])
        assert result.exit_code == 0
        assert "no queues registered" in result.stdout

    def test_tick_dry_run_does_not_spawn(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        queue = isolated_home / "q"
        (queue / ".claude_task_runner").mkdir(parents=True)
        register_queue(queue)

        # Patch _spawn_supervisor to fail loudly if invoked.
        def _explode(_qd: Path) -> int:
            raise AssertionError("dry-run should not spawn")

        monkeypatch.setattr(watchdog_cmd, "_spawn_supervisor", _explode)
        result = runner.invoke(app, ["tick", "--dry-run"])
        assert result.exit_code == 0
        assert "verdict=restart" in result.stdout

    def test_tick_with_alive_supervisor_skips(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        live_worker_pid: int,
    ) -> None:
        queue = isolated_home / "q"
        (queue / ".claude_task_runner").mkdir(parents=True)
        register_queue(queue)

        # A live child stands in for the supervisor. The test's own pid
        # would not: is_pid_alive refuses the caller's own pid.
        pid_path = queue / ".claude_task_runner" / "supervisor.pid"
        pid_path.write_text(f"{live_worker_pid}\n")

        def _explode(_qd: Path) -> int:
            raise AssertionError("alive supervisor should not be respawned")

        monkeypatch.setattr(watchdog_cmd, "_spawn_supervisor", _explode)
        result = runner.invoke(app, ["tick"])
        assert result.exit_code == 0
        assert "verdict=skip" in result.stdout

    def test_tick_handles_corrupt_state(
        self,
        runner: CliRunner,
        isolated_home: Path,
    ) -> None:
        # Pre-corrupt the state file; tick should reset and proceed.
        from claude_task_runner.cron.backoff import watchdog_state_path

        state_path = watchdog_state_path()
        state_path.write_text("{not json")
        result = runner.invoke(app, ["tick", "--dry-run"])
        assert result.exit_code == 0
        assert "bad state file" in result.stdout

    def test_a_state_file_with_a_stamp_that_has_no_zone_is_reset_not_a_crash(
        self,
        runner: CliRunner,
        isolated_home: Path,
    ) -> None:
        """Nothing the runner wrote has one (the stamps are the clock's, in UTC), so only a hand
        edit gets here: the tick says so and goes on with an empty history."""
        import json

        from claude_task_runner.cron.backoff import watchdog_state_path

        state_path = watchdog_state_path()
        state_path.write_text(json.dumps({"recent_restarts": ["2026-10-01T11:59:00"]}))
        result = runner.invoke(app, ["tick"])
        assert result.exit_code == 0, result.stdout
        assert "watchdog: bad state file (" in result.stdout
        assert "recent_restarts.0" in result.stdout
        assert "; resetting\nwatchdog: no queues registered; nothing to do\n" in result.stdout

    def test_tick_forwards_config_to_spawned_supervisor(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression (audit finding 1): ``tick --config <toml>`` must
        forward ``--config`` to the supervisor it spawns. Without it the
        spawned supervisor falls back to package defaults and its
        throttle/backoff policy silently diverges from the operator's
        ``claude_runner.toml``."""
        queue = isolated_home / "q"
        (queue / ".claude_task_runner").mkdir(parents=True)
        register_queue(queue)

        # A minimal-but-valid config file so ``load_settings`` succeeds.
        config_path = isolated_home / "claude_runner.toml"
        config_path.write_text("", encoding="utf-8")

        spawned: dict[str, int] = {}

        def _record(queue_dir: Path, config: Path | None = None) -> int:
            spawned["called"] = spawned.get("called", 0) + 1
            spawned["config"] = config  # type: ignore[assignment]
            spawned["queue"] = queue_dir  # type: ignore[assignment]
            return 4242

        monkeypatch.setattr(watchdog_cmd, "_spawn_supervisor", _record)
        result = runner.invoke(app, ["tick", "--config", str(config_path)])
        assert result.exit_code == 0, result.output
        assert spawned["called"] == 1
        # The config Path the operator passed must be forwarded verbatim.
        assert spawned["config"] == config_path
        assert "spawned supervisor" in result.stdout


def _record_spawns(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Replace ``_spawn_supervisor`` with a recorder, so nothing real is spawned."""
    spawned: list[Path] = []

    def _record(queue_dir: Path, config: Path | None = None) -> int:
        spawned.append(queue_dir)
        return 4242

    monkeypatch.setattr(watchdog_cmd, "_spawn_supervisor", _record)
    return spawned


def _skipped_line(queue: Path) -> str:
    """The ERROR line a tick writes to watchdog.log for a queue it skips, after the timestamp."""
    return (
        f" watchdog: ERROR queue={queue} is not an existing directory, so its "
        "supervisor was not restarted and the directory was not created. If the "
        "queue moved, register its new path. If it is gone for good, run: "
        f"claude-task-runner watchdog unregister --queue {queue}\n"
    )


class TestTickSkipsMissingQueue:
    """A registered queue whose directory was later deleted, moved or replaced.

    ``register_queue`` checks the path only when it registers it. The tick
    used to approve a restart anyway, and ``_spawn_supervisor`` recreated the
    directory with ``parents=True``. The supervisor started on that empty
    queue held the per-user global lock, so the real queue's supervisor
    failed with "another supervisor is already running"."""

    def test_deleted_queue_is_not_restarted_or_recreated(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        queue.rmdir()
        spawned = _record_spawns(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert spawned == []
        assert not queue.exists()
        assert result.stdout.count(_skipped_line(queue.resolve())) == 1
        assert "verdict=" not in result.stdout
        # The skip takes no slot in the restart history that every queue shares.
        assert load_state(watchdog_state_path()).recent_restarts == []
        # The entry stays: a queue on an unmounted filesystem comes back by itself.
        assert load_registered_queues() == [queue.resolve()]

    def test_path_replaced_by_a_file_is_skipped(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        queue.rmdir()
        queue.write_text("not a queue\n", encoding="utf-8")
        spawned = _record_spawns(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert spawned == []
        assert queue.read_text(encoding="utf-8") == "not a queue\n"
        assert result.stdout.count(_skipped_line(queue.resolve())) == 1

    def test_missing_queue_does_not_starve_a_live_one(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An older list names a missing queue first and the real one last.

        The missing queue used to take the restart, and with it the cooldown
        every queue shared, which left the real queue in cooldown on every
        tick. The tick now manages only the last queue and ignores the rest."""
        gone = isolated_home / "gone"
        real = isolated_home / "real"
        real.mkdir()
        _write_older_registry([gone, real])
        spawned = _record_spawns(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert spawned == [real]
        assert _skipped_line(gone) not in result.stdout
        assert f"watchdog queue={real} alive=False pid=None verdict=restart" in result.stdout
        assert len(load_state(watchdog_state_path()).recent_restarts) == 1

    @pytest.mark.skipif(os.geteuid() == 0, reason="root is not denied by directory permissions")
    def test_queue_behind_an_unsearchable_directory_does_not_end_the_tick(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Path.is_dir raises PermissionError here on Python 3.12 and 3.13.

        Raised in the tick, it would end it before the state is saved."""
        locked = isolated_home / "locked"
        hidden = locked / "q"
        hidden.mkdir(parents=True)
        register_queue(hidden)
        spawned = _record_spawns(monkeypatch)
        locked.chmod(0o000)
        try:
            result = runner.invoke(app, ["tick"])
        finally:
            locked.chmod(0o700)

        assert result.exit_code == 0, result.output
        assert spawned == []
        assert result.stdout.count(_skipped_line(hidden.resolve())) == 1
        assert load_state(watchdog_state_path()).queue == hidden.resolve()

    def test_dry_run_reports_the_missing_queue(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        queue.rmdir()
        spawned = _record_spawns(monkeypatch)

        result = runner.invoke(app, ["tick", "--dry-run"])

        assert result.exit_code == 0, result.output
        assert spawned == []
        assert result.stdout.count(_skipped_line(queue.resolve())) == 1
        assert "verdict=" not in result.stdout

    def test_queue_deleted_after_the_check_is_not_recreated(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The queue disappears between the tick's check and the spawn."""
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        real_spawn = watchdog_cmd._spawn_supervisor

        def _delete_then_spawn(queue_dir: Path, config: Path | None = None) -> int:
            queue_dir.rmdir()
            return real_spawn(queue_dir, config)

        popen = MagicMock()
        monkeypatch.setattr(watchdog_cmd, "_spawn_supervisor", _delete_then_spawn)
        monkeypatch.setattr(watchdog_cmd.subprocess, "Popen", popen)
        with patch.object(watchdog_cmd.shutil, "which", return_value="/usr/bin/claude-task-runner"):
            result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert not queue.exists()
        popen.assert_not_called()
        log_dir = queue.resolve() / ".claude_task_runner"
        assert (
            f" watchdog: spawn failed for {queue.resolve()}: "
            f"[Errno 2] No such file or directory: '{log_dir}'\n"
        ) in result.stdout
        # A failed restart still counts toward crash-loop backoff, as before.
        assert len(load_state(watchdog_state_path()).recent_restarts) == 1


_T0 = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)


def _freeze_tick_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Give the tick a clock stopped at ``_T0``, so waits in its log are exact."""
    clock = FakeClock(_T0)
    monkeypatch.setattr(watchdog_cmd, "RealClock", lambda: clock)
    return clock


def _record_spawn_configs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, Path | None]]:
    """Like ``_record_spawns``, but keep the ``--config`` each spawn was given."""
    spawned: list[tuple[Path, Path | None]] = []

    def _record(queue_dir: Path, config: Path | None = None) -> int:
        spawned.append((queue_dir, config))
        return 4242

    monkeypatch.setattr(watchdog_cmd, "_spawn_supervisor", _record)
    return spawned


def _toml(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _approved(queue: Path, threshold: int) -> str:
    """The tick's log line for a first restart approved under ``threshold``."""
    return (
        f" watchdog queue={queue} alive=False pid=None verdict=restart "
        f"detail='restart approved (recent count: 1 of threshold {threshold})'\n"
    )


def _config_error(queue: Path, config: Path) -> str:
    """The start of the tick's ERROR line for a config that does not load."""
    return (
        f" watchdog: ERROR queue={queue} config={config} does not load, so its "
        "supervisor was not checked or restarted: "
    )


class TestTickSettingsSource:
    """Where a tick's ``[watchdog]`` settings come from: the managed queue's config.

    In order: the tick's ``--config``; the config recorded by
    ``install --config`` or ``watchdog register --config``;
    ``<queue>/claude_runner.toml``; the package defaults. The supervisor
    a tick starts gets the same file. The threshold in the tick's log
    line shows which ``[watchdog]`` decided."""

    def test_tick_uses_the_queue_toml_watchdog_table(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 999 s cooldown in the queue's TOML holds a restart 60 s after the last.

        Before, the tick loaded no queue's TOML, so the package default
        of 30 s decided and the restart went ahead."""
        _freeze_tick_clock(monkeypatch)
        queue = isolated_home / "q"
        _toml(queue / "claude_runner.toml", "[watchdog]\nrestart_cooldown_s = 999\n")
        register_queue(queue)
        write_state_atomic(
            WatchdogState(queue=queue.resolve(), recent_restarts=[_T0 - timedelta(seconds=60)]),
            watchdog_state_path(),
        )
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert (
            f"watchdog queue={queue.resolve()} alive=False pid=None verdict=cooldown "
            "detail='cooldown: last restart 60s ago, need 999.0s'\n"
        ) in result.stdout
        assert spawned == []

    def test_supervisor_gets_the_queue_toml_it_was_decided_with(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        toml = _toml(queue / "claude_runner.toml", "[watchdog]\ncrash_loop_threshold = 9\n")
        register_queue(queue)
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert _approved(queue.resolve(), 9) in result.stdout
        assert spawned == [(queue.resolve(), toml.resolve())]
        assert (
            f" watchdog: spawned supervisor for {queue.resolve()} as pid=4242 "
            f"with --config {toml.resolve()}\n"
        ) in result.stdout

    def test_recorded_config_wins_over_the_queue_toml(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        _toml(queue / "claude_runner.toml", "[watchdog]\ncrash_loop_threshold = 9\n")
        recorded = _toml(isolated_home / "cfg" / "b.toml", "[watchdog]\ncrash_loop_threshold = 7\n")
        register_queue(queue, config=recorded)
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert _approved(queue.resolve(), 7) in result.stdout
        assert spawned == [(queue.resolve(), recorded)]

    def test_tick_config_wins_over_the_recorded_config(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        recorded = _toml(isolated_home / "cfg" / "b.toml", "[watchdog]\ncrash_loop_threshold = 7\n")
        explicit = _toml(isolated_home / "cfg" / "c.toml", "[watchdog]\ncrash_loop_threshold = 3\n")
        register_queue(queue, config=recorded)
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick", "--config", str(explicit)])

        assert result.exit_code == 0, result.output
        assert _approved(queue.resolve(), 3) in result.stdout
        assert spawned == [(queue.resolve(), explicit)]

    def test_no_config_anywhere_uses_the_package_defaults(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        queue.mkdir()
        register_queue(queue)
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert _approved(queue.resolve(), 5) in result.stdout
        assert spawned == [(queue.resolve(), None)]
        assert f" watchdog: spawned supervisor for {queue.resolve()} as pid=4242\n" in result.stdout

    @pytest.mark.parametrize(
        ("text", "error"),
        [
            pytest.param(
                "[watchdog\n",
                "Invalid TOML in {toml}: Expected ']' at the end of a table declaration "
                "(at line 1, column 10)\n",
                id="not-toml",
            ),
            pytest.param(
                "[watchdog]\ncrash_loop_threshold = 0\n",
                "Settings validation failed: 1 validation error for Settings; "
                "watchdog.crash_loop_threshold; Input should be greater than or equal to 1 "
                "[type=greater_than_equal, input_value=0, input_type=int]; ",
                id="fails-the-schema",
            ),
            pytest.param(
                '[dispatch_pct]\ntimezone = "Not/AZone"\n',
                "Settings validation failed: 1 validation error for Settings; "
                "dispatch_pct.timezone; Value error, [dispatch_pct].timezone = 'Not/AZone' "
                "is not an IANA time zone name such as 'UTC' or 'America/New_York' (No time "
                "zone found with key Not/AZone). Leave it empty for the system's local time. "
                "[type=value_error, input_value='Not/AZone', input_type=str]; ",
                id="unknown-timezone",
            ),
        ],
    )
    def test_a_queue_config_that_does_not_load_fails_the_tick(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        text: str,
        error: str,
    ) -> None:
        """Loud, on one log line, and no restart: the supervisor would fail on it too."""
        queue = isolated_home / "q"
        toml = _toml(queue / "claude_runner.toml", text)
        register_queue(queue)
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 1
        line = _config_error(queue.resolve(), toml.resolve()) + error.format(toml=toml.resolve())
        assert line in result.stdout
        assert result.stdout.count("\n") == 1
        assert "verdict=" not in result.stdout
        assert spawned == []
        # The state is still saved, for this queue, with no restart counted.
        state = load_state(watchdog_state_path())
        assert state.queue == queue.resolve()
        assert state.recent_restarts == []

    def test_a_recorded_config_that_is_gone_is_a_warning(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The tick does not fall back to the queue's own TOML or to the defaults.

        A file that is gone may come back (a mount not up yet), so the tick
        warns, exits 0, and records when the problem was first seen."""
        queue = isolated_home / "q"
        _toml(queue / "claude_runner.toml", "")
        recorded = _toml(isolated_home / "cfg" / "b.toml", "")
        register_queue(queue, config=recorded)
        recorded.unlink()
        spawned = _record_spawn_configs(monkeypatch)
        before = datetime.now(UTC)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert result.stdout.split(" ", 1)[1] == (
            f"watchdog: WARNING queue={queue.resolve()} config={recorded} does not load, so "
            "its supervisor was not checked or restarted; this may clear up by itself, and "
            f"the next tick tries again: Settings file not found: {recorded}\n"
        )
        assert spawned == []
        since = load_state(watchdog_state_path()).transient_config_since
        assert since is not None
        assert before <= since <= datetime.now(UTC)

    @pytest.mark.parametrize(
        ("minutes_ago", "level", "exit_code", "note"),
        [
            pytest.param(
                9,
                "WARNING",
                0,
                "this may clear up by itself, and the next tick tries again",
                id="under-ten-minutes",
            ),
            pytest.param(
                11,
                "ERROR",
                1,
                "this may clear up by itself, but has lasted 11 min",
                id="over-ten-minutes",
            ),
        ],
    )
    def test_a_gone_config_is_an_error_once_it_has_lasted(
        self,
        runner: CliRunner,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        minutes_ago: int,
        level: str,
        exit_code: int,
        note: str,
    ) -> None:
        """Past the packaged ``transient_config_escalation_s`` (600 s) it is an
        ERROR: the queue's own ``[watchdog]`` cannot be read to say otherwise.
        The start of the problem is kept, not moved to this tick."""
        queue = isolated_home / "q"
        recorded = isolated_home / "cfg" / "b.toml"
        queue.mkdir()
        register_queue(queue, config=recorded)
        since = datetime.now(UTC) - timedelta(minutes=minutes_ago, seconds=5)
        write_state_atomic(
            WatchdogState(queue=queue.resolve(), transient_config_since=since),
            watchdog_state_path(),
        )
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == exit_code, result.output
        assert result.stdout.split(" ", 1)[1] == (
            f"watchdog: {level} queue={queue.resolve()} config={recorded} does not load, so "
            f"its supervisor was not checked or restarted; {note}: "
            f"Settings file not found: {recorded}\n"
        )
        assert spawned == []
        assert load_state(watchdog_state_path()).transient_config_since == since

    def test_a_content_error_ends_a_transient_spell(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        """A content error is an ERROR at once; the record of a file that could
        not be read is cleared, so a later such problem starts its own count."""
        queue = isolated_home / "q"
        _toml(queue / "claude_runner.toml", "[watchdog\n")
        register_queue(queue)
        write_state_atomic(
            WatchdogState(
                queue=queue.resolve(),
                transient_config_since=datetime.now(UTC) - timedelta(minutes=3),
            ),
            watchdog_state_path(),
        )

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 1
        assert " watchdog: ERROR " in result.stdout
        assert load_state(watchdog_state_path()).transient_config_since is None

    def test_a_config_that_loads_ends_a_transient_spell(
        self, runner: CliRunner, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue = isolated_home / "q"
        _toml(queue / "claude_runner.toml", "")
        register_queue(queue)
        write_state_atomic(
            WatchdogState(
                queue=queue.resolve(),
                transient_config_since=datetime.now(UTC) - timedelta(minutes=30),
            ),
            watchdog_state_path(),
        )
        spawned = _record_spawn_configs(monkeypatch)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 0, result.output
        assert "verdict=restart" in result.stdout
        assert len(spawned) == 1
        assert load_state(watchdog_state_path()).transient_config_since is None

    def test_a_bad_config_is_reported_while_the_supervisor_runs(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        """The next restart would fail, so the tick says so now."""
        queue = isolated_home / "q"
        toml = _toml(queue / "claude_runner.toml", "[watchdog\n")
        (queue / ".claude_task_runner").mkdir()
        (queue / ".claude_task_runner" / "supervisor.pid").write_text(f"{os.getpid()}\n")
        register_queue(queue)

        result = runner.invoke(app, ["tick"])

        assert result.exit_code == 1
        assert _config_error(queue.resolve(), toml.resolve()) in result.stdout
        assert "verdict=" not in result.stdout

    def test_dry_run_with_a_bad_config_saves_no_state(
        self, runner: CliRunner, isolated_home: Path
    ) -> None:
        queue = isolated_home / "q"
        _toml(queue / "claude_runner.toml", "[watchdog\n")
        register_queue(queue)

        result = runner.invoke(app, ["tick", "--dry-run"])

        assert result.exit_code == 1
        assert not watchdog_state_path().exists()

    def test_watchdog_sh_runs_tick_with_no_config(self, isolated_home: Path) -> None:
        """The script the crontab line runs passes the tick no ``--config``.

        The tick finds the managed queue's config itself (see above), so
        the crontab line never needs to change with it. Runs the packaged
        ``watchdog.sh`` with a stand-in ``claude-task-runner`` first on its
        PATH that prints its argv, which the script appends to
        ``watchdog.log``."""
        bin_dir = isolated_home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        stand_in = bin_dir / "claude-task-runner"
        stand_in.write_text('#!/usr/bin/env bash\necho "argv: $*"\n', encoding="utf-8")
        stand_in.chmod(0o755)

        proc = subprocess.run(
            ["bash", str(_watchdog_script_path())],
            env={"HOME": str(isolated_home), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert proc.returncode == 0, proc.stderr
        log = isolated_home / ".claude_task_runner" / "watchdog.log"
        assert log.read_text(encoding="utf-8") == "argv: watchdog tick\n"


class TestSpawnSupervisor:
    """Direct tests of ``_spawn_supervisor`` argv construction."""

    @staticmethod
    def _popen_capturing_argv(pid: int) -> MagicMock:
        """A ``Popen`` mock that records argv and closes the log file
        handle it's handed.

        The real subprocess inherits ``stdout``/``stderr`` and the OS
        closes them when it exits; the mock never starts a process, so
        without this the ``open(...)`` in ``_spawn_supervisor`` would
        leak and surface as a ``ResourceWarning`` at teardown."""

        def _factory(cmd, *, stdout=None, stderr=None, **_kw):
            if stdout is not None:
                stdout.close()
            proc = MagicMock()
            proc.pid = pid
            return proc

        return MagicMock(side_effect=_factory)

    def test_spawn_appends_config_flag(self, tmp_path: Path) -> None:
        """When a config path is given, the supervisor command line must
        include ``--config <path>`` (audit finding 1)."""
        queue = tmp_path / "q"
        queue.mkdir()
        config = tmp_path / "claude_runner.toml"
        config.write_text("", encoding="utf-8")

        mock_popen = self._popen_capturing_argv(999)
        with (
            patch.object(watchdog_cmd.shutil, "which", return_value="/usr/bin/claude-task-runner"),
            patch.object(watchdog_cmd.subprocess, "Popen", mock_popen),
        ):
            pid = _spawn_supervisor(queue, config)
        assert pid == 999
        argv = mock_popen.call_args.args[0]
        assert argv[:3] == ["/usr/bin/claude-task-runner", "supervisor", "start"]
        assert "--queue" in argv
        assert argv[argv.index("--queue") + 1] == str(queue)
        # The load-bearing assertion: --config is present and points at
        # the path the caller provided.
        assert "--config" in argv
        assert argv[argv.index("--config") + 1] == str(config)

    def test_spawn_omits_config_flag_when_none(self, tmp_path: Path) -> None:
        """No config path → no ``--config`` token (so the supervisor uses
        its own default-resolution, not an empty/garbage path)."""
        queue = tmp_path / "q"
        queue.mkdir()

        mock_popen = self._popen_capturing_argv(7)
        with (
            patch.object(watchdog_cmd.shutil, "which", return_value="/usr/bin/claude-task-runner"),
            patch.object(watchdog_cmd.subprocess, "Popen", mock_popen),
        ):
            pid = _spawn_supervisor(queue, None)
        assert pid == 7
        argv = mock_popen.call_args.args[0]
        assert "--config" not in argv

    def test_spawn_does_not_recreate_a_missing_queue(self, tmp_path: Path) -> None:
        """The last guard if the queue disappears after the tick checked it.

        It used to make ``<queue>/.claude_task_runner`` with ``parents=True``,
        which recreated the deleted queue before starting a supervisor on it."""
        queue = tmp_path / "gone"

        mock_popen = self._popen_capturing_argv(7)
        with (
            patch.object(watchdog_cmd.shutil, "which", return_value="/usr/bin/claude-task-runner"),
            patch.object(watchdog_cmd.subprocess, "Popen", mock_popen),
            pytest.raises(FileNotFoundError, match=re.escape(str(queue / ".claude_task_runner"))),
        ):
            _spawn_supervisor(queue, None)
        assert not queue.exists()
        mock_popen.assert_not_called()

    def test_spawn_without_the_cli_on_path(self, tmp_path: Path) -> None:
        queue = tmp_path / "q"
        queue.mkdir()
        with (
            patch.object(watchdog_cmd.shutil, "which", return_value=None),
            pytest.raises(RuntimeError, match=r"^claude-task-runner not on PATH$"),
        ):
            _spawn_supervisor(queue, None)
        assert list(queue.iterdir()) == []

    def test_spawn_creates_the_log_dir_of_a_fresh_queue(self, tmp_path: Path) -> None:
        """A queue that has never run has no ``.claude_task_runner/`` yet."""
        queue = tmp_path / "q"
        queue.mkdir()

        mock_popen = self._popen_capturing_argv(7)
        with (
            patch.object(watchdog_cmd.shutil, "which", return_value="/usr/bin/claude-task-runner"),
            patch.object(watchdog_cmd.subprocess, "Popen", mock_popen),
        ):
            assert _spawn_supervisor(queue, None) == 7
        assert (queue / ".claude_task_runner" / "supervisor.log").is_file()
