"""``filelock.flock_exclusive``: a bounded wait for an advisory flock another
process holds, shared by the worktree reclaim and the register append."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_task_runner.filelock import LockTimeout, flock_exclusive

# A child process that takes the lock the way any other program does (a bare
# flock on its own open of the file), prints "held", and keeps it for N seconds.
_HOLDER = textwrap.dedent(
    """
    import fcntl, os, sys, time
    fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o664)
    fcntl.flock(fd, fcntl.LOCK_EX)
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
    """
)


@contextlib.contextmanager
def _held_by_a_child(path: Path, seconds: float) -> Iterator[None]:
    """Another process holds the lock on ``path`` for the block (up to ``seconds``)."""
    with subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLDER, str(path), str(seconds)],
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        assert child.stdout is not None
        try:
            assert child.stdout.readline().strip() == "held"
            yield
        finally:
            child.kill()


def test_creates_the_lock_file_and_releases_it_on_exit(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    with flock_exclusive(lock, 1.0):
        assert lock.exists()
    with flock_exclusive(lock, 0.0):
        pass


def test_releases_the_lock_when_the_block_raises(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    with pytest.raises(RuntimeError, match="boom"), flock_exclusive(lock, 1.0):
        raise RuntimeError("boom")
    with flock_exclusive(lock, 0.0):
        pass


def test_a_second_open_in_the_same_process_waits_for_the_first(tmp_path: Path) -> None:
    """flock excludes per open file, so two takers in one process exclude each other."""
    lock = tmp_path / "x.lock"
    events: list[str] = []
    held = threading.Event()

    def first() -> None:
        with flock_exclusive(lock, 1.0):
            held.set()
            time.sleep(0.3)
            events.append("first done")

    thread = threading.Thread(target=first)
    thread.start()
    assert held.wait(5)
    with flock_exclusive(lock, 5.0):
        events.append("second in")
    thread.join(5)
    assert events == ["first done", "second in"]


def test_waits_for_another_process_and_then_takes_the_lock(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    with _held_by_a_child(lock, 0.5):
        started = time.monotonic()
        with flock_exclusive(lock, 10.0, poll_s=0.01):
            waited = time.monotonic() - started
    assert 0.3 < waited < 5.0


def test_raises_lock_timeout_naming_the_file_when_the_holder_outlasts_the_wait(
    tmp_path: Path,
) -> None:
    lock = tmp_path / "x.lock"
    with _held_by_a_child(lock, 30.0):
        started = time.monotonic()
        with pytest.raises(LockTimeout) as excinfo, flock_exclusive(lock, 0.3, poll_s=0.01):
            pytest.fail("the block must not run without the lock")
        assert time.monotonic() - started >= 0.3
    assert str(excinfo.value) == f"{lock} still held after 0.3s"


def test_a_zero_wait_fails_at_once_when_held(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    with flock_exclusive(lock, 1.0), pytest.raises(LockTimeout), flock_exclusive(lock, 0.0):
        pytest.fail("the block must not run without the lock")


def test_a_missing_directory_is_an_os_error_not_a_timeout(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError), flock_exclusive(tmp_path / "no" / "x.lock", 1.0):
        pytest.fail("the block must not run without the lock")
