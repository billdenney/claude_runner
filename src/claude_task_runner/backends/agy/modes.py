"""Group read and write for what an ``agy`` worker made where the operator shares its files.

In a directory with a default ACL the umask is not applied, but the mode a call asks for
still caps the new file's ACL mask. ``agy``'s file tool asks for ``0644``, which gives
``mask::r--``; a file written through :class:`tempfile.NamedTemporaryFile` and renamed
into place is ``0600``, which gives ``mask::---``. Either way every named entry of the
default ACL, the operator's included, is cut down by the mask. After each run the
worker's user gives its own files group read and write and its own directories group
read, write and search, which restores the mask to what the default ACL grants; the
operator's files are left as they are.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from datetime import datetime

from claude_task_runner.as_user import AsUserError, Runner, run_as_user
from claude_task_runner.process_output import said

logger = logging.getLogger(__name__)

REPAIR_TIMEOUT_S = 60
"""How long the repair after one run may take, over all its directories together."""

CTIME_MARGIN_S = 60
"""How far before the run's start the repair looks: a file whose status changed this long
before the run began is left to the doctor's full scan."""


def repair_argv(user: str, root: str, *, since: int | None = None) -> list[str]:
    """``find`` over ``root``, never following a symbolic link (``-P``, and ``-type f`` and
    ``-type d`` are false for one), giving each regular file ``user`` owns that lacks group
    read or write ``g+rw``, and each such directory that lacks group read, write or search
    ``g+rwx``.

    With ``since`` (seconds since the epoch) only what changed status at or after it is
    touched (GNU ``-newerct``), so a run's repair costs a walk of the tree but a ``chmod``
    only of what that run could have made. ``root`` must be absolute, so ``find`` cannot
    read it as an option."""
    if not root.startswith("/"):
        raise ValueError(f"{root!r} is not an absolute path")
    floor = ["-newerct", f"@{since}"] if since is not None else []
    return [
        "find",
        "-P",
        root,
        "-user",
        user,
        *floor,
        "(",
        "(",
        "-type",
        "f",
        "!",
        "-perm",
        "-g+rw",
        "-exec",
        "chmod",
        "g+rw",
        "--",
        "{}",
        "+",
        ")",
        "-o",
        "(",
        "-type",
        "d",
        "!",
        "-perm",
        "-g+rwx",
        "-exec",
        "chmod",
        "g+rwx",
        "--",
        "{}",
        "+",
        ")",
        ")",
    ]


def repair_modes(
    user: str,
    roots: Iterable[str],
    *,
    started_at: datetime | None = None,
    run: Runner | None = None,
    timeout: float = REPAIR_TIMEOUT_S,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Run :func:`repair_argv` as ``user`` for each of ``roots``, one ``find`` each, and
    return what went wrong (a ``sudo`` that refused or timed out, a ``find`` or ``chmod``
    that failed, a root the time ran out before), one line per root. Never raises: the
    caller only logs these.

    ``timeout`` bounds all the roots together; ``started_at`` (the run's start) limits each
    ``find`` to what changed from :data:`CTIME_MARGIN_S` before it."""
    since = int(started_at.timestamp()) - CTIME_MARGIN_S if started_at is not None else None
    deadline = monotonic() + timeout
    failures: list[str] = []
    for root in roots:
        left = deadline - monotonic()
        if left <= 0:
            failures.append(f"{root}: not repaired, the {timeout:g} s for the repair ran out")
            continue
        try:
            argv = repair_argv(user, root, since=since)
            done = run_as_user(user, argv, timeout=left, run=run)
        except ValueError as exc:
            failures.append(str(exc))
            continue
        except AsUserError as exc:
            failures.append(f"{root}: {exc.__cause__ or exc}")
            continue
        if done.returncode != 0:
            failures.append(
                f"{root}: find as {user} exited {done.returncode}: "
                f"{said(done.stdout, done.stderr)[:300] or '(no message)'}"
            )
    return failures


__all__ = ["CTIME_MARGIN_S", "REPAIR_TIMEOUT_S", "repair_argv", "repair_modes"]
