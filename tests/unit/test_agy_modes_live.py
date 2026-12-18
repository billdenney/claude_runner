"""The repair of ``agy``'s file modes against a real separate user. Skipped unless asked.

Run with ``CTR_RUN_LIVE_TESTS=1`` and ``CTR_AGY_TEST_USER`` naming a user the operator has
set up for ``agy`` (``sudo -n -u <user>`` works). The tree is temporary, shared with that
user as the runbook says; the test creates no user.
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

from claude_task_runner.backends.agy.modes import repair_modes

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

_MAKE_0644 = (
    'umask 022; python3 -c "import os, sys; '
    'os.close(os.open(sys.argv[1], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))" "$1"'
)
"""Make ``$1`` as ``agy``'s file tool does: asking for mode 0644."""


def _as_worker(script: str, *args: str) -> None:
    subprocess.run(
        ["sudo", "-n", "-u", str(TEST_USER), "sh", "-c", script, "sh", *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _can_append(path: Path) -> bool:
    try:
        with open(path, "a") as handle:
            handle.write("x")
    except PermissionError:
        return False
    return True


@pytest.fixture
def shared() -> Iterator[Path]:
    top = Path(tempfile.mkdtemp(prefix="ctr-agy-modes-"))
    top.chmod(0o755)
    path = top / "reports"
    path.mkdir()
    path.chmod(0o770)
    subprocess.run(
        [
            "setfacl",
            "-m",
            f"u:{TEST_USER}:rwx,d:u:{TEST_USER}:rwx,d:u:{ME}:rwx",
            str(path),
        ],
        check=True,
    )
    try:
        yield path
    finally:
        _as_worker('rm -rf -- "$1"/*', str(path))
        shutil.rmtree(top, ignore_errors=True)


def test_a_report_the_worker_made_0644_is_writable_by_the_operator_after_the_repair(
    shared: Path,
) -> None:
    report = shared / "report.md"
    _as_worker(_MAKE_0644, str(report))
    nested = shared / "sub"
    _as_worker('umask 022; mkdir "$1" && chmod 755 "$1"', str(nested))
    _as_worker(_MAKE_0644, str(nested / "deep.md"))
    assert not _can_append(report), "the kernel let the operator write a 0644 file already"

    assert repair_modes(str(TEST_USER), [str(shared)]) == []

    assert _can_append(report)
    assert _can_append(nested / "deep.md")
    (nested / "mine.md").write_text("")


def test_a_request_the_worker_made_0600_is_readable_by_the_operator_after_the_repair(
    shared: Path,
) -> None:
    request = shared / "request-001.json"
    _as_worker(_MAKE_0644.replace("0o644", "0o600"), str(request))
    with pytest.raises(PermissionError):
        request.read_text()

    assert repair_modes(str(TEST_USER), [str(shared)]) == []

    assert request.read_text() == ""
    assert _can_append(request)


def test_the_operator_s_own_file_and_a_link_out_are_left_alone(shared: Path) -> None:
    mine = shared / "operators.md"
    mine.write_text("")
    mine.chmod(0o640)
    outside = Path(tempfile.mkdtemp(prefix="ctr-agy-modes-out-")) / "x"
    try:
        outside.write_text("")
        outside.chmod(0o644)
        os.chmod(outside.parent, 0o755)
        _as_worker('ln -s "$2" "$1"', str(shared / "link"), str(outside))
        assert repair_modes(str(TEST_USER), [str(shared)]) == []
        assert mine.stat().st_mode & 0o777 == 0o640
        assert outside.stat().st_mode & 0o777 == 0o644
    finally:
        shutil.rmtree(outside.parent, ignore_errors=True)
