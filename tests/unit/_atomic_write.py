"""A check shared by the tests of the atomic writers: a rewrite replaces the file.

An in-place writer (``open(path, "w")``) passes a test that writes twice and reads each result,
since nothing reads in between. What an atomic writer guarantees is that a reader that has the
old file open keeps the old content whole, and that a new file takes its place.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path


def assert_a_rewrite_replaces_the_file(
    path: Path, write_first: Callable[[], None], write_second: Callable[[], None]
) -> None:
    """Write ``path`` with ``write_first``, rewrite it with ``write_second`` while a reader holds
    the first file open.

    The reader still reads the first content, whole; the path is a different file (inode)
    afterwards; and no temporary file is left in its directory. Where a file that is open cannot
    be replaced (Windows) the reader is not held.
    """
    write_first()
    first_inode = os.stat(path).st_ino
    first_content = path.read_bytes()
    if sys.platform == "win32":  # pragma: no cover
        write_second()
        held = first_content
    else:
        with path.open("rb") as reader:
            write_second()
            held = reader.read()
    assert held == first_content, "a reader that held the first file open did not read it whole"
    assert path.read_bytes() != first_content, "the rewrite wrote nothing new"
    assert os.stat(path).st_ino != first_inode, "the path holds the same file, rewritten in place"
    leftovers = [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
