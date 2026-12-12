"""Running a command, and asking a yes/no question, as another Linux user."""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from claude_task_runner.as_user import AsUserError, ask, can, run_as_user
from claude_task_runner.config.linux_user import SudoUnavailable, sudo_command


@pytest.fixture(autouse=True)
def sudo_on_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    real = __import__("shutil").which
    monkeypatch.setattr(
        "shutil.which", lambda name, *a, **k: "/usr/bin/sudo" if name == "sudo" else real(name)
    )
    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_dir=f"/home/{name}") if name == "bob" else _no(name),
    )


def _no(name: str) -> Any:
    raise KeyError(name)


class Recorder:
    def __init__(self, reply: subprocess.CompletedProcess[str] | Exception) -> None:
        self.reply = reply
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((cmd, kwargs))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _done(out: str = "", code: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


class TestTheOneCommandLineBuilder:
    def test_sudo_is_not_optional(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda *a, **k: None)
        with pytest.raises(SudoUnavailable, match=r"sudo not on PATH"):
            sudo_command("bob", ["true"])

    def test_with_a_home_it_is_the_whole_environment(self) -> None:
        assert sudo_command("bob", ["claude", "-p"], home="/home/bob").argv == [
            "/usr/bin/sudo", "-n", "-u", "bob", "env", "HOME=/home/bob", "claude", "-p",
        ]  # fmt: skip

    def test_without_one_it_is_the_plain_command(self) -> None:
        assert sudo_command("bob", ["true"]).argv == ["/usr/bin/sudo", "-n", "-u", "bob", "true"]


class TestRunning:
    def test_it_runs_from_the_root_with_only_a_path_and_the_input_it_was_given(self) -> None:
        rec = Recorder(_done("out"))
        got = run_as_user("bob", ["cat"], input="text", run=rec)
        assert got.stdout == "out"
        ((cmd, kwargs),) = rec.calls
        assert cmd == ["/usr/bin/sudo", "-n", "-u", "bob", "cat"]
        assert kwargs["cwd"] == "/"
        assert set(kwargs["env"]) == {"PATH"}
        assert kwargs["input"] == "text"
        assert kwargs["check"] is False

    def test_the_users_home_is_pinned_on_request(self) -> None:
        rec = Recorder(_done())
        run_as_user("bob", ["claude"], set_home=True, run=rec)
        assert rec.calls[0][0][4:7] == ["env", "HOME=/home/bob", "claude"]

    @pytest.mark.parametrize(
        ("user", "reply", "why"),
        [
            ("bob", subprocess.TimeoutExpired("sudo", 15), "timed out"),
            ("bob", OSError("exec format"), "exec format"),
            ("nobody-here", _done(), "nobody-here"),
        ],
        ids=["timeout", "oserror", "no-such-user"],
    )
    def test_a_command_that_could_not_run_is_an_error(
        self, user: str, reply: Any, why: str
    ) -> None:
        with pytest.raises(AsUserError, match=why):
            run_as_user(user, ["true"], set_home=True, run=Recorder(reply))

    def test_no_sudo_is_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda *a, **k: None)
        with pytest.raises(AsUserError, match=r"sudo not on PATH"):
            run_as_user("bob", ["true"], run=Recorder(_done()))

    def test_a_command_that_ran_and_failed_is_a_result_not_an_error(self) -> None:
        got = run_as_user("bob", ["false"], run=Recorder(_done(code=1, err="no")))
        assert got.returncode == 1


class TestAsking:
    @pytest.mark.parametrize(
        ("reply", "answer"),
        [
            (_done("yes\n"), True),
            (_done("no\n"), False),
            (
                _done("", 1, "sudo: a password is required\n"),
                None,
            ),  # sudo's refusal exits 1, as test does
            (_done("maybe\n"), None),
            (_done(""), None),
            (_done("yes\n", 2), None),
            (subprocess.TimeoutExpired("sudo", 15), None),
            (OSError("nope"), None),
        ],
        ids=["yes", "no", "refused", "garbage", "silent", "failed-after-yes", "timeout", "oserror"],
    )
    def test_only_a_printed_answer_is_one(self, reply: Any, answer: bool | None) -> None:
        assert ask("bob", 'echo "$1"', "x", run=Recorder(reply)) is answer

    def test_the_script_and_its_arguments_are_what_is_run(self) -> None:
        rec = Recorder(_done("yes\n"))
        ask("bob", "SCRIPT", "a", "b", run=rec)
        assert rec.calls[0][0][4:] == ["sh", "-c", "SCRIPT", "sh", "a", "b"]

    def test_a_sudo_that_refuses_is_not_the_answer_no(self) -> None:
        refused = Recorder(_done("", 1, "sudo: a password is required"))
        assert can("bob", "-r", "/x", run=refused) is None

    def test_test_is_asked_through_the_same_script(self, tmp_path: Path) -> None:
        def local(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.run(cmd[4:], capture_output=True, text=True, check=False)

        (tmp_path / "here").write_text("x")
        assert can("bob", "-f", str(tmp_path / "here"), run=local) is True
        assert can("bob", "-f", str(tmp_path / "gone"), run=local) is False
        assert can("bob", "-d", str(tmp_path), run=local) is True
        assert can("bob", "-w", "/proc/version", run=local) is (os.geteuid() == 0)
