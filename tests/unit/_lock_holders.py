"""Test doubles for the other side of a register's lock, without a clock.

A race test that holds a lock for a fixed time and asserts how long the taker
waited fails when the machine is slow enough to start the taker late. These
helpers order the two sides by signals instead: a child process holds the lock
until the test releases it (:func:`held_by_a_child`), and the test learns that a
taker has found the lock held, and so is waiting, when :func:`watch_lock_waits`
says so. Whatever the load, the taker is then provably waiting for a holder
that has not yet let go.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_task_runner import filelock

# The child takes the lock the way a queue script does (a bare flock on its own
# open of the lock file), re-reads the register when one is named, prints
# "ready", and waits for a line on stdin (or its end, when the parent exits).
# It then replaces the register with the rows it read, each marked reviewed, as
# the queue's update_rows does with the rows it read before.
_CHILD = textwrap.dedent(
    """
    import fcntl, json, os, sys
    lock, register, mode = sys.argv[1:4]
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o664)
    if mode == "locked":
        fcntl.flock(fd, fcntl.LOCK_EX)
    rows = []
    if register != "-":
        with open(register, "rb") as fh:
            rows = [json.loads(line) for line in fh.read().splitlines() if line.strip()]
    print("ready", flush=True)
    sys.stdin.readline()
    if register != "-":
        for row in rows:
            row["reviewed"] = True
        tmp = register + ".tmp"
        with open(tmp, "w") as fh:
            fh.write("".join(json.dumps(row) + "\\n" for row in rows))
        os.replace(tmp, register)
    """
)


@contextlib.contextmanager
def held_by_a_child(
    lock: Path, *, register: Path | None = None, locked: bool = True
) -> Iterator[Callable[[], None]]:
    """Another process holds the lock file ``lock`` for the block, and yields the
    function that lets it go.

    With ``register``, the child has also read that register by the time the
    block starts, and its release replaces the register with what it read, each
    row marked ``"reviewed": true``: a queue script's rewrite, which drops any
    row added after its read. ``locked=False`` makes the child skip taking the
    lock, as a writer that does not honour it would.

    Calling the yielded function lets the child finish and waits for it to exit
    (its exit code must be 0), so its lock is gone and its rewrite is on disk
    when the function returns. A child never released is killed at the end of
    the block, with the register as the block left it, still holding the lock
    until then.
    """
    args = [
        sys.executable,
        "-I",
        "-c",
        _CHILD,
        str(lock),
        str(register) if register is not None else "-",
        "locked" if locked else "unlocked",
    ]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        stdin, stdout = child.stdin, child.stdout
        assert stdin is not None
        assert stdout is not None
        released = False

        def release() -> None:
            nonlocal released
            released = True
            stdin.write("\n")
            stdin.flush()
            assert child.wait(60) == 0

        try:
            assert stdout.readline().strip() == "ready"
            yield release
        finally:
            if not released:
                child.kill()


def watch_lock_waits(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Make the test able to tell that takers of :func:`filelock.flock_exclusive`
    are waiting. Returns ``wait_for(n)``, which blocks until ``n`` different
    threads have found the lock held and gone to sleep before their next try
    (and fails the test after 60 s).

    Only the ``time`` that ``claude_task_runner.filelock`` sees is replaced: its
    ``sleep`` reports the calling thread first, and then sleeps as it did.
    """
    waiting: set[int] = set()
    changed = threading.Condition()
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        with changed:
            waiting.add(threading.get_ident())
            changed.notify_all()
        real_sleep(seconds)

    monkeypatch.setattr(filelock, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep))

    def wait_for(n: int) -> None:
        with changed:
            assert changed.wait_for(lambda: len(waiting) >= n, 60), (
                f"{len(waiting)} of {n} takers found the lock held"
            )

    return wait_for
