"""A bounded wait for an advisory ``flock`` held by another process.

Two places take a lock another program also takes: the worktree reclaim
takes the pre-dispatch hook's ``flock(1)`` lock, and the terminal-close gate
takes a queue register's ``<register>.lock``. Both must wait for the holder
a limited time and then fail loudly, never carry on without the lock, so
they share this one loop. It imports nothing from the package.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from collections.abc import Iterator
from pathlib import Path

POLL_S = 0.05
"""Default retry cadence of the non-blocking ``flock`` loop."""


class LockTimeout(TimeoutError):
    """The lock file stayed held by another process for longer than the wait."""


@contextlib.contextmanager
def flock_exclusive(
    path: str | os.PathLike[str], wait_s: float, *, poll_s: float = POLL_S
) -> Iterator[None]:
    """Hold an exclusive ``flock`` on the file at ``path`` for the block.

    The file is created when missing (mode 0o664, before the umask) but its
    directory is not: a missing directory raises ``FileNotFoundError``, as
    any other ``OSError`` from opening the file does. Waits at most ``wait_s``
    seconds for another holder, retrying every ``poll_s``, then raises
    :class:`LockTimeout` naming the file. ``fcntl.flock`` is the same
    ``flock(2)`` lock the ``flock(1)`` utility takes, so a shell script and
    this loop exclude each other. The lock belongs to the open file, so a
    holder must not take it again inside the block; it is released when the
    file is closed, which the block's exit does.

    A holder may remove the file inside the block. A waiter that opened it
    before then finds, once it has the lock, that ``path`` no longer names
    the file it locked, and locks the file at ``path`` instead (creating it),
    within the same wait; so every holder holds the one file ``path`` names.
    """
    deadline = time.monotonic() + wait_s
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout(f"{Path(path)} still held after {wait_s:g}s") from None
                    time.sleep(poll_s)
            if _names(path, fd):
                break
            if time.monotonic() >= deadline:
                raise LockTimeout(f"{Path(path)} removed while waited for, past {wait_s:g}s")
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
    try:
        yield
    finally:
        os.close(fd)


def _names(path: str | os.PathLike[str], fd: int) -> bool:
    """Whether ``path`` still names the file open at ``fd``."""
    try:
        at_path = os.stat(path)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (at_path.st_dev, at_path.st_ino) == (held.st_dev, held.st_ino)
