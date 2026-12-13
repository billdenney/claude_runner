"""Whether something is at a path, with "cannot check" kept apart from "absent".

``Path.exists()``, ``Path.is_dir()`` and ``Path.is_file()`` cannot tell the two
apart on every supported Python: 3.11 to 3.13 raise a permission error from
them, and 3.14 (which calls ``os.path.exists`` and friends) returns False. The
functions here behave the same on all of them: ``False``/``None`` only when
nothing is there, and any other ``OSError`` raised.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})
"""The errors that mean nothing is at a path: no entry, a file where a
directory should be, or a symlink loop."""


def stat_if_present(path: Path, *, follow_symlinks: bool = True) -> os.stat_result | None:
    """``path``'s stat, or None when nothing is there.

    Any other error, such as a permission error, is raised: the path
    could not be checked, which is not the same as absent.
    """
    try:
        return path.stat(follow_symlinks=follow_symlinks)
    except OSError as exc:
        if exc.errno in ABSENT_ERRNOS:
            return None
        raise


def exists(path: Path) -> bool:
    """``Path.exists()`` that raises what is not "nothing is there"."""
    return stat_if_present(path) is not None


def is_dir(path: Path) -> bool:
    """``Path.is_dir()`` that raises what is not "nothing is there"."""
    found = stat_if_present(path)
    return found is not None and stat.S_ISDIR(found.st_mode)


def is_file(path: Path) -> bool:
    """``Path.is_file()`` that raises what is not "nothing is there"."""
    found = stat_if_present(path)
    return found is not None and stat.S_ISREG(found.st_mode)
