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
    assert (
        f"{queue_tree['reports']} has no default ACL giving {TEST_USER} and {ME} rwx"
        in got.remediation
    )
    assert _probes(queue_tree) == []
