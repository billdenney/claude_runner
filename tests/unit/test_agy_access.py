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
import shlex
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy import doctor as doctor_mod
from claude_task_runner.backends.agy.doctor import (
    PROBE_PREFIX,
    AclUnreadable,
    _write_probe,
    acl_permits,
    agy_checks,
    check_agy_access,
    default_acl,
    parse_posix_acl,
)
from claude_task_runner.backends.agy.modes import repair_argv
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
            f"the supervisor lists the workspaces in {world['work']}; agyuser wrote 3 shared "
            "directories, each with a default ACL that lets it and the operator use what the "
            "other makes there (the operator's groups are this process's own)"
        )
        probes = [c[-2] for c in run.commands if c[4:6] == ["sh", "-c"]]
        assert probes == [str(world["sidecar"]), str(world["task"]), str(world["reports"])]
        assert _probes_left(world["sidecar"], world["task"], world["reports"]) == []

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
        assert f"sudo -u {ME} setfacl -m u:{ME}:rx {world['work'] / 't1'}" in got.remediation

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

    @pytest.fixture
    def not_the_owner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The supervisor runs as another uid than the one that owns the test's directories,
        with its user still named ``ME``, and its process has none of its groups."""
        real = pwd.getpwuid
        monkeypatch.setattr(os, "getuid", lambda: 99999)
        monkeypatch.setattr(
            pwd,
            "getpwuid",
            lambda uid: (
                pwd.struct_passwd((ME, "x", 99999, 99999, "", "/", "/bin/sh"))
                if uid == 99999
                else real(uid)
            ),
        )
        monkeypatch.setattr(os, "getgroups", lambda: [])
        monkeypatch.setattr(os, "getegid", lambda: -1)

    def test_a_group_the_process_lacks_is_named_as_the_cause(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, not_the_owner: None
    ) -> None:
        """The failure this check was written for: the operator joined the workspaces'
        group, whose bits would let it in, but the supervisor's process started before
        that and does not have it."""
        gid = world["work"].stat().st_gid
        monkeypatch.setattr(
            grp, "getgrgid", lambda g: grp.struct_group(("agy-worker", "x", gid, [ME]))
        )
        world["work"].chmod(0o050)
        try:
            got = _check(world)
        finally:
            world["work"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert (
            f"{ME} is in its group agy-worker, which would let it in, but the running "
            "process is not" in got.remediation
        )

    def test_a_group_whose_bits_would_not_let_it_in_is_not_named(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, not_the_owner: None
    ) -> None:
        gid = world["work"].stat().st_gid
        monkeypatch.setattr(
            grp, "getgrgid", lambda g: grp.struct_group(("agy-worker", "x", gid, [ME]))
        )
        world["work"].chmod(0o000)
        try:
            got = _check(world)
        finally:
            world["work"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert "running process is not" not in got.remediation

    def test_the_directory_on_the_way_that_refuses_is_named_with_its_own_fix(
        self, world: dict[str, Path]
    ) -> None:
        inner = world["work"] / "inner"
        inner.mkdir()
        world["work"].chmod(0o600)
        try:
            got = _check(world, workspace_template=str(inner / "{task_id}"))
        finally:
            world["work"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert (
            f"the supervisor cannot list {inner}: Permission denied at {world['work']}"
            in got.remediation
        )
        assert f"sudo -u {ME} setfacl -m u:{ME}:x {world['work']}" in got.remediation
        assert f"setfacl -m u:{ME}:rx -m d:u:{ME}:rx" not in got.remediation

    def test_a_workspace_directory_that_is_not_there_is_named_with_no_acl_to_set(
        self, world: dict[str, Path]
    ) -> None:
        missing = world["work"] / "nowhere"
        got = _check(world, workspace_template=str(missing / "{task_id}"))
        assert got.status is CheckStatus.FAIL
        assert f"the supervisor cannot list {missing}: it does not exist" in got.remediation
        assert "setfacl -m u:" not in got.remediation
        assert "sudo -u ?" not in got.remediation

    def test_a_listing_that_fails_the_second_time_is_reported_not_raised(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = os.scandir
        calls: list[str] = []

        def flaky(path: Any = ".") -> Any:
            if str(path) == str(world["work"]):
                calls.append(str(path))
                if len(calls) == 2:
                    raise PermissionError(13, "Permission denied")
            return real(path)

        monkeypatch.setattr(os, "scandir", flaky)
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"the supervisor cannot list {world['work']}: Permission denied" in got.remediation

    def test_no_workspace_template_does_not_apply_and_still_passes(
        self, world: dict[str, Path]
    ) -> None:
        got = _check(world, workspace_template="")
        assert got.status is CheckStatus.PASS, got.remediation
        assert got.detail.startswith(
            "the workspaces are the tasks' own directories (no workspace_template); agyuser wrote"
        )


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
        assert f"the doctor's probe {left[0]} may be left behind (rm: Permission denied)" in (
            got.remediation
        )

    def test_a_timeout_leaves_no_probe_and_is_a_fail(self, world: dict[str, Path]) -> None:
        got = _check(world, _AsWorker("timeout"))
        assert _probes_left(world["sidecar"], world["task"], world["reports"]) == []
        assert got.status is CheckStatus.FAIL
        assert f"the probe as agyuser in {world['sidecar']} could not run" in got.remediation

    def test_the_probe_is_removed_as_the_user_where_the_supervisor_cannot_look(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The supervisor may not be able to see into the directory at all, the case this
        check is for: the clean-up after a failed probe never asks it."""
        monkeypatch.setattr(os.path, "lexists", lambda path: False)
        monkeypatch.setattr(os.path, "exists", lambda path: False)
        run = _AsWorker("timeout")
        _check(world, run)
        removals = [c[-1] for c in run.commands if c[4] == "rm"]
        assert len(removals) == 3
        assert all(Path(r).name.startswith(PROBE_PREFIX) for r in removals)
        assert _probes_left(world["sidecar"], world["task"], world["reports"]) == []

    def test_a_file_already_at_the_probe_s_path_is_left_alone(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Fixed:
            hex = "fixed"

        monkeypatch.setattr("uuid.uuid4", lambda: Fixed())
        there = world["reports"] / f"{PROBE_PREFIX}fixed"
        there.write_text("not the doctor's")
        failed = _write_probe("agyuser", str(world["reports"]), _AsWorker())
        assert failed is not None and "cannot create a file" in failed
        assert there.read_text() == "not the doctor's"

    def test_a_task_directory_it_cannot_write_is_a_fail(self, world: dict[str, Path]) -> None:
        world["task"].chmod(0o500)
        try:
            got = _check(world)
        finally:
            world["task"].chmod(0o755)
        assert got.status is CheckStatus.FAIL
        assert f"agyuser cannot create a file in {world['task']}" in got.remediation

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

    def test_the_newest_task_directory_is_the_one_written(self, world: dict[str, Path]) -> None:
        older = world["sidecar"] / "a-older"
        older.mkdir()
        _share(older)
        os.utime(older, (1, 1))
        run = _AsWorker()
        _check(world, run)
        probes = [c[-2] for c in run.commands if c[4:6] == ["sh", "-c"]]
        assert probes == [str(world["sidecar"]), str(world["task"]), str(world["reports"])]

    def test_no_task_directory_is_not_claimed_as_written(self, world: dict[str, Path]) -> None:
        world["task"].rmdir()
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert (
            f"not checked: {world['sidecar']} has no task directory yet, so none was written "
            "as agyuser" in got.remediation
        )

    def test_no_sidecar_directory_yet_is_a_warning(self, world: dict[str, Path]) -> None:
        shutil.rmtree(world["sidecar"])
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert f"not checked: {world['sidecar']} does not exist yet" in got.remediation


class TestTheDefaultAcls:
    """A default ACL is the ACL of a file made later: its owner is the file's maker and its
    owning group the maker's (the directory's when it is setgid), never the directory's
    owner. Each of the two must be able to use what the other makes."""

    def _only(self, world: dict[str, Path], entries: str, *, setgid: bool = False) -> None:
        for path in (world["sidecar"], world["task"], world["reports"]):
            _setfacl("-b", str(path))
            _setfacl("-m", entries, str(path))
            if setgid:
                path.chmod(path.stat().st_mode | 0o2000)

    def test_none_at_all_says_one_is_required(self, world: dict[str, Path]) -> None:
        _setfacl("-b", str(world["task"]))
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"{world['task']} has no default ACL; one is required" in got.remediation
        assert f"setfacl -d -m u:agyuser:rwx,u:{ME}:rwx {world['task']}" in got.remediation

    def test_the_owner_entry_does_not_share_what_the_other_makes(
        self, world: dict[str, Path]
    ) -> None:
        """The operator owns the directory and the default owner entry is rwx, but a file
        the worker makes is the worker's: the operator would be denied it."""
        self._only(world, f"d:u::rwx,d:u:{WORKER_UID}:rwx,d:g::---,d:m::rwx,d:o::---")
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert (
            f"{world['reports']}: by its default ACL, {ME} cannot read, write and enter what "
            "agyuser makes there" in got.remediation
        )
        assert "agyuser cannot read" not in got.remediation
        assert f"setfacl -d -m u:{ME}:rwx {world['reports']}" in got.remediation

    def test_a_mask_that_takes_write_away_is_a_fail_both_ways(self, world: dict[str, Path]) -> None:
        _share(world["sidecar"], mask="rx")
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"{ME} cannot read, write and enter what agyuser makes" in got.remediation
        assert f"agyuser cannot read, write and enter what {ME} makes" in got.remediation

    def test_named_groups_share_it(self, world: dict[str, Path]) -> None:
        self._only(
            world,
            f"d:u::rwx,d:g::---,d:g:{WORKER_UID}:rwx,d:g:{os.getgid()}:rwx,d:m::rwx,d:o::---",
        )
        got = _check(world)
        assert got.status is CheckStatus.PASS, got.remediation

    def test_the_owning_group_of_a_setgid_directory_shares_it(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gid = world["reports"].stat().st_gid
        monkeypatch.setattr(os, "getgrouplist", lambda name, base: [base, gid])
        self._only(world, "d:u::rwx,d:g::rwx,d:m::rwx,d:o::---", setgid=True)
        got = _check(world)
        assert got.status is CheckStatus.PASS, got.remediation

    def test_without_setgid_the_owning_group_is_the_maker_s(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The worker is in the directory's group, but without setgid what the operator
        makes gets the operator's group, which the worker is in, and what the worker makes
        gets the worker's, which the operator is not in."""
        gid = world["reports"].stat().st_gid
        monkeypatch.setattr(os, "getgrouplist", lambda name, base: [base, gid])
        self._only(world, "d:u::rwx,d:g::rwx,d:m::rwx,d:o::---")
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"{ME} cannot read, write and enter what agyuser makes" in got.remediation
        assert f"agyuser cannot read, write and enter what {ME} makes" not in got.remediation

    def test_groups_are_not_added_together(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The worker is in two groups, one giving r-x and the other -w-: no one entry
        holds rwx, so the kernel grants none of it."""
        gid = world["reports"].stat().st_gid
        monkeypatch.setattr(os, "getgrouplist", lambda name, base: [base, gid, 4242])
        self._only(
            world,
            f"d:u::rwx,d:u:{os.getuid()}:rwx,d:g::rx,d:g:4242:w,d:m::rwx,d:o::---",
            setgid=True,
        )
        got = _check(world)
        assert got.status is CheckStatus.FAIL
        assert f"agyuser cannot read, write and enter what {ME} makes" in got.remediation

    def test_root_is_not_bound_by_them_so_none_is_judged(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._only(world, "d:u::rwx,d:g::---,d:o::---")
        real = pwd.getpwuid
        monkeypatch.setattr(os, "getuid", lambda: 0)
        monkeypatch.setattr(
            pwd,
            "getpwuid",
            lambda uid: (
                pwd.struct_passwd(("root", "x", 0, 0, "", "/root", "/bin/sh"))
                if uid == 0
                else real(uid)
            ),
        )
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert "not checked: the doctor runs as root, which ACLs do not bind" in got.remediation


class TestAclPermits:
    """:func:`acl_permits` on hand-made entries, against the kernel's order of checks."""

    USER_OBJ, USER, GROUP_OBJ, GROUP, MASK, OTHER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20

    def test_the_owner_gets_the_owner_entry_unmasked(self) -> None:
        e = {(self.USER_OBJ, -1): 7, (self.MASK, -1): 0}
        assert acl_permits(e, 5, set(), 5, 9, 7) is True

    def test_a_named_user_goes_through_the_mask(self) -> None:
        e = {(self.USER_OBJ, -1): 7, (self.USER, 6): 7, (self.MASK, -1): 5}
        assert acl_permits(e, 6, set(), 5, 9, 7) is False
        assert acl_permits(e, 6, set(), 5, 9, 5) is True

    def test_one_group_entry_must_hold_every_bit(self) -> None:
        e = {(self.GROUP_OBJ, -1): 5, (self.GROUP, 42): 2, (self.MASK, -1): 7}
        assert acl_permits(e, 6, {9, 42}, 5, 9, 7) is False
        assert acl_permits(e, 6, {9, 42}, 5, 9, 5) is True
        assert acl_permits(e, 6, {9, 42}, 5, 9, 2) is True

    def test_a_matching_group_that_falls_short_shuts_out_other(self) -> None:
        e = {(self.GROUP, 42): 1, (self.OTHER, -1): 7, (self.MASK, -1): 7}
        assert acl_permits(e, 6, {42}, 5, 9, 7) is False
        assert acl_permits(e, 6, set(), 5, 9, 7) is True

    def test_an_acl_that_cannot_be_read_is_not_a_pass(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unsupported(path: str, name: str, **kwargs: Any) -> bytes:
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


class TestFilesTheOperatorCannotWrite:
    """The worker's files under the shared directories, judged by the ACL each has now.
    Here the test's own uid stands for the worker, which owns what the test makes, and the
    operator is another uid that the default ACLs name."""

    OPERATOR = 99999

    @pytest.fixture
    def swapped(self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
        real_uid, real_getpwuid, real_getpwnam = os.getuid(), pwd.getpwuid, pwd.getpwnam
        for path in (world["sidecar"], world["task"], world["reports"]):
            _setfacl("-b", str(path))
            _setfacl("-m", f"d:u:{self.OPERATOR}:rwx,d:u:{real_uid}:rwx", str(path))
        monkeypatch.setattr(os, "getuid", lambda: self.OPERATOR)
        monkeypatch.setattr(os, "getgroups", lambda: [])
        monkeypatch.setattr(os, "getegid", lambda: -1)
        monkeypatch.setattr(
            pwd,
            "getpwuid",
            lambda uid: (
                pwd.struct_passwd((ME, "x", uid, uid, "", "/", "/bin/sh"))
                if uid == self.OPERATOR
                else real_getpwuid(uid)
            ),
        )
        monkeypatch.setattr(
            pwd,
            "getpwnam",
            lambda name: (
                pwd.struct_passwd(("agyuser", "x", real_uid, 4242, "", "/", "/bin/sh"))
                if name == "agyuser"
                else real_getpwnam(name)
            ),
        )

    @staticmethod
    def _made_0644(path: Path) -> Path:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        return path

    def test_none_left_unwritable_passes(self, world: dict[str, Path], swapped: None) -> None:
        got = _check(world)
        assert got.status is CheckStatus.PASS, got.remediation

    def test_files_made_0644_are_counted_and_named_with_the_repair(
        self, world: dict[str, Path], swapped: None
    ) -> None:
        made = [self._made_0644(world["reports"] / f"r{i}.md") for i in range(5)]
        got = _check(world)
        assert got.status is CheckStatus.WARN
        line = next(ln for ln in got.remediation.splitlines() if "cannot be read and written" in ln)
        assert line.startswith(f"5 file(s) agyuser owns under {world['reports']} cannot be ")
        named = [str(p) for p in made if str(p) in line]
        assert len(named) == 3
        assert line.endswith(
            "; to repair them: "
            + shlex.join(["sudo", "-u", "agyuser", *repair_argv("agyuser", str(world["reports"]))])
        )

    def test_the_sidecar_s_task_directories_are_looked_at_too(
        self, world: dict[str, Path], swapped: None
    ) -> None:
        self._made_0644(world["task"] / "request-001.json")
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert f"1 file(s) agyuser owns under {world['sidecar']} cannot be read and written" in (
            got.remediation
        )

    def test_once_repaired_they_pass(self, world: dict[str, Path], swapped: None) -> None:
        made = self._made_0644(world["reports"] / "r.md")
        made.chmod(0o664)
        assert _check(world).status is CheckStatus.PASS

    def test_a_file_the_operator_can_write_but_not_read_is_counted(
        self, world: dict[str, Path], swapped: None
    ) -> None:
        made = self._made_0644(world["reports"] / "r.md")
        made.chmod(0o620)
        got = _check(world)
        assert got.status is CheckStatus.WARN
        assert f"1 file(s) agyuser owns under {world['reports']} cannot be read and written" in (
            got.remediation
        )

    def test_past_the_scan_limit_the_count_is_a_lower_bound_and_says_so(
        self, world: dict[str, Path], swapped: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(doctor_mod, "UNWRITABLE_SCAN_LIMIT", 2)
        for i in range(4):
            self._made_0644(world["reports"] / f"r{i}.md")
        got = _check(world)
        line = next(ln for ln in got.remediation.splitlines() if "cannot be read and written" in ln)
        assert line.startswith(f"at least 2 file(s) agyuser owns under {world['reports']}")
        assert "the doctor stopped after 2 files" in line

    def test_a_link_to_such_a_file_is_not_followed(
        self, world: dict[str, Path], swapped: None, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        _setfacl("-m", f"d:u:{self.OPERATOR}:rwx", str(outside))
        target = self._made_0644(outside / "x.md")
        (world["reports"] / "link.md").symlink_to(target)
        assert _check(world).status is CheckStatus.PASS


class TestTheScanIsCapped:
    def test_the_whole_tree_is_counted_under_the_limit(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.agy.doctor import _Sharer, _unwritable_files

        for i in range(3):
            (tmp_path / f"f{i}").write_text("")
            (tmp_path / f"f{i}").chmod(0o600)
        operator = _Sharer("op", 99999, 99999, frozenset())
        assert _unwritable_files(str(tmp_path), os.getuid(), operator, limit=3)[::2] == (3, True)
        assert _unwritable_files(str(tmp_path), os.getuid(), operator, limit=2)[::2] == (2, False)


class TestARootThatWidensTheRepair:
    def test_a_symlinked_write_root_fails(self, world: dict[str, Path], tmp_path: Path) -> None:
        link = tmp_path / "reports-link"
        link.symlink_to(world["reports"])
        got = _check(world, write_roots=[str(link)])
        assert got.status is CheckStatus.FAIL
        assert (
            f"[backends.agy].write_roots names {link}, a symbolic link, which the repair after "
            f"each run does not follow: name {os.path.realpath(link)} instead"
        ) in got.remediation

    def test_a_setgid_root_whose_group_has_others_is_warned_of(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world["reports"].chmod(world["reports"].stat().st_mode | stat.S_ISGID)
        monkeypatch.setattr(doctor_mod, "_group_members", lambda g: {ME, "agyuser", "carol"})
        monkeypatch.setattr(
            doctor_mod.grp, "getgrgid", lambda g: grp.struct_group(("staff", "x", g, []))
        )
        got = _check(world)
        assert got.status is CheckStatus.WARN, got.remediation
        assert (
            f"{world['reports']} is setgid to group staff, which also holds carol: the group "
            "read and write the runner gives the agy user's files there reach them too"
        ) in got.remediation

    def test_a_setgid_root_whose_group_is_only_the_two_is_not(
        self, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world["reports"].chmod(world["reports"].stat().st_mode | stat.S_ISGID)
        monkeypatch.setattr(doctor_mod, "_group_members", lambda g: {ME, "agyuser"})
        assert "is setgid" not in (_check(world).remediation or "")

    def test_group_members_include_those_whose_primary_group_it_is(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            doctor_mod.grp, "getgrgid", lambda g: grp.struct_group(("staff", "x", g, ["a"]))
        )
        monkeypatch.setattr(
            doctor_mod.pwd,
            "getpwall",
            lambda: [
                pwd.struct_passwd(("b", "x", 1, 500, "", "/", "/bin/sh")),
                pwd.struct_passwd(("c", "x", 2, 501, "", "/", "/bin/sh")),
            ],
        )
        assert doctor_mod._group_members(500) == {"a", "b"}
