"""Write a file atomically, with the mode a plain ``open(path, "w")`` would give it.

Every file the runner replaces whole (a task's state, a sidecar answer, the supervisor
snapshot, ...) is written to a temporary file beside it and renamed over it, so a
reader sees the old file or the new one, never half of one. The temporary file is
created the way a plain ``open`` creates a file: ``O_CREAT | O_EXCL`` with mode
``0o666``, which the kernel narrows by the umask, or, in a directory with a default
ACL, by that ACL. ``tempfile.mkstemp`` and ``NamedTemporaryFile`` create ``0o600``
instead, and the rename keeps it: under a default ACL that is a mask of ``---``, so a
worker running as another Linux user cannot read what the runner wrote, nor the runner
what the worker wrote. A ``chmod`` after the fact cannot match ``open`` either, since
under a default ACL its bits replace the ACL's ``other`` and mask entries.

It imports nothing from the package. ``tests/unit/test_atomic_file.py`` fails on any
other ``mkstemp`` or ``NamedTemporaryFile`` in ``src``.
"""

from __future__ import annotations

import contextlib
import os
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TextIO

_NAME_TRIES = 100
"""How many random names :func:`temp_file_beside` tries before giving up; each try
fails only on a name already taken, which 32 random bits make vanishingly rare."""


@contextlib.contextmanager
def temp_file_beside(path: Path) -> Iterator[TextIO]:
    """A new text file in ``path``'s directory, named ``.<name>.<random>.tmp``, open
    for writing as UTF-8, with the mode ``open(..., "x")`` gives (module docstring).

    On a normal exit it is flushed, fsynced and closed, and left in place for the
    caller to rename or link (its path is the file's ``name``); on an exception it is
    removed. ``path``'s directory must exist.
    """
    parent = path.parent
    for _ in range(_NAME_TRIES):
        tmp_path = parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
        try:
            tmp = open(tmp_path, "x", encoding="utf-8")  # noqa: SIM115 - closed below
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError(f"no free temporary name beside {path} in {_NAME_TRIES} tries")
    try:
        with tmp:
            yield tmp
            tmp.flush()
            os.fsync(tmp.fileno())
    except BaseException:
        _remove_quietly(tmp_path)
        raise


def _remove_quietly(path: Path) -> None:
    """Remove a temporary file while another error is on its way out; a failure here
    must not replace that error."""
    with contextlib.suppress(OSError):
        path.unlink()


def write_atomic(path: Path, write: Callable[[TextIO], object], *, sync_dir: bool = False) -> None:
    """Replace ``path`` with what ``write`` writes to the open file, atomically.

    The file gets the mode a plain ``open(path, "w")`` would give a new file
    (:func:`temp_file_beside`). With ``sync_dir`` the directory is fsynced after the
    rename, so the rename survives a crash. On any failure ``path`` is unchanged and
    no temporary file is left behind. ``path``'s directory must exist.
    """
    with temp_file_beside(path) as tmp:
        write(tmp)
    tmp_path = Path(tmp.name)
    try:
        os.replace(tmp_path, path)
    except BaseException:
        _remove_quietly(tmp_path)
        raise
    if sync_dir:
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
