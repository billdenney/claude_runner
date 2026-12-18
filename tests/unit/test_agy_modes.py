"""The repair of the group write ``agy``'s file tool leaves off (:mod:`agy.modes`).

The trees have real default ACLs, set with ``setfacl``. What runs as the worker's user runs
as the test's own user, through a run double that drops the ``sudo -n -u <user>`` prefix;
``find -user`` then names the test's own user, or another, to show whose files are touched.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy import AgyBackend
from claude_task_runner.backends.agy.doctor import access_acl, acl_permits
from claude_task_runner.backends.agy.modes import REPAIR_TIMEOUT_S, repair_argv, repair_modes
from claude_task_runner.config import linux_user as linux_user_mod

from .test_backend_agy import _settings as agy_settings_for

ME = pwd.getpwuid(os.getuid()).pw_name
OPERATOR_UID = 54321
"""The uid the default ACL names for the operator; the test reads the ACL for it."""

pytestmark = pytest.mark.skipif(shutil.which("setfacl") is None, reason="setfacl is not installed")


def _setfacl(*args: str) -> None:
    done = subprocess.run(["setfacl", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        pytest.skip(f"this filesystem takes no ACLs: {done.stderr.strip()}")


class _Local:
    """Runs what would run as the worker's user as the test's own, recording each argv."""

    def __init__(self, answer: subprocess.CompletedProcess[str] | Exception | None = None):
        self.answer = answer
        self.argvs: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[1:3] == ["-n", "-u"], cmd
        self.argvs.append(cmd[4:])
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer is not None:
            return self.answer
        assert kwargs["timeout"] == REPAIR_TIMEOUT_S
        return subprocess.run(cmd[4:], capture_output=True, text=True, check=False)


@pytest.fixture(autouse=True)
def sudo_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "shutil.which", lambda name, *a, **k: f"/usr/bin/{name}" if name == "sudo" else None
    )


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    """A directory whose default ACL gives the operator rwx, as the runbook sets it up."""
    path = tmp_path / "reports"
    path.mkdir()
    _setfacl("-m", f"d:u:{OPERATOR_UID}:rwx,d:u:{os.getuid()}:rwx", str(path))
    return path


def _made_as_agy_makes_it(path: Path) -> Path:
    """A file made with mode 0644, as ``agy``'s file tool makes one."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    os.close(fd)
    return path


def _operator_may_write(path: Path) -> bool:
    st = os.lstat(path)
    entries = access_acl(str(path), st.st_mode)
    return acl_permits(entries, OPERATOR_UID, set(), st.st_uid, st.st_gid, os.W_OK)


class TestTheRepair:
    def test_a_file_made_0644_under_a_default_acl_is_closed_to_the_operator_until_repaired(
        self, shared: Path
    ) -> None:
        report = _made_as_agy_makes_it(shared / "report.md")
        assert not _operator_may_write(report)
        assert repair_modes(ME, [str(shared)], run=_Local()) == []
        assert _operator_may_write(report)

    def test_directories_get_group_write_and_search(self, shared: Path) -> None:
        sub = shared / "sub"
        sub.mkdir()
        sub.chmod(0o700)
        repair_modes(ME, [str(shared)], run=_Local())
        assert sub.stat().st_mode & 0o070 == 0o030

    def test_a_symbolic_link_is_not_followed(self, shared: Path, tmp_path: Path) -> None:
        outside = tmp_path / "outside.txt"
        outside.write_text("")
        outside.chmod(0o644)
        (shared / "link").symlink_to(outside)
        outside_dir = tmp_path / "outside-dir"
        outside_dir.mkdir()
        outside_dir.chmod(0o755)
        (shared / "dirlink").symlink_to(outside_dir)
        repair_modes(ME, [str(shared)], run=_Local())
        assert outside.stat().st_mode & 0o777 == 0o644
        assert outside_dir.stat().st_mode & 0o777 == 0o755

    def test_a_file_another_user_owns_is_left_alone(self, shared: Path) -> None:
        """``find -user`` names the worker: the test's own files stand for the operator's
        when the repair runs for another user."""
        mine = _made_as_agy_makes_it(shared / "operators.md")
        repair_modes("root", [str(shared)], run=_Local())
        assert not _operator_may_write(mine)

    def test_one_find_per_root_with_each_path_one_argument(self, tmp_path: Path) -> None:
        odd = tmp_path / "a dir; rm -rf x"
        odd.mkdir()
        run = _Local()
        repair_modes(ME, [str(odd), str(tmp_path)], run=run)
        assert [argv[:3] for argv in run.argvs] == [
            ["find", "-P", str(odd)],
            ["find", "-P", str(tmp_path)],
        ]
        assert run.argvs[0] == repair_argv(ME, str(odd))

    def test_a_find_that_fails_is_reported_not_raised(self, tmp_path: Path) -> None:
        failed = subprocess.CompletedProcess([], 1, "", "chmod: Operation not permitted\n")
        got = repair_modes(ME, [str(tmp_path)], run=_Local(failed))
        assert got == [f"{tmp_path}: find as {ME} exited 1: chmod: Operation not permitted"]

    @pytest.mark.parametrize(
        "error",
        [subprocess.TimeoutExpired(["sudo"], REPAIR_TIMEOUT_S), FileNotFoundError("sudo")],
        ids=["timeout", "no-sudo"],
    )
    def test_a_sudo_that_does_not_run_is_reported_not_raised(
        self, tmp_path: Path, error: Exception
    ) -> None:
        got = repair_modes(ME, [str(tmp_path), str(tmp_path / "b")], run=_Local(error))
        assert len(got) == 2
        assert got[0].startswith(f"{tmp_path}: ")


class TestWhatTheBackendRepairs:
    @pytest.fixture
    def worker_is_another_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")

    def _calls(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **agy: Any
    ) -> tuple[list[tuple[str, list[str]]], Path]:
        from claude_task_runner.backends import agy as agy_mod

        seen: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(
            agy_mod,
            "repair_modes",
            lambda user, roots: seen.append((user, list(roots))) or [],
        )
        queue = tmp_path / "queue"
        (queue / ".claude_task_runner" / "sidecar" / "t1").mkdir(parents=True)
        settings = agy_settings_for(tmp_path, **agy)
        AgyBackend().repair_after_run("t1", queue, "agyuser", settings)
        return seen, queue

    def test_each_write_root_and_the_task_s_sidecar_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_is_another_user: None
    ) -> None:
        seen, queue = self._calls(
            monkeypatch, tmp_path, write_roots=[str(tmp_path / "r1"), str(tmp_path / "r2")]
        )
        assert seen == [
            (
                "agyuser",
                [
                    str(tmp_path / "r1"),
                    str(tmp_path / "r2"),
                    str(queue / ".claude_task_runner" / "sidecar" / "t1"),
                ],
            )
        ]

    def test_a_task_without_a_sidecar_directory_has_only_the_write_roots(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_is_another_user: None
    ) -> None:
        from claude_task_runner.backends import agy as agy_mod

        seen: list[list[str]] = []
        monkeypatch.setattr(
            agy_mod, "repair_modes", lambda user, roots: seen.append(list(roots)) or []
        )
        queue = tmp_path / "queue"
        (queue / ".claude_task_runner" / "sidecar").mkdir(parents=True)
        settings = agy_settings_for(tmp_path, write_roots=[str(tmp_path / "r1")])
        AgyBackend().repair_after_run("t2", queue, "agyuser", settings)
        assert seen == [[str(tmp_path / "r1")]]

    @pytest.mark.parametrize("user", [None, ""])
    def test_a_run_without_a_separate_user_has_nothing_to_repair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str | None
    ) -> None:
        from claude_task_runner.backends import agy as agy_mod

        monkeypatch.setattr(agy_mod, "repair_modes", lambda *a: pytest.fail("repaired"))
        settings = agy_settings_for(tmp_path)
        assert AgyBackend().repair_after_run("t1", tmp_path, user, settings) == []

    def test_the_supervisor_s_own_user_has_nothing_to_repair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends import agy as agy_mod

        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "agyuser")
        monkeypatch.setattr(agy_mod, "repair_modes", lambda *a: pytest.fail("repaired"))
        assert (
            AgyBackend().repair_after_run("t1", tmp_path, "agyuser", agy_settings_for(tmp_path))
            == []
        )
