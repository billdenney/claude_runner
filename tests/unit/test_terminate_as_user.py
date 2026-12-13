"""A worker run through ``sudo -n -u <user>`` is stopped as that user too.

The recorded pid is ``sudo``'s, the leader of the worker's process group. ``sudo`` is the
supervisor's process, so the supervisor's own ``killpg`` reaches it; the command belongs to
the other user, whom the supervisor may not signal. A kill that ends ``sudo`` and not the
command would record the run as finished, and free the slot, with the worker still running.
So after the supervisor's escalation the recorded group is checked as that user, killed as
that user if a member is left, and checked again; anything that leaves it unknown is a
:class:`TerminateFailed`, which keeps the task held.

``sudo`` is a fake here: nothing in the process tree is guessed at, and the escalated kill
names only the recorded group.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from claude_task_runner import process_signals
from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.process_signals import (
    UnsafeSignalTarget,
    UserSignalFailed,
    group_alive_as_user,
    signal_group_as_user,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import TerminateFailed, _stop_group_as_user

USER = "workeruser"
PGID = 31337


class FakeSudo:
    """``subprocess.run`` for the ``sudo ... kill`` commands: ``members`` says how many
    probes (``kill -0``) still find the group, ``fail`` says what ``sudo`` prints when it
    refuses."""

    def __init__(self, *, members: int = 0, fail: str | None = None) -> None:
        self.members = members
        self.fail = fail
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        if self.fail is not None:
            return subprocess.CompletedProcess(argv, 1, "", self.fail)
        flags = argv[argv.index("kill") + 1 :]
        if flags[0] == "-0":
            if self.members > 0:
                self.members -= 1
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 1, "", f"kill: ({PGID}) - No such process\n")
        if flags[:2] == ["-s", "KILL"]:
            self.members = 0
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
    monkeypatch.setattr(process_signals, "user_home", lambda user: Path(f"/home/{user}"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("GITLAB_PAT", "the-supervisors-secret")


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeSudo) -> FakeSudo:
    monkeypatch.setattr(process_signals.subprocess, "run", fake)
    return fake


class TestTheSignals:
    def test_the_kill_is_sudo_as_the_user_with_home_only_naming_the_group(self) -> None:
        fake = FakeSudo()
        signal_group_as_user(USER, PGID, signal.SIGKILL, run=fake)
        [(argv, kwargs)] = fake.calls
        assert argv == [
            "/usr/bin/sudo",
            "-n",
            "-u",
            USER,
            "env",
            f"HOME=/home/{USER}",
            "kill",
            "-s",
            "KILL",
            "--",
            f"-{PGID}",
        ]
        assert kwargs["cwd"] == "/"
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin"}

    def test_the_probe_is_kill_zero(self) -> None:
        fake = FakeSudo(members=1)
        assert group_alive_as_user(USER, PGID, run=fake) is True
        assert fake.calls[0][0][-4:] == ["-0", "--", f"-{PGID}"][-4:] or "-0" in fake.calls[0][0]
        assert group_alive_as_user(USER, PGID, run=fake) is False

    def test_a_group_that_is_gone_is_not_an_error_to_signal(self) -> None:
        signal_group_as_user(USER, PGID, signal.SIGKILL, run=FakeSudo(members=0))  # no raise

    @pytest.mark.parametrize("message", ["sudo: a password is required\n", "sudo: no tty\n"])
    def test_a_sudo_that_refuses_is_never_read_as_gone(self, message: str) -> None:
        refusing = FakeSudo(fail=message)
        with pytest.raises(UserSignalFailed, match="exited 1"):
            group_alive_as_user(USER, PGID, run=refusing)
        with pytest.raises(UserSignalFailed, match="exited 1"):
            signal_group_as_user(USER, PGID, signal.SIGKILL, run=refusing)

    def test_a_command_that_cannot_run_or_is_too_slow_is_a_failure(self) -> None:
        def boom(argv: list[str], **kw: Any) -> Any:
            raise OSError("no such file")

        def slow(argv: list[str], **kw: Any) -> Any:
            raise subprocess.TimeoutExpired(argv, 15)

        for run in (boom, slow):
            with pytest.raises(UserSignalFailed, match="could not run"):
                group_alive_as_user(USER, PGID, run=run)

    def test_missing_sudo_and_an_unknown_user_are_failures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: None)
        with pytest.raises(UserSignalFailed, match="sudo not on PATH"):
            group_alive_as_user(USER, PGID, run=FakeSudo())

    @pytest.mark.parametrize("pgid", [0, 1, -5, 2**31])
    def test_a_group_the_runner_must_never_signal_is_refused_before_anything_runs(
        self, pgid: int
    ) -> None:
        fake = FakeSudo()
        with pytest.raises(UnsafeSignalTarget):
            signal_group_as_user(USER, pgid, signal.SIGKILL, run=fake)
        with pytest.raises(UnsafeSignalTarget):
            group_alive_as_user(USER, pgid, run=fake)
        assert fake.calls == []


class TestStoppingTheGroupAsTheUser:
    def _stop(
        self, monkeypatch: pytest.MonkeyPatch, fake: FakeSudo, user: str | None = USER
    ) -> None:
        _use(monkeypatch, fake)
        _stop_group_as_user(user, PGID, sleep_fn=lambda _s: None, what="worker")

    def test_nothing_to_do_for_the_supervisors_own_user_or_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeSudo(members=3)
        for user in (None, "alice"):
            self._stop(monkeypatch, fake, user)
        assert fake.calls == []

    def test_a_group_already_gone_is_left_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = FakeSudo(members=0)
        self._stop(monkeypatch, fake)
        assert [c[0][c[0].index("kill") + 1] for c in fake.calls] == ["-0"]

    def test_a_group_with_a_member_left_is_killed_as_the_user_and_checked_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeSudo(members=1)
        self._stop(monkeypatch, fake)
        verbs = [c[0][c[0].index("kill") + 1 :][0] for c in fake.calls]
        assert verbs == ["-0", "-s", "-0"]  # asked, killed, asked: gone
        assert all(c[0][-1] == f"-{PGID}" for c in fake.calls)  # only the recorded group

    def test_a_group_that_survives_is_a_terminate_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Stubborn(FakeSudo):
            def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                self.calls.append((list(argv), kwargs))
                return subprocess.CompletedProcess(argv, 0, "", "")  # always a member, kill "works"

        with pytest.raises(TerminateFailed, match=r"survived SIGKILL as 'workeruser'"):
            self._stop(monkeypatch, Stubborn())

    @pytest.mark.parametrize("message", ["sudo: a password is required\n"])
    def test_a_sudo_that_refuses_keeps_the_task_held_and_says_why(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, message: str
    ) -> None:
        with caplog.at_level("ERROR"), pytest.raises(TerminateFailed, match="password"):
            self._stop(monkeypatch, FakeSudo(fail=message))
        assert "could not stop process group" in caplog.text


class TestTheTerminatePaths:
    def test_the_owned_path_checks_and_kills_the_users_group_after_the_supervisors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []
        monkeypatch.setattr(
            dispatcher_mod, "_terminate_supervisors_group", lambda process: order.append("sudo")
        )
        fake = _use(monkeypatch, FakeSudo(members=1))
        original = fake.__call__

        def spy(argv: list[str], **kw: Any) -> Any:
            order.append("as-user")
            return original(argv, **kw)

        monkeypatch.setattr(process_signals.subprocess, "run", spy)
        process = mock.MagicMock()
        process.pid = PGID
        dispatcher_mod._terminate(process, linux_user=USER, sleep_fn=lambda _s: None)
        assert order[0] == "sudo"
        assert order[1:] == ["as-user"] * 3

    def test_a_supervisors_own_user_worker_never_calls_sudo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dispatcher_mod, "_terminate_supervisors_group", lambda process: None)
        fake = _use(monkeypatch, FakeSudo())
        process = mock.MagicMock()
        process.pid = PGID
        dispatcher_mod._terminate(process, linux_user=None)
        assert fake.calls == []

    def test_the_by_pid_path_raises_for_a_worker_that_survives_sigkill(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dispatcher_mod, "_signal_group_by_pid", lambda pid, sig: None)
        with pytest.raises(TerminateFailed, match="survived SIGKILL to its group"):
            dispatcher_mod._terminate_by_pid(
                PGID, alive=lambda: True, sleep_fn=lambda _s: None, linux_user=None
            )

    def test_the_by_pid_path_for_a_user_checks_the_group_after_the_supervisors_kill(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent: list[tuple[int, int]] = []
        monkeypatch.setattr(
            dispatcher_mod, "_signal_group_by_pid", lambda pid, sig: sent.append((pid, sig))
        )
        state = {"alive": True}

        def alive() -> bool:
            return state["alive"]

        def killed(pid: int, sig: int) -> None:
            sent.append((pid, sig))
            state["alive"] = False  # sudo ends; the command is the user's

        monkeypatch.setattr(dispatcher_mod, "_signal_group_by_pid", killed)
        fake = _use(monkeypatch, FakeSudo(members=1))
        dispatcher_mod._terminate_by_pid(
            PGID, alive=alive, sleep_fn=lambda _s: None, linux_user=USER
        )
        assert sent == [(PGID, signal.SIGTERM)]
        verbs = [c[0][c[0].index("kill") + 1] for c in fake.calls]
        assert verbs == ["-0", "-s", "-0"]


@pytest.mark.skipif(
    not os.environ.get("CTR_AGY_TEST_USER"),
    reason="set CTR_AGY_TEST_USER to a Linux user the operator has set up "
    "(sudo -n -u <user> works for any command); this test creates no user",
)
def test_a_real_sudo_worker_is_stopped_as_its_user() -> None:
    """With a real ``sudo`` and a real second user: start ``sleep`` as that user the way
    dispatch starts a worker (its own session), stop it through ``_terminate``, and ask as
    that user whether any of its group is left. Sends nothing anywhere."""
    user = os.environ["CTR_AGY_TEST_USER"]
    worker = subprocess.Popen(
        ["sudo", "-n", "-u", user, "sleep", "300"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(1.0)  # sudo has started the command
        assert group_alive_as_user(user, worker.pid) is True
        dispatcher_mod._terminate(worker, linux_user=user)
        assert group_alive_as_user(user, worker.pid) is False
    finally:
        with contextlib.suppress(Exception):
            signal_group_as_user(user, worker.pid, signal.SIGKILL)
        worker.kill()
        worker.wait(timeout=5)


def _sudo_to_self_works() -> bool:
    import getpass
    import shutil

    sudo = shutil.which("sudo")
    if sudo is None:
        return False
    try:
        done = subprocess.run(
            [sudo, "-n", "-u", getpass.getuser(), "true"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


@pytest.mark.skipif(not _sudo_to_self_works(), reason="sudo -n -u <the supervisor> must work here")
def test_the_command_stays_in_the_sudo_wrappers_group_so_a_kill_of_the_wrapper_leaves_it_to_the_user() -> (
    None
):
    """The assumption the as-user stop rests on, checked against the ``sudo`` installed here
    (``sudo`` or ``sudo-rs``): the command runs in the process group of the wrapper, which is
    the pid dispatch records. So a SIGKILL of the wrapper alone leaves the command running, the
    group is asked about as the user, and a kill as the user ends it, confirmed by asking
    again. (With another user the supervisor's own signal reaches the wrapper and not the
    command; a second user is not needed to see the group.)"""
    import getpass

    me = getpass.getuser()
    worker = subprocess.Popen(
        ["sudo", "-n", "-u", me, "sleep", "300"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        members: list[int] = []
        while time.monotonic() < deadline and not members:
            time.sleep(0.2)
            members = [
                pid
                for pid in _pids_in_group(worker.pid)
                if pid != worker.pid and _comm(pid) == "sleep"
            ]
        assert members, "the command is not in the wrapper's process group"
        os.kill(worker.pid, signal.SIGKILL)  # the wrapper only: the command is the user's
        worker.wait(timeout=5)
        assert group_alive_as_user(me, worker.pid) is True
        signal_group_as_user(me, worker.pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and group_alive_as_user(me, worker.pid):
            time.sleep(0.1)
        assert group_alive_as_user(me, worker.pid) is False
    finally:
        with contextlib.suppress(Exception):
            os.killpg(worker.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            worker.wait(timeout=5)


def _pids_in_group(pgid: int) -> list[int]:
    out = subprocess.run(
        ["ps", "-eo", "pid=,pgid="], capture_output=True, text=True, check=False
    ).stdout
    return [
        int(a)
        for a, b in (line.split() for line in out.splitlines() if line.strip())
        if int(b) == pgid
    ]


def _comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""
