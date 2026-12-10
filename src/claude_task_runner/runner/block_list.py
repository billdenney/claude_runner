"""The dispatch block-list (ADR-0029): which task ids it blocks.

``[dispatch].dispatch_block_file`` names a JSONL file in the queue. The
selector skips every task it blocks, and the terminal-close gate (ADR-0033)
checks it before it adds a row, so both read it through
:func:`blocked_task_ids`.

The file belongs to the queue: its own scripts rewrite it (a temp file and
``os.replace``) while holding an advisory lock, ``<file>.lock``. The runner
adds rows to it, so it takes that lock too (:func:`append_block_row`;
ADR-0043 states the protocol a queue honours). Reading takes no lock.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from claude_task_runner.filelock import flock_exclusive
from claude_task_runner.once import first_time

logger = logging.getLogger(__name__)

BLOCK_LOCK_WAIT_S = 30.0
"""How long :func:`append_block_row` waits for the queue's lock before raising
:class:`~claude_task_runner.filelock.LockTimeout`. A queue's writer holds the
lock for one append or one rewrite of the file, well under a second."""

BLOCK_LOCK_SUFFIX = ".lock"
"""The lock file is the block file's own name plus this, in its directory."""

# The keys that name the task a row blocks. A queue's own gate honours both
# (``acquisition_gate.blocks_task``); the runner's terminal gate writes ``task``.
_TASK_KEYS = ("task", "task_id")


def block_lock_path(block_path: Path) -> Path:
    """The lock file of the block file at ``block_path``: ``<block_path>.lock``."""
    return block_path.with_name(block_path.name + BLOCK_LOCK_SUFFIX)


def append_block_row(
    queue_dir: Path,
    block_file: str,
    row: dict[str, Any],
    *,
    wait_s: float = BLOCK_LOCK_WAIT_S,
) -> None:
    """Append ``row`` as one JSON line to ``block_file`` (relative to ``queue_dir``),
    holding the block file's lock (:func:`block_lock_path`) for the write.

    The queue's scripts rewrite the file under the same lock, re-reading it
    and replacing it, so an append made without the lock can land between
    their read and their replace and be lost. A holder for longer than
    ``wait_s`` raises :class:`~claude_task_runner.filelock.LockTimeout`; the
    row is then not written, never written without the lock. Any other
    ``OSError`` (a missing queue directory, no permission) is raised as it is.
    A file that does not end in a newline gets one first, so the row is a line
    of its own and not the tail of the last row.
    """
    path = queue_dir / block_file
    data = (json.dumps(row) + "\n").encode("utf-8")
    with flock_exclusive(block_lock_path(path), wait_s), path.open("a+b") as fh:
        size = fh.seek(0, 2)
        if size:
            fh.seek(size - 1)
            if fh.read(1) != b"\n":
                data = b"\n" + data
        fh.write(data)  # an append-mode write lands at the end whatever the position


def blocked_task_ids(queue_dir: Path, block_file: str | None) -> set[str]:
    """The task ids ``block_file`` blocks: those of its rows that are JSON
    objects with ``block_dispatch`` true and a non-empty string ``task`` or
    ``task_id``; a row with both blocks both, as the queue's own gate reads it.

    ``block_file`` is relative to ``queue_dir``; ``None`` or empty means the
    feature is off, and blocks nothing. Each line is parsed on its own. A
    row that is JSON but no block, such as an index row or a ``target_path``
    re-acquisition row, contributes nothing, as does a blank line, so a
    mixed block-list (the ``needs_acquisition.jsonl`` convention) is read
    without acting on rows that are not blocks. A line that is not JSON
    contributes nothing either, with a WARNING naming the file and line,
    once per process for each line's text: it may be a damaged block row,
    and its task then dispatches.

    The file is read as UTF-8, a byte-order mark allowed, with a byte that
    is not UTF-8 read as U+FFFD. A row whose bad byte breaks its JSON is
    such a line. One whose bad byte is inside a string still parses: in a
    note it still blocks, and in the ``task`` id it blocks no real task.

    The read takes no lock. A queue's rewrite replaces the file whole
    (``os.replace``), so a read sees the file before it or after it, never
    part of each. A row being appended may be seen part-written, as a last
    line that is not JSON (a cut-off object never parses as one): it blocks
    nothing, with the WARNING above, and the next read, a tick later, sees
    the whole row.

    A file that is missing or cannot be read blocks nothing, with a DEBUG
    line: the task dispatches and its pre-dispatch hook re-checks the
    block, which wastes a defer at worst, where a block-list that blocked
    too much would strand a runnable task.
    """
    if not block_file:
        return set()
    path = queue_dir / block_file
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        # ValueError: a NUL byte in the configured path, which no file has.
        logger.debug("dispatch block-list %s unreadable (%s); treating as empty", path, exc)
        return set()

    blocked: set[str] = set()
    for number, line in enumerate(text.split("\n"), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError as exc:
            if first_time("block_list_line", str(path), number, stripped):
                logger.warning(
                    "dispatch block-list %s line %d is not JSON (%s); it blocks nothing",
                    path,
                    number,
                    exc,
                )
            continue
        if isinstance(row, dict) and row.get("block_dispatch") is True:
            for key in _TASK_KEYS:
                task = row.get(key)
                if isinstance(task, str) and task:
                    blocked.add(task)
    return blocked
