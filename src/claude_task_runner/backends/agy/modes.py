"""Group write for what an ``agy`` worker made where the operator shares its files.

``agy``'s file tool asks for mode ``0644`` when it makes a file. In a directory with a
default ACL the umask is not applied, but the mode asked for still caps the new file's
ACL mask, so the file gets ``mask::r--`` and every named entry of the default ACL, the
operator's included, is cut to read. After each run the worker's user gives its own files
group write and its own directories group write and search, which restores the mask to
what the default ACL grants; the operator's files are left as they are.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from claude_task_runner.as_user import AsUserError, Runner, run_as_user
from claude_task_runner.process_output import said

logger = logging.getLogger(__name__)

REPAIR_TIMEOUT_S = 60
"""How long the repair of one directory tree may take."""


def repair_argv(user: str, root: str) -> list[str]:
    """``find`` over ``root``, never following a symbolic link (``-P``, and ``-type f`` and
    ``-type d`` are false for one), giving each regular file ``user`` owns that lacks group
    write ``g+w``, and each such directory that lacks group write or search ``g+wx``."""
    return [
        "find",
        "-P",
        root,
        "-user",
        user,
        "(",
        "-type",
        "f",
        "!",
        "-perm",
        "-g+w",
        "-exec",
        "chmod",
        "g+w",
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
        "-g+wx",
        "-exec",
        "chmod",
        "g+wx",
        "--",
        "{}",
        "+",
        ")",
    ]


def repair_modes(
    user: str,
    roots: Iterable[str],
    *,
    run: Runner | None = None,
    timeout: float = REPAIR_TIMEOUT_S,
) -> list[str]:
    """Run :func:`repair_argv` as ``user`` for each of ``roots``, one ``find`` each, and
    return what went wrong (a ``sudo`` that refused or timed out, a ``find`` or ``chmod``
    that failed), one line per root. Never raises: the caller only logs these."""
    failures: list[str] = []
    for root in roots:
        try:
            done = run_as_user(user, repair_argv(user, root), timeout=timeout, run=run)
        except AsUserError as exc:
            failures.append(f"{root}: {exc.__cause__ or exc}")
            continue
        if done.returncode != 0:
            failures.append(
                f"{root}: find as {user} exited {done.returncode}: "
                f"{said(done.stdout, done.stderr)[:300] or '(no message)'}"
            )
    return failures


__all__ = ["REPAIR_TIMEOUT_S", "repair_argv", "repair_modes"]
