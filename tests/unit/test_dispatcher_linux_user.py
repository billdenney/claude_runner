"""Tests for the multi-Linux-user sudo spawn path in the dispatcher.

When a resolved account carries ``linux_user``, the dispatcher must
wrap the ``claude`` argv with ``sudo -n -u <linux_user> env ...``
so the spawned subprocess runs under that uid and still reads the
correct ``CLAUDE_CONFIG_DIR``. ``-n`` ensures sudo never hangs on a
password prompt; the operator wires passwordless sudo as a precondition
(verified by the doctor's check_account_sudo at startup).

Drives ``dispatch()`` with monkey-patched ``subprocess.Popen`` so the
test asserts on the argv that *would* be spawned without launching
real subprocesses.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import pytest

from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.config.schema import (
    DispatchSettings,
    FailureClassifierSettings,
    HookSettings,
    TaskCapsSettings,
)
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner.dispatcher import (
    ResumeStrategy,
    SpawnPlan,
    dispatch,
)

from ._worker_streams import empty_stdout


class _FrozenClock:
    """Minimal Clock substitute for tests; advances on each .now() call."""

    def __init__(self) -> None:
        self._n = datetime(2026, 5, 21, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._n


class _FakeStdin:
    """The write end of the pipe the worker's secrets go through."""

    def __init__(self, owner: type[_FakePopen]) -> None:
        self._owner = owner

    def write(self, text: str) -> int:
        self._owner.stdin_writes.append(text)
        return len(text)

    def close(self) -> None:
        self._owner.stdin_closed.append(True)


class _FakePopen:
    """subprocess.Popen drop-in that captures argv and immediately exits 0.

    The dispatcher reads ``process.stdout`` through its descriptor, so it
    is an empty pipe (:func:`empty_stdout`), closed by ``communicate``,
    which returns ("", "") and sets ``returncode`` to 0 so the dispatch path
    lands the no-result branch in _build_run_record.
    """

    captured_argv: ClassVar[list[list[str]]] = []
    captured_env: ClassVar[list[dict[str, str] | None]] = []
    captured_stdin: ClassVar[list[object]] = []
    stdin_writes: ClassVar[list[str]] = []
    stdin_closed: ClassVar[list[bool]] = []

    def __init__(self, argv: list[str], *args: object, **kwargs: object) -> None:
        type(self).captured_argv.append(list(argv))
        type(self).captured_env.append(kwargs.get("env"))
        type(self).captured_stdin.append(kwargs.get("stdin"))
        self.stdin = _FakeStdin(type(self)) if kwargs.get("stdin") == subprocess.PIPE else None
        # None until reaped, as on Popen: the dispatcher reads it to tell a
        # worker it has already reaped.
        self.returncode: int | None = None
        self.stdout = empty_stdout()
        self.stderr = None
        # Synthetic pid: real subprocess.Popen exposes one; _build_run_record
        # threads ``process.pid`` into the run record so the orchestrator's
        # subprocess-leak check has something to probe post-finalize.
        self.pid = 4242
        self._argv = argv

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.stdout.close()
        self.returncode = 0
        return ("", "")

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def poll(self) -> int | None:
        self.returncode = 0
        return 0


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    (qd / "todo").mkdir(parents=True)
    (qd / ".claude_task_runner" / "state").mkdir(parents=True)
    return qd


@pytest.fixture
def task() -> Task:
    return Task.model_validate({"id": "t1", "title": "Test", "prompt": "do thing"})


@pytest.fixture
def task_state() -> TaskState:
    return TaskState.model_validate({"task_id": "t1", "status": "pending"})


@pytest.fixture
def settings_kwargs() -> dict[str, object]:
    return {
        "backend": ClaudeBackend(),
        "settings_caps": TaskCapsSettings(
            max_tokens_per_task=0,
            max_duration_s_per_task=0,
            heartbeat_silence_alert_s=300,
            heartbeat_silence_kill_s=0,
        ),
        "settings_hooks": HookSettings(
            pre_dispatch_command="",
            pre_dispatch_timeout_s=120,
            post_dispatch_command="",
            post_dispatch_timeout_s=60,
        ),
        "settings_failure_classifier": FailureClassifierSettings(
            failure_circuit_breaker_threshold=3,
        ),
        "settings_dispatch": DispatchSettings(auto_detect_paths_in_prompt=False),
    }


@pytest.fixture
def worker_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The home the host gives ``bill-work``; nobody else is known."""
    home = tmp_path / "bill-work-home"
    real = pwd.getpwnam
    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_dir=str(home)) if name == "bill-work" else real(name),
    )
    return home


def _plan() -> SpawnPlan:
    return SpawnPlan(strategy=ResumeStrategy.FRESH, session_id=None, prompt="x", extra_args=[])


def test_no_linux_user_spawns_directly(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """linux_user=None → no sudo prefix; argv starts with the claude executable."""
    _FakePopen.captured_argv.clear()
    with (
        patch("subprocess.Popen", _FakePopen),
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            linux_user=None,
            account=None,
            persist_state=False,
            **settings_kwargs,
        )
    assert len(_FakePopen.captured_argv) == 1
    argv = _FakePopen.captured_argv[0]
    assert argv[0] == "claude"
    assert "sudo" not in argv[0]


def test_linux_user_same_as_self_skips_sudo(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """linux_user equal to supervisor's user is a no-op (no sudo prefix)."""
    _FakePopen.captured_argv.clear()
    with (
        patch("subprocess.Popen", _FakePopen),
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
        patch("claude_task_runner.runner.dispatcher._resolve_self_user", return_value="bill"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            linux_user="bill",
            account="self",
            persist_state=False,
            **settings_kwargs,
        )
    argv = _FakePopen.captured_argv[0]
    assert argv[0] == "claude"


def _dispatch_as_bill_work(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
    config_dir: str,
) -> list[str]:
    _FakePopen.captured_argv.clear()
    _FakePopen.captured_stdin.clear()
    _FakePopen.captured_env.clear()
    _FakePopen.stdin_writes.clear()
    _FakePopen.stdin_closed.clear()
    real_which = shutil.which

    def _which(name: str) -> str | None:
        if name == "claude":
            return "/usr/bin/claude"
        if name == "sudo":
            return "/usr/bin/sudo"
        return real_which(name)

    with (
        patch("subprocess.Popen", _FakePopen),
        patch("claude_task_runner.runner.dispatcher.shutil.which", side_effect=_which),
        patch("claude_task_runner.runner.dispatcher._resolve_self_user", return_value="bill"),
        patch("claude_task_runner.claude_init.ensure_initialized") as ensure,
        patch("claude_task_runner.runner.dispatcher.create_worker_tmpdir"),
        patch("claude_task_runner.runner.dispatcher.remove_worker_tmpdir"),
    ):
        dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir=config_dir,
            linux_user="bill-work",
            account="work",
            persist_state=False,
            **settings_kwargs,
        )
    # The trust pre-seed goes to the user's own .claude.json, not the supervisor's.
    assert [c.args[2] for c in ensure.call_args_list] == ["bill-work"]
    return _FakePopen.captured_argv[0]


def test_linux_user_different_wraps_with_sudo(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
    tmp_path: Path,
    worker_home: Path,
) -> None:
    """linux_user != supervisor user → argv starts with sudo -n -u <user>, and the user's
    HOME is pinned, so where its claude keeps state does not depend on sudoers' env_reset."""
    # The dispatcher requires claude_config_dir to exist if non-empty.
    cfg_dir = tmp_path / "claude_other"
    cfg_dir.mkdir()
    argv = _dispatch_as_bill_work(queue_dir, task, task_state, settings_kwargs, str(cfg_dir))
    # Exactly the wrapper, then exactly the executable: an extra pair, or anything that merely
    # contains "claude" in the executable's place, shifts it and fails.
    expected_tmp = worker_home / ".ctr-tmp" / "t1"
    assert argv[:12] == [
        "/usr/bin/sudo",
        "-n",
        "-u",
        "bill-work",
        "env",
        f"HOME={worker_home}",
        "TASK_ID=t1",
        f"CLAUDE_CONFIG_DIR={cfg_dir}",
        f"TMPDIR={expected_tmp}",
        f"TMP={expected_tmp}",
        f"TEMP={expected_tmp}",
        "claude",
    ]
    assert argv[12] == "--print"


def test_the_oauth_token_of_an_account_run_as_another_user_is_not_in_any_command_line(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
    tmp_path: Path,
    worker_home: Path,
) -> None:
    """``/proc/<pid>/cmdline`` of the ``sudo`` wrapper is readable by every local user for the
    whole run, so the long-lived token is handed over on the worker's standard input, which the
    user's own ``sh`` reads before it runs ``claude``."""
    cfg_dir = tmp_path / "claude_other"
    cfg_dir.mkdir()
    (cfg_dir / "oauth-token").write_text("sk-ant-oat01-SECRET-VALUE\n")
    argv = _dispatch_as_bill_work(queue_dir, task, task_state, settings_kwargs, str(cfg_dir))
    assert not any("SECRET-VALUE" in element for element in argv)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in " ".join(argv).replace(
        "IFS= read -r CLAUDE_CODE_OAUTH_TOKEN && export CLAUDE_CODE_OAUTH_TOKEN", ""
    )
    expected_tmp = worker_home / ".ctr-tmp" / "t1"
    assert argv[:12] == [
        "/usr/bin/sudo", "-n", "-u", "bill-work", "env", f"HOME={worker_home}", "TASK_ID=t1",
        f"CLAUDE_CONFIG_DIR={cfg_dir}",
        f"TMPDIR={expected_tmp}", f"TMP={expected_tmp}", f"TEMP={expected_tmp}", "sh",
    ]  # fmt: skip
    assert argv[12] == "-c" and argv[14] == "sh" and argv[15] == "claude"
    # The supervisor's environment is not given to the wrapper, and the pipe carries the token.
    assert _FakePopen.captured_env == [None]
    assert _FakePopen.captured_stdin == [subprocess.PIPE]
    assert _FakePopen.stdin_writes == ["sk-ant-oat01-SECRET-VALUE\n"]
    assert _FakePopen.stdin_closed == [True]


def test_an_account_with_no_token_has_no_pipe(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
    tmp_path: Path,
    worker_home: Path,
) -> None:
    cfg_dir = tmp_path / "claude_other"
    cfg_dir.mkdir()
    _dispatch_as_bill_work(queue_dir, task, task_state, settings_kwargs, str(cfg_dir))
    assert _FakePopen.captured_stdin == [None]
    assert _FakePopen.stdin_writes == []


def test_linux_user_with_the_default_config_dir_pins_home_and_nothing_else(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
    worker_home: Path,
) -> None:
    """An empty config_dir exports no CLAUDE_CONFIG_DIR: the worker's claude uses
    $HOME/.claude, which is the pinned home's (what the planner and the readers resolve)."""
    argv = _dispatch_as_bill_work(queue_dir, task, task_state, settings_kwargs, "")
    expected_tmp = worker_home / ".ctr-tmp" / "t1"
    assert argv[:10] == [
        "/usr/bin/sudo", "-n", "-u", "bill-work", "env", f"HOME={worker_home}", "TASK_ID=t1",
        f"TMPDIR={expected_tmp}", f"TMP={expected_tmp}", f"TEMP={expected_tmp}",
    ]  # fmt: skip
    assert argv[10] == "claude"


def test_a_linux_user_the_host_does_not_have_is_parked(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    _FakePopen.captured_argv.clear()
    with (
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/x"),
        patch("claude_task_runner.runner.dispatcher._resolve_self_user", return_value="bill"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            linux_user="no-such-user-zz9",
            account="work",
            persist_state=False,
            **settings_kwargs,
        )
    assert outcome.new_state.deferred_reason is not None
    assert "no-such-user-zz9" in outcome.new_state.deferred_reason
    assert _FakePopen.captured_argv == []


def test_linux_user_without_sudo_binary_is_parked(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """sudo missing but linux_user requested → parked before spawning."""

    def _which(name: str) -> str | None:
        return "/usr/bin/claude" if name == "claude" else None

    _FakePopen.captured_argv.clear()
    with (
        patch("claude_task_runner.runner.dispatcher.shutil.which", side_effect=_which),
        patch("claude_task_runner.runner.dispatcher._resolve_self_user", return_value="bill"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            linux_user="bill-work",
            account="work",
            persist_state=False,
            **settings_kwargs,
        )
    assert outcome.new_state.deferred_reason == (
        "cannot start the worker: linux_user='bill-work' requested but sudo not on PATH"
    )
    assert _FakePopen.captured_argv == []


def test_run_record_carries_account(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """Each RunRecord records which account it was dispatched through."""
    _FakePopen.captured_argv.clear()
    with (
        patch("subprocess.Popen", _FakePopen),
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            linux_user=None,
            account="personal",
            persist_state=False,
            **settings_kwargs,
        )
    assert outcome.run_record.account == "personal"


def test_run_record_account_none_by_default(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """Single-account legacy callers leave account=None."""
    _FakePopen.captured_argv.clear()
    with (
        patch("subprocess.Popen", _FakePopen),
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            persist_state=False,
            **settings_kwargs,
        )
    assert outcome.run_record.account is None


def test_run_record_carries_subprocess_pid(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """The RunRecord captures ``process.pid`` so the orchestrator's
    post-tick subprocess-leak check can probe liveness after the
    dispatch thread exits."""
    _FakePopen.captured_argv.clear()
    with (
        patch("subprocess.Popen", _FakePopen),
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="",
            persist_state=False,
            **settings_kwargs,
        )
    # _FakePopen hard-codes pid=4242.
    assert outcome.run_record.pid == 4242


def test_a_config_dir_whose_user_is_gone_parks_the_task(
    queue_dir: Path,
    task: Task,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """A ``~user`` removed while the supervisor runs parks this task with
    the reason, instead of a RuntimeError ending the dispatch thread."""
    _FakePopen.captured_argv.clear()
    with (
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
        patch("claude_task_runner.claude_init.ensure_initialized"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir="~no-such-user-ctr-test/.claude",
            account="work",
            persist_state=False,
            **settings_kwargs,
        )
    assert outcome.new_state.deferred_reason == (
        "cannot start the worker: config_dir '~no-such-user-ctr-test/.claude' cannot be "
        "expanded: Could not determine home directory."
    )
    assert _FakePopen.captured_argv == []


def test_a_working_dir_whose_user_is_gone_parks_the_task(
    tmp_path: Path,
    queue_dir: Path,
    task_state: TaskState,
    settings_kwargs: dict[str, object],
) -> None:
    """The trust entry for the working_dir cannot be written, so the task is
    parked with the reason, instead of a RuntimeError ending the thread."""
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / ".claude.json").write_text("{}", encoding="utf-8")
    task = Task.model_validate(
        {
            "id": "t1",
            "title": "Test",
            "prompt": "do thing",
            "working_dir": "~no-such-user-ctr-test/wt",
        }
    )
    _FakePopen.captured_argv.clear()
    with (
        patch("claude_task_runner.runner.dispatcher.shutil.which", return_value="/usr/bin/claude"),
    ):
        outcome = dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable="claude",
            claude_config_dir=str(config_dir),
            account="work",
            persist_state=False,
            **settings_kwargs,
        )
    assert outcome.new_state.deferred_reason == (
        "cannot start the worker: working_dir '~no-such-user-ctr-test/wt' cannot be "
        "expanded: Could not determine home directory."
    )
    assert _FakePopen.captured_argv == []


class TestTheWorkerKnowsItsTask:
    """The ``agent-stop-and-ask`` skill runs only when ``$TASK_ID`` is set and writes the
    sidecar request for that task, so the worker's own environment carries it, directly and
    through the ``sudo`` wrapper of another user. A fake ``claude`` prints what it received."""

    @staticmethod
    def _fake_claude(tmp_path: Path) -> tuple[Path, Path]:
        out = tmp_path / "claude-saw.env"
        script = tmp_path / "fake-claude"
        script.write_text(f"#!/bin/sh\nenv > '{out}'\n")
        script.chmod(0o755)
        return script, out

    @staticmethod
    def _fake_sudo(tmp_path: Path) -> Path:
        """A ``sudo`` that drops ``-n -u <user>`` and runs the rest as the test's own user."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        sudo = bin_dir / "sudo"
        sudo.write_text(
            '#!/bin/sh\n[ "$1" = -n ] && shift\n[ "$1" = -u ] && shift 2\n'
            'exec env -i PATH="$PATH" "$@"\n'  # env_reset: only what the wrapper names crosses
        )
        sudo.chmod(0o755)
        return bin_dir

    @staticmethod
    def _env_of(out: Path) -> dict[str, str]:
        return dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)

    def _run(
        self,
        queue_dir: Path,
        task: Task,
        task_state: TaskState,
        settings_kwargs: dict[str, object],
        claude: Path,
        config_dir: str,
        linux_user: str | None,
    ) -> None:
        dispatch(
            task=task,
            state=task_state,
            plan=_plan(),
            queue_dir=queue_dir,
            clock=_FrozenClock(),
            claude_executable=str(claude),
            claude_config_dir=config_dir,
            linux_user=linux_user,
            account="work",
            persist_state=False,
            **settings_kwargs,
        )

    @pytest.mark.parametrize("with_config_dir", [False, True], ids=["no-config-dir", "config-dir"])
    def test_a_worker_run_directly_sees_task_id(
        self,
        queue_dir: Path,
        task: Task,
        task_state: TaskState,
        settings_kwargs: dict[str, object],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        with_config_dir: bool,
    ) -> None:
        claude, out = self._fake_claude(tmp_path)
        cfg = tmp_path / "claude_other"
        cfg.mkdir()
        (cfg / "oauth-token").write_text("sk-ant-oat01-DIRECT\n")
        monkeypatch.setenv("SUPERVISORS_OWN", "kept")
        with patch("claude_task_runner.claude_init.ensure_initialized"):
            self._run(
                queue_dir, task, task_state, settings_kwargs, claude,
                str(cfg) if with_config_dir else "", None,
            )  # fmt: skip
        seen = self._env_of(out)
        assert seen["TASK_ID"] == task.id
        assert seen["SUPERVISORS_OWN"] == "kept"  # the supervisor's environment, as before
        if with_config_dir:
            assert seen["CLAUDE_CONFIG_DIR"] == str(cfg)
            assert seen["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-DIRECT"
        else:
            assert "CLAUDE_CONFIG_DIR" not in seen

    @pytest.mark.parametrize("with_config_dir", [False, True], ids=["no-config-dir", "config-dir"])
    def test_a_worker_run_as_another_user_sees_task_id_and_its_token(
        self,
        queue_dir: Path,
        task: Task,
        task_state: TaskState,
        settings_kwargs: dict[str, object],
        tmp_path: Path,
        worker_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        with_config_dir: bool,
    ) -> None:
        claude, out = self._fake_claude(tmp_path)
        cfg = tmp_path / "claude_other"
        cfg.mkdir()
        (cfg / "oauth-token").write_text("sk-ant-oat01-THROUGH-SUDO\n")
        monkeypatch.setenv("PATH", f"{self._fake_sudo(tmp_path)}:{os.environ['PATH']}")
        monkeypatch.setenv("SUPERVISORS_OWN", "not-crossing")
        with (
            patch("claude_task_runner.runner.dispatcher._resolve_self_user", return_value="bill"),
            patch("claude_task_runner.claude_init.ensure_initialized"),
        ):
            self._run(
                queue_dir, task, task_state, settings_kwargs, claude,
                str(cfg) if with_config_dir else "", "bill-work",
            )  # fmt: skip
        seen = self._env_of(out)
        assert seen["TASK_ID"] == task.id
        assert seen["HOME"] == str(worker_home)
        # What sudo's env wrapper gave is all there is: not the supervisor's environment.
        assert "SUPERVISORS_OWN" not in seen
        if with_config_dir:
            assert seen["CLAUDE_CONFIG_DIR"] == str(cfg)
            assert seen["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-THROUGH-SUDO"
        else:
            assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen


class TestHandingOverTheSecrets:
    def test_the_pipe_is_closed_and_dropped_so_communicate_has_nothing_to_flush(self) -> None:
        from claude_task_runner.runner.dispatcher import _hand_over_secrets

        sent: list[str] = []

        class Pipe:
            closed = False

            def write(self, text: str) -> int:
                sent.append(text)
                return len(text)

            def close(self) -> None:
                self.closed = True

        pipe = Pipe()
        process = SimpleNamespace(stdin=pipe, pid=7)
        _hand_over_secrets(process, "tok\n")  # type: ignore[arg-type]
        assert sent == ["tok\n"] and pipe.closed and process.stdin is None

    def test_a_worker_that_is_already_gone_is_logged_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from claude_task_runner.runner.dispatcher import _hand_over_secrets

        class Broken:
            def write(self, text: str) -> int:
                raise BrokenPipeError(32, "Broken pipe")

            def close(self) -> None:
                raise BrokenPipeError(32, "Broken pipe")

        process = SimpleNamespace(stdin=Broken(), pid=7)
        with caplog.at_level("WARNING"):
            _hand_over_secrets(process, "tok\n")  # type: ignore[arg-type]
        assert process.stdin is None
        assert "could not hand the account's secrets to the worker (pid 7)" in caplog.text
        assert "tok" not in caplog.text
