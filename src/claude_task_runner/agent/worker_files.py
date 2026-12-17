"""Reading the files a worker writes, as the agent user (ADR-0048 sections 6 and 7).

The worker user owns its run directory and everything in it, so each file there is the
worker's to replace: with a link to a file only the agent may read (its key), or with a
FIFO that blocks whoever opens it. Every read here therefore opens the run directory
itself without following a link, opens the file relative to it, again without
following a link and without blocking, and reads it only if it is a regular file owned
by the worker user. Anything else is :class:`WorkerFileError`, never a read.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

MAX_COPY_BYTES = 2 * 1024 * 1024 * 1024
"""The largest file :func:`copy_worker_file` copies (a push's bundle): past it the copy
stops, so a worker cannot fill the agent's volume."""


class WorkerFileError(RuntimeError):
    """A file in a worker's run directory that is not one the agent may read: a link, a
    FIFO or another special file, one owned by another user, or one too large."""


def _open_dir(run_dir: Path) -> int:
    try:
        return os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise WorkerFileError(f"{run_dir} is not a directory (a link?)") from exc
        raise


def _open_file(run_dir: Path, name: str, owner_uid: int) -> int:
    """An open descriptor of ``run_dir/name``, checked as the module docstring says.
    Raises ``FileNotFoundError`` when it is not there."""
    dir_fd = _open_dir(run_dir)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise WorkerFileError(f"{run_dir / name} is a link") from exc
            raise
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkerFileError(f"{run_dir / name} is not a regular file")
        if st.st_uid != owner_uid:
            raise WorkerFileError(
                f"{run_dir / name} is owned by uid {st.st_uid}, not the worker's {owner_uid}"
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_worker_file(
    run_dir: Path, name: str, *, owner_uid: int, offset: int = 0, limit: int = -1
) -> bytes | None:
    """Up to ``limit`` bytes (``-1``: all) of ``run_dir/name`` from ``offset``; ``None``
    when the file is not there. Raises :class:`WorkerFileError` as the module says."""
    try:
        fd = _open_file(run_dir, name, owner_uid)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as fh:
        fh.seek(offset)
        return fh.read(limit)


def worker_file_size(run_dir: Path, name: str, *, owner_uid: int) -> int | None:
    """The size of ``run_dir/name``, checked as :func:`read_worker_file` reads it."""
    try:
        fd = _open_file(run_dir, name, owner_uid)
    except FileNotFoundError:
        return None
    try:
        return os.fstat(fd).st_size
    finally:
        os.close(fd)


def copy_worker_file(
    run_dir: Path, name: str, target: Path, *, owner_uid: int, max_bytes: int = MAX_COPY_BYTES
) -> None:
    """Copy ``run_dir/name`` to the new file ``target`` (mode 0600), checked as the module
    docstring says and stopped past ``max_bytes``."""
    fd = _open_file(run_dir, name, owner_uid)
    with os.fdopen(fd, "rb") as src:
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(out, "wb") as dst:
            copied = 0
            while chunk := src.read(1024 * 1024):
                copied += len(chunk)
                if copied > max_bytes:
                    raise WorkerFileError(f"{run_dir / name} is larger than {max_bytes} bytes")
                dst.write(chunk)
