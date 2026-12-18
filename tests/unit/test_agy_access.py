"""The doctor's ``agy_access`` check: what the supervisor and an agy worker share.

The ACLs here are real, set with ``setfacl`` on temporary directories (the owner may set
any entry, for any uid); what runs as the worker's user runs as the test's own user, by
a run double that drops the ``sudo -n -u <user>`` prefix.
"""

from __future__ import annotations

import errno
import grp
import os
import pwd
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy import doctor as doctor_mod
from claude_task_runner.backends.agy.doctor import (
    PROBE_PREFIX,
    AclUnreadable,
    agy_checks,
    check_agy_access,
    default_acl,
    parse_posix_acl,
)
from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.doctor.checks import CheckStatus

from .test_agy_guard import STUB_GUARD

WORKER_UID = 54321
ME = pwd.getpwuid(os.getuid()).pw_name

pytestmark = pytest.mark.skipif(shutil.which("setfacl") is None, reason="setfacl is not installed")


def _setfacl(*args: str) -> None:
    done = subprocess.run(["setfacl", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        pytest.skip(f"this filesystem takes no ACLs: {done.stderr.strip()}")


def _share(path: Path, *, worker: str = "rwx", me: str = "rwx", mask: str | None = None) -> None:
    entries = [f"d:u:{WORKER_UID}:{worker}", f"d:u:{os.getuid()}:{me}"]
    if mask is not None:
        entries.append(f"d:m:{mask}")
    _setfacl("-m", ",".join(entries), str(path))


class _AsWorker:
    """Runs what the doctor runs as the worker as the test's own user. ``probe`` replaces
    the answer of the write probe: ``"no"``, ``"kept"`` (the file is made and left, and
    every later ``rm`` as the user fails), ``"timeout"`` (the file is made, then the call
    times out) or ``None`` to run the real script."""

    def __init__(self, probe: str | None = None, *, rm_works: bool = True) -> None:
        self.probe = probe
        self.rm_works = rm_works
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        assert cmd[1:4] == ["-n", "-u", "agyuser"], cmd
        tail = cmd[4:]
        if tail == ["true"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if tail[0] == "rm":
            if not self.rm_works:
                return subprocess.CompletedProcess(cmd, 1, "", "rm: Permission denied\n")
            return subprocess.run(tail, capture_output=True, text=True, check=False)
        assert tail[:2] == ["sh", "-c"], cmd
        directory, name = tail[-2], tail[-1]
        if self.probe == "no":
            return subprocess.CompletedProcess(
                cmd, 0, "no\n", f"sh: 1: cannot create {directory}/{name}: Permission denied\n"
            )
        if self.probe in ("kept", "timeout"):
            Path(directory, name).write_text("")
            if self.probe == "timeout":
                raise subprocess.TimeoutExpired(cmd, 15)
            return subprocess.CompletedProcess(cmd, 0, "kept\n", "")
        return subprocess.run(tail, capture_output=True, text=True, check=False)


@pytest.fixture(autouse=True)
def worker_is_agyuser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: ME)
    real = pwd.getpwnam

    def getpwnam(name: str) -> Any:
        if name == "agyuser":
            return pwd.struct_passwd(("agyuser", "x", WORKER_UID, WORKER_UID, "", "/", "/bin/sh"))
        return real(name)

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(
        "shutil.which", lambda name, *a, **k: f"/usr/bin/{name}" if name == "sudo" else None
    )


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    """A queue whose sidecar directory has one task directory, a workspace directory with
    one workspace, and one reports directory: every one shared as the runbook says."""
    queue = tmp_path / "queue"
    sidecar = queue / ".claude_task_runner" / "sidecar"
    task = sidecar / "t1"
    task.mkdir(parents=True)
    work = tmp_path / "agy-work"
    (work / "t1").mkdir(parents=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    for path in (sidecar, task, reports):
        _share(path)
    return {"queue": queue, "sidecar": sidecar, "task": task, "work": work, "reports": reports}


def _settings(world: dict[str, Path], **agy: Any) -> Settings:
    root = world["queue"].parent
    guard = root / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    data = load_defaults()
    data["accounts"] = [
        {
            "name": "ag",
            "backend": "agy",
            "config_dir": str(root),
            "linux_user": "agyuser",
        }
    ]
    data["backends"] = {
        "agy": {
            "enabled": True,
            "git_guard": str(guard),
            "state_dir": str(root / "state"),
            "workspace_template": str(world["work"] / "{task_id}"),
            "write_roots": [str(world["reports"])],
            **agy,
        }
    }
    return Settings.model_validate(data)


def _check(world: dict[str, Path], run: _AsWorker | None = None, **agy: Any) -> Any:
    return check_agy_access(_settings(world, **agy), world["queue"], run=run or _AsWorker())


def _probes_left(*dirs: Path) -> list[Path]:
    return [p for d in dirs for p in d.iterdir() if p.name.startswith(PROBE_PREFIX)]


class TestShared:
    def test_everything_shared_as_the_runbook_says_passes(self, world: dict[str, Path]) -> None:
        run = _AsWorker()
        got = _check(world, run)
        assert got.status is CheckStatus.PASS, got.remediation
        assert got.detail == (
            f"the supervisor lists the workspaces in {world['work']}; agyuser writes 2 shared "
            "directories, each with default ACL entries for it and the operator"
        )
        probes = [c[-2] for c in run.commands if c[4:6] == ["sh", "-c"]]
        assert probes == [str(world["sidecar"]), str(world["reports"])]
        assert _probes_left(world["sidecar"], world["reports"]) == []

    def test_it_is_one_of_the_agy_checks(self, world: dict[str, Path]) -> None:
        names = [check.__code__.co_names for check in agy_checks(_settings(world), world["queue"])]
        assert any("check_agy_access" in n for n in names)

    def test_no_agy_account_of_another_user_has_nothing_to_check(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "agyuser")
        run = _AsWorker()
        got = _check(world, run)
        assert (got.status, got.detail) == (
            CheckStatus.PASS,
            "no agy account runs as another user",
        )
        assert run.commands == []


class TestTheSupervisorsSide:
    def test_a_workspace_it_cannot_list_is_a_fail_with_the_acl_to_set(
        self, world: dict[str, Path]
    ) -> None:
        (world["work"] / "t1").chmod(0)
        try:
            got = _check(world)
        finally:
            (world["work"] / "t1").chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert (
            f"the supervisor cannot list {world['work'] / 't1'}: Permission denied"
            in got.remediation
        )
        assert (
            f"sudo -u agyuser setfacl -m u:{ME}:rx -m d:u:{ME}:rx {world['work']}"
            in got.remediation
        )

    def test_the_directory_of_the_workspaces_it_cannot_list_is_a_fail(
        self, world: dict[str, Path]
    ) -> None:
        world["work"].chmod(0o300)
        try:
            got = _check(world)
        finally:
            world["work"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert f"the supervisor cannot list {world['work']}: Permission denied" in got.remediation

    def test_a_group_the_process_lacks_is_named_as_the_cause(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The failure this check was written for: the operator joined the workspaces'
        group, but the supervisor's process started before that and does not have it."""
        world["work"].chmod(0o070)
        gid = world["work"].stat().st_gid
        monkeypatch.setattr(os, "getgroups", lambda: [])
        monkeypatch.setattr(os, "getegid", lambda: -1)
        monkeypatch.setattr(
            grp, "getgrgid", lambda g: grp.struct_group(("agy-worker", "x", gid, [ME]))
        )
        try:
            got = _check(world)
        finally:
            world["work"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert f"{ME} is in its group agy-worker but the running process is not" in got.remediation

    def test_a_group_the_process_has_is_not_named(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world["work"].chmod(0o070)
        try:
            got = _check(world)
        finally:
            world["work"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert "running process is not" not in got.remediation

    def test_no_workspace_template_is_not_checked_and_so_a_warning(
        self, world: dict[str, Path]
    ) -> None:
        got = _check(world, workspace_template="")
        assert got.status is CheckStatus.WARN
        assert "not checked: no workspace_template" in got.remediation


class TestTheWorkersWrites:
    def test_a_directory_it_cannot_write_is_a_fail_naming_it(self, world: dict[str, Path]) -> None:
        got = _check(world, _AsWorker("no"))
        assert got.status is CheckStatus.FAIL
        assert (
            f"agyuser cannot create a file in {world['sidecar']}: sh: 1: cannot create "
            in got.remediation
        )
        assert f"agyuser cannot create a file in {world['reports']}" in got.remediation

    def test_a_probe_it_cannot_remove_is_removed_again_and_named(
        self, world: dict[str, Path]
    ) -> None:
        got = _check(world, _AsWorker("kept"))
        assert got.status is CheckStatus.FAIL
        assert f"agyuser can create a file in {world['sidecar']} but not remove it" in (
            got.remediation
        )
        assert _probes_left(world["sidecar"], world["reports"]) == []

    def test_a_probe_that_stays_is_named_for_the_operator_to_remove(
        self, world: dict[str, Path]
    ) -> None:
        got = _check(world, _AsWorker("kept", rm_works=False))
        left = _probes_left(world["sidecar"])
        assert len(left) == 1
        assert got.status is CheckStatus.FAIL
        assert f"the doctor's probe {left[0]} could not be removed" in got.remediation

    def test_a_timeout_leaves_no_probe_and_is_not_a_pass(self, world: dict[str, Path]) -> None:
        got = _check(world, _AsWorker("timeout"))
        assert _probes_left(world["sidecar"], world["reports"]) == []
        assert got.status is CheckStatus.WARN
        assert f"not checked: agyuser in {world['sidecar']}: could not ask" in got.remediation

    def test_a_real_write_is_made_never_test_w(self, world: dict[str, Path]) -> None:
        world["reports"].chmod(0o500)
        try:
            got = _check(world)
        finally:
            world["reports"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert f"agyuser cannot create a file in {world['reports']}" in got.remediation

    def test_a_sudo_that_does_not_work_writes_nothing(self, world: dict[str, Path]) -> None:
        def refuse(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required\n")

        got = check_agy_access(_settings(world), world["queue"], run=refuse)  # type: ignore[arg-type]
        assert got.status is CheckStatus.FAIL
        assert "agyuser: sudo -n -u agyuser true exited 1" in got.remediation
        assert "nothing was written as it" in got.remediation

    def test_no_sidecar_directory_yet_is_a_warning(self, world: dict[str, Path]) -> None:
        shutil.rmtree(world["sidecar"])
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert f"not checked: {world['sidecar']} does not exist yet" in got.remediation


class TestTheDefaultAcls:
    def test_a_task_directory_without_them_is_a_fail_with_the_fix(
        self, world: dict[str, Path]
    ) -> None:
        _setfacl("-k", str(world["task"]))
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert (
            f"{world['task']} has no default ACL entry giving agyuser and {ME} rwx"
            in got.remediation
        )
        assert f"setfacl -d -m u:agyuser:rwx,u:{ME}:rwx {world['task']}" in got.remediation

    def test_one_without_the_operator_names_only_the_operator(self, world: dict[str, Path]) -> None:
        _setfacl("-x", f"d:u:{os.getuid()}", str(world["reports"]))
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"{world['reports']} has no default ACL entry giving {ME} rwx" in got.remediation

    def test_a_mask_that_takes_write_away_is_a_fail(self, world: dict[str, Path]) -> None:
        _share(world["sidecar"], mask="rx")
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"{world['sidecar']} has no default ACL entry giving agyuser and {ME} rwx" in (
            got.remediation
        )

    def test_an_acl_that_cannot_be_read_is_not_a_pass(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unsupported(path: str, name: str) -> bytes:
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        monkeypatch.setattr(os, "getxattr", unsupported)
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert f"not checked: the default ACL of {world['sidecar']} could not be read" in (
            got.remediation
        )

    def test_no_extended_attributes_at_all_is_not_a_pass(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delattr(os, "getxattr")
        assert _check(world).status is CheckStatus.WARN


class TestWriteRoots:
    def test_none_named_is_a_warning_that_says_to_name_them(self, world: dict[str, Path]) -> None:
        got = _check(world, write_roots=[])
        assert got.status is CheckStatus.WARN
        assert "[backends.agy].write_roots is empty" in got.remediation
        assert "Name the directories the tasks write reports to" in got.remediation

    def test_one_that_is_not_a_directory_is_a_fail(self, world: dict[str, Path]) -> None:
        missing = world["queue"].parent / "nowhere"
        got = _check(world, write_roots=[str(world["reports"]), str(missing)])
        assert got.status is CheckStatus.FAIL
        assert f"[backends.agy].write_roots names {missing}, which is not a directory" in (
            got.remediation
        )

    def test_an_entry_that_cannot_be_expanded_is_refused_when_the_settings_load(
        self, world: dict[str, Path]
    ) -> None:
        with pytest.raises(ValueError, match="write_roots"):
            _settings(world, write_roots=["~no-such-user-zz9/reports"])


class TestTheAclReader:
    def test_the_kernel_form_setfacl_writes(self, tmp_path: Path) -> None:
        _setfacl("-m", f"d:u:12345:rwx,d:u:{os.getuid()}:r-x", str(tmp_path))
        entries = default_acl(str(tmp_path))
        assert entries[(0x02, 12345)] == 7
        assert entries[(0x02, os.getuid())] == 5
        assert entries[(0x10, -1)] == 7

    def test_a_directory_without_one_has_none(self, tmp_path: Path) -> None:
        (tmp_path / "plain").mkdir()
        assert default_acl(str(tmp_path / "plain")) == {}

    def test_a_known_blob(self) -> None:
        blob = bytes.fromhex(
            "02000000"
            "01000700ffffffff"
            "020007003930000"
            "0"
            "04000000ffffffff"
            "10000500ffffffff"
            "20000000ffffffff"
        )
        assert parse_posix_acl(blob) == {
            (0x01, -1): 7,
            (0x02, 12345): 7,
            (0x04, -1): 0,
            (0x10, -1): 5,
            (0x20, -1): 0,
        }

    @pytest.mark.parametrize(
        "blob", [b"", b"\x02\x00\x00", bytes.fromhex("01000000"), bytes.fromhex("0200000001")]
    )
    def test_a_blob_that_is_not_one_is_refused(self, blob: bytes) -> None:
        with pytest.raises(ValueError):
            parse_posix_acl(blob)

    def test_a_path_that_cannot_be_read_raises(self, tmp_path: Path) -> None:
        with pytest.raises(AclUnreadable):
            default_acl(str(tmp_path / "missing"))


def test_the_check_is_named_in_the_module_exports() -> None:
    assert "check_agy_access" in doctor_mod.__all__
