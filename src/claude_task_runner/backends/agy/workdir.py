"""A directory for a command the worker's user runs, where it has no workspace."""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

FALLBACK_BASE = "/tmp"


def _enterable(directory: str) -> bool:
    """Whether every directory from ``/`` down to ``directory`` can be searched by others."""
    path = Path(os.path.realpath(directory))
    for part in (path, *path.parents):
        try:
            if not part.stat().st_mode & stat.S_IXOTH:
                return False
        except OSError:
            return False
    return True


@contextmanager
def empty_workdir(prefix: str) -> Iterator[str]:
    """An empty directory the account's user can enter, removed afterwards.

    ``agy`` reads its working directory as a workspace, and a query that needs none is
    run from an empty one. It sits under ``$TMPDIR`` when every directory above that
    can be searched by others, and under :data:`FALLBACK_BASE` when they cannot (a
    ``TMPDIR`` inside a mode-0700 home), so the user's own path to it never depends on
    the operator's settings. The directory itself is mode 0755: entered, not written.
    """
    base = tempfile.gettempdir()
    if not _enterable(base):
        base = FALLBACK_BASE
    with tempfile.TemporaryDirectory(prefix=prefix, dir=base) as path:
        os.chmod(path, 0o755)
        yield path
