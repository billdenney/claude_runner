"""The doctor's ``agy_access`` check against a real separate user. Skipped unless asked.

Run with ``CTR_RUN_LIVE_TESTS=1`` and ``CTR_AGY_TEST_USER`` naming a user the operator has
set up for ``agy`` (``sudo -n -u <user>`` works). The queue is a temporary tree shared with
that user as the runbook says, never a real queue; the test creates no user and leaves no
file of the user's behind.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_task_runner.backends.agy.doctor import PROBE_PREFIX, check_agy_access
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.doctor.checks import CheckStatus

TEST_USER = os.environ.get("CTR_AGY_TEST_USER") or None
ME = pwd.getpwuid(os.getuid()).pw_name

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("CTR_RUN_LIVE_TESTS") != "1", reason="set CTR_RUN_LIVE_TESTS=1 to run"
    ),
    pytest.mark.skipif(
        TEST_USER is None, reason="set CTR_AGY_TEST_USER to a user sudo -n -u <user> works for"
    ),
    pytest.mark.skipif(shutil.which("setfacl") is None, reason="setfacl is not installed"),
]


def _setfacl(*args: str) -> None:
    subprocess.run(["setfacl", *args], check=True, capture_output=True, text=True)


def _share(path: Path) -> None:
    """What the runbook has the operator do for a directory the worker writes in."""
    _setfacl("-m", f"u:{TEST_USER}:rwx,d:u:{TEST_USER}:rwx,d:u:{ME}:rwx", str(path))


@pytest.fixture
def queue_tree() -> Iterator[dict[str, Path]]:
    """A queue, a reports directory and a workspace directory under one the user can
    enter, each set up as step 6 of "Adding an agy account" says."""
    top = Path(tempfile.mkdtemp(prefix="ctr-agy-access-"))
    top.chmod(0o755)
    queue = top / "queue"
    runtime = queue / ".claude_task_runner"
    sidecar = runtime / "sidecar"
    (sidecar / "t1").mkdir(parents=True)
    reports = top / "reports"
    reports.mkdir()
    work = top / "agy-work"
    (work / "t1").mkdir(parents=True)
    for path in (queue, runtime):
        path.chmod(0o700)
        _setfacl("-m", f"u:{TEST_USER}:--x", str(path))
    for path in (sidecar, sidecar / "t1", reports):
        path.chmod(0o700)
        _share(path)
    try:
        yield {"top": top, "queue": queue, "sidecar": sidecar, "reports": reports, "work": work}
    finally:
        shutil.rmtree(top, ignore_errors=True)


def _settings(tree: dict[str, Path]) -> Settings:
    data = load_defaults()
    data["accounts"] = [
        {
            "name": "ag",
            "backend": "agy",
            "config_dir": pwd.getpwnam(str(TEST_USER)).pw_dir,
            "linux_user": TEST_USER,
        }
    ]
    data["backends"] = {
        "agy": {
            "enabled": True,
            "workspace_template": str(tree["work"] / "{task_id}"),
            "write_roots": [str(tree["reports"])],
        }
    }
    return Settings.model_validate(data)


def _probes(tree: dict[str, Path]) -> list[Path]:
    return [
        p
        for d in (tree["sidecar"], tree["reports"])
        for p in d.iterdir()
        if p.name.startswith(PROBE_PREFIX)
    ]


def test_a_tree_shared_as_the_runbook_says_passes(queue_tree: dict[str, Path]) -> None:
    got = check_agy_access(_settings(queue_tree), queue_tree["queue"])
    assert got.status is CheckStatus.PASS, got.remediation
    assert _probes(queue_tree) == []


def test_a_reports_directory_shared_only_by_its_mode_bits_is_a_fail(
    queue_tree: dict[str, Path],
) -> None:
    """Without the ACL the user cannot write the operator's mode-700 directory, and the
    probe, a real write as that user, says so."""
    _setfacl("-b", str(queue_tree["reports"]))
    got = check_agy_access(_settings(queue_tree), queue_tree["queue"])
    assert got.status is CheckStatus.FAIL
    assert f"{TEST_USER} cannot create a file in {queue_tree['reports']}" in got.remediation
    assert f"{queue_tree['reports']} has no default ACL; one is required" in got.remediation
    assert _probes(queue_tree) == []


def _as_worker(script: str, *args: str) -> bool:
    """Whether ``sh -c script`` as the test user exits 0."""
    done = subprocess.run(
        ["sudo", "-n", "-u", str(TEST_USER), "sh", "-c", script, "sh", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode == 0


_MAKE = 'umask 022; : > "$1/f" && mkdir "$1/d"'
_USE = 'printf x >> "$1/f" && cat "$1/f" >/dev/null && : > "$1/d/x" && ls "$1/d" >/dev/null'


def _i_can_use(where: Path) -> bool:
    try:
        with open(where / "f", "a+") as handle:
            handle.write("x")
            handle.seek(0)
            handle.read()
        (where / "d" / "y").write_text("")
        os.listdir(where / "d")
    except OSError:
        return False
    return True


@pytest.mark.parametrize(
    ("acl", "setgid"),
    [
        pytest.param("d:u:{w}:rwx,d:u:{me}:rwx", False, id="named-users"),
        pytest.param("d:u::rwx,d:u:{w}:rwx,d:g::---,d:m::rwx,d:o::---", False, id="owner-entry"),
        pytest.param("d:u:{w}:rwx,d:u:{me}:rwx,d:m::rx", False, id="mask-rx"),
        pytest.param("", True, id="setgid-no-default"),
    ],
)
def test_the_check_says_what_the_kernel_does(
    queue_tree: dict[str, Path], acl: str, setgid: bool
) -> None:
    """Each makes a file and a directory in a shared directory, the other tries to write
    and list them, and what the kernel allowed is what the check said."""
    shared = queue_tree["top"] / "shared"
    shared.mkdir()
    shared.chmod(0o2770 if setgid else 0o770)
    _setfacl("-m", f"u:{TEST_USER}:rwx", str(shared))
    if acl:
        _setfacl("-m", acl.format(w=TEST_USER, me=ME), str(shared))
    by_worker, by_me = shared / "w", shared / "m"
    old = os.umask(0o022)
    try:
        by_me.mkdir()
    finally:
        os.umask(old)
    assert _as_worker('umask 022; mkdir "$1"', str(by_worker))
    try:
        assert _as_worker(_MAKE, str(by_worker))
        old = os.umask(0o022)
        try:
            (by_me / "f").write_text("")
            (by_me / "d").mkdir()
        finally:
            os.umask(old)
        # Each made its own directory in the shared one, and a file and a directory in
        # that: all three get the shared directory's default ACL, as the check assumes.
        kernel_me = _i_can_use(by_worker)
        kernel_worker = _as_worker(_USE, str(by_me))
        settings = _settings(queue_tree)
        table = dict(settings.backends["agy"])
        table["write_roots"] = [str(shared)]
        settings = settings.model_copy(update={"backends": {"agy": table}})
        got = check_agy_access(settings, queue_tree["queue"])
        said_me = f"{shared}: by its default ACL, {ME} cannot" not in got.remediation
        said_worker = f"{shared}: by its default ACL, {TEST_USER} cannot" not in got.remediation
        if not acl:
            said_me = said_worker = f"{shared} has no default ACL" not in got.remediation
        assert (said_me, said_worker) == (kernel_me, kernel_worker), got.remediation
    finally:
        _as_worker('rm -rf -- "$1"', str(by_worker))
