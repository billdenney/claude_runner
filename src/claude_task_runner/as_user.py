"""Running a command, and asking a yes/no question, as another Linux user.

A worker of an account with a ``linux_user`` runs as that user, and its files (its login,
its sessions, its ``.claude.json``) are the user's, in a home the supervisor may not be able
to enter. Everything the supervisor does there it does as that user through ``sudo -n``
(:func:`config.linux_user.sudo_command`, the one command-line builder), with a working directory
of ``/`` and nothing of the supervisor's environment but ``PATH``.

``sudo`` exits 1 when it refuses, as ``test`` does when it says no, so an exit status is not
an answer. :func:`ask` runs a small ``sh`` script that prints ``yes`` or ``no`` and exits 0:
a refusal, a timeout and a program that cannot start are ``None`` ("could not ask"), never
"no".
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable, Collection, Mapping
from typing import Any

from claude_task_runner.config.linux_user import SudoUnavailable, sudo_command
from claude_task_runner.config.paths import ConfigDirError, user_home

logger = logging.getLogger(__name__)

AS_USER_TIMEOUT_S = 15
"""How long one command run as another user may take."""

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

_TEST_SCRIPT = 'if test "$1" "$2"; then echo yes; else echo no; fi'


class AsUserError(RuntimeError):
    """A command could not be run as the user: no ``sudo``, no such user, a timeout, or a
    program that could not be started. A command that ran and failed is not this: it is a
    :class:`subprocess.CompletedProcess` with its status."""


def run_as_user(
    linux_user: str,
    argv: list[str],
    *,
    set_home: bool = False,
    secrets: Mapping[str, str] | None = None,
    input: str | None = None,
    timeout: float = AS_USER_TIMEOUT_S,
    run: Runner | None = None,
) -> subprocess.CompletedProcess[str]:
    """``argv`` run as ``linux_user`` and its result.

    With ``set_home`` the user's home is pinned as ``HOME`` (where the user's own state is
    read or written); a question that does not read ``HOME`` leaves it out. ``secrets`` are
    handed to the command on its standard input, never on the command line
    (:func:`config.linux_user.sudo_command`); they exclude ``input``. Raises
    :class:`AsUserError` when the command could not be run at all.
    """
    if secrets and input is not None:
        raise ValueError("a command with secrets takes its standard input from them")
    try:
        home = str(user_home(linux_user)) if set_home else None
        command = sudo_command(linux_user, argv, home=home, secrets=secrets)
        return (run or subprocess.run)(
            command.argv,
            input=command.stdin if command.stdin is not None else input,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            cwd="/",
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    except (SudoUnavailable, ConfigDirError, OSError, subprocess.SubprocessError) as exc:
        raise AsUserError(f"{' '.join(argv[:3])} as {linux_user!r} could not run: {exc}") from exc


def run_as_user_ok(
    linux_user: str,
    argv: list[str],
    *,
    ok: Collection[int] = (0,),
    what: str | None = None,
    set_home: bool = False,
    timeout: float = AS_USER_TIMEOUT_S,
    run: Runner | None = None,
) -> subprocess.CompletedProcess[str]:
    """:func:`run_as_user`, and :class:`AsUserError` too when the command exits with a
    status not in ``ok``, naming the command (``what``, else its first two words), the
    user and the command's message."""
    done = run_as_user(linux_user, argv, set_home=set_home, timeout=timeout, run=run)
    if done.returncode not in ok:
        raise AsUserError(
            f"{what or ' '.join(argv[:2])} as {linux_user!r} exited {done.returncode}: "
            f"{(done.stderr or '').strip() or '(no message)'}"
        )
    return done


def ask(linux_user: str, script: str, *args: str, run: Runner | None = None) -> bool | None:
    """The yes/no answer of ``sh -c <script>`` run as ``linux_user`` with ``args`` (``$1``...).

    The script prints ``yes`` or ``no`` and exits 0. ``None`` when that could not be asked.
    """
    try:
        done: Any = run_as_user(linux_user, ["sh", "-c", script, "sh", *args], run=run)
    except AsUserError as exc:
        logger.debug("%s", exc)
        return None
    if done.returncode != 0:
        logger.debug(
            "asking %r exited %s: %s", linux_user, done.returncode, (done.stderr or "").strip()
        )
        return None
    return {"yes": True, "no": False}.get((done.stdout or "").strip())


def can(linux_user: str, flag: str, path: str, run: Runner | None = None) -> bool | None:
    """Whether ``linux_user`` passes ``test <flag> <path>``; ``None`` when that cannot be asked."""
    return ask(linux_user, _TEST_SCRIPT, flag, path, run=run)
