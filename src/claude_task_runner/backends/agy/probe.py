"""Asking the worker's user a yes/no question through ``sudo`` (ADR-0045 §8).

The answer is what ``test`` printed, never an exit status: ``sudo`` exits 1 when it
refuses (a password it may not ask for, a sudoers rule that does not allow the command,
a user that does not exist), which is also what ``test`` exits when it says no. A refusal
read as a "no" would pass a probe whose answer is "cannot tell".
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable

from claude_task_runner.config.linux_user import needs_sudo

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

PROBE_TIMEOUT_S = 15

_ANSWER_SCRIPT = 'if test "$1" "$2"; then echo yes; else echo no; fi'
"""What the user's shell answers: ``yes`` or ``no`` on stdout and exit status 0."""


def as_user(user: str | None, *argv: str) -> list[str]:
    """``argv`` run as ``user``: through ``sudo -n -u`` when that is another user."""
    if not needs_sudo(user):
        return list(argv)
    sudo = shutil.which("sudo") or "sudo"
    return [sudo, "-n", "-u", str(user), *argv]


def can(user: str | None, flag: str, path: str, run: Runner | None = None) -> bool | None:
    """Whether ``user`` passes ``test <flag> <path>``; ``None`` when that cannot be asked.

    ``None`` is a ``sudo`` that refused or did not answer, a timeout, a program that
    could not be started, or an answer that is neither ``yes`` nor ``no``.
    """
    try:
        done = (run or subprocess.run)(
            as_user(user, "sh", "-c", _ANSWER_SCRIPT, "sh", flag, path),
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return {"yes": True, "no": False}.get(done.stdout.strip())
