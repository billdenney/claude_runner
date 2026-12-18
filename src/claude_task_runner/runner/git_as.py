"""Running ``git`` in a workspace as the user that owns it (ADR-0045 section 8).

A clone the worker's own Linux user owns is that user's to configure: its ``.git/config`` can
name a command that git runs (``core.fsmonitor``, a hook, an external diff). A ``git`` the
supervisor ran there as itself would run that command as the supervisor, or, without
``safe.directory``, refuse the repository and look like "nothing changed". So the supervisor's
git calls on such a workspace run as that user, through the shared ``sudo`` plumbing
(:mod:`as_user`), and a failure to run them is an error, never an empty answer.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

from claude_task_runner.as_user import AsUserError, run_as_user


class WorkspaceGitError(RuntimeError):
    """``git`` could not be run, or failed, in a workspace that its worker's user owns.

    The supervisor's git calls on such a workspace run as that user (:func:`run_git`), and a
    failure to do so is this error, never an empty answer: an answer of "nothing changed" that
    was really "could not look" would mark a run completed.
    """


def run_git(
    working_dir: Path,
    args: Sequence[str],
    *,
    timeout: float,
    git_user: str | None,
    ok_codes: Sequence[int] | None = (0,),
) -> subprocess.CompletedProcess[str]:
    """``git <args>`` in ``working_dir``.

    With ``git_user`` (the account's user, for a backend whose worker owns its workspace) the
    command runs as that user: ``sudo -n -u <user> env HOME=<home> git -C <dir> <args>``,
    started from ``/`` so that the supervisor never runs git with that directory as its working
    directory, and with no more of the supervisor's environment than ``PATH`` for ``sudo``.
    Any failure to run it, and any exit status not in ``ok_codes``, is a
    :class:`WorkspaceGitError`; ``ok_codes=None`` returns every exit status, for a caller
    that judges git's answer itself, so only a git that could not be run is an error. Without one the command runs as the supervisor in
    ``working_dir``, and the caller judges the result.
    """
    if git_user is None:
        return subprocess.run(
            ["git", *args],
            cwd=str(working_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    what = f"git {args[0]} as {git_user!r} in {working_dir}"
    try:
        completed = run_as_user(
            git_user, ["git", "-C", str(working_dir), *args], set_home=True, timeout=timeout
        )
    except AsUserError as exc:
        raise WorkspaceGitError(f"{what} could not run: {exc}") from exc
    if ok_codes is not None and completed.returncode not in ok_codes:
        raise WorkspaceGitError(
            f"{what} exited {completed.returncode}: {completed.stderr.strip() or '(no message)'}"
        )
    return completed
