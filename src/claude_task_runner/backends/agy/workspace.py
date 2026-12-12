"""The workspace an ``agy`` task runs in (ADR-0045).

An ``agy`` worker runs as its own Linux user and must not be able to write anything of
the operator's. A task's ``working_dir`` is normally a ``git worktree`` of the operator's
repository, which has no repository of its own: its objects, refs, ``config`` and
``hooks/`` are in the operator's ``.git``, and a commit in it writes there. Write access
to such a worktree is write access to the operator's repository, including a hook that
runs as the operator the next time they use git there. So the workspace of an ``agy``
task must be a clone the worker's user owns, and :func:`workspace_problem` refuses any
other before a worker is started. The queue's pre-dispatch hook makes the clone (the
contract is in ``docs/runbook.md``).
"""

from __future__ import annotations

import os
import pwd
import stat
from pathlib import Path


def workspace_problem(workspace: Path, linux_user: str | None) -> str | None:
    """Why ``workspace`` is not a place ``linux_user``'s worker may be started in, or ``None``.

    It must exist, be a real directory owned by that user, and, when it is in a git
    working tree, that tree's ``.git`` must be a directory owned by that user: a ``.git``
    that is a file (a linked worktree, pointing into another repository) or a symlink
    is refused. The tree is the nearest directory at or above the workspace (by its real
    path, so a symlinked parent does not hide one) that holds a ``.git``: a subdirectory of a
    linked worktree is as much a way into the operator's repository as its root.
    """
    if not linux_user:
        return "an agy task runs as its own Linux user, and its account has no linux_user"
    try:
        uid = pwd.getpwnam(linux_user).pw_uid
    except KeyError:
        return f"the Linux user {linux_user!r} of this agy account does not exist"
    try:
        info = os.lstat(workspace)
    except FileNotFoundError:
        return (
            f"the workspace {workspace} does not exist: the pre-dispatch hook must make "
            f"the clone that {linux_user} owns (docs/runbook.md)"
        )
    except OSError as exc:
        return f"the workspace {workspace} cannot be checked: {exc}"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return f"the workspace {workspace} is not a plain directory"
    if info.st_uid != uid:
        return (
            f"the workspace {workspace} is owned by uid {info.st_uid}, not by {linux_user} "
            f"(uid {uid}): an agy worker works in a clone its own user owns"
        )
    real = Path(os.path.realpath(workspace))
    for directory in (real, *real.parents):
        git = directory / ".git"
        try:
            git_info = os.lstat(git)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"{git} cannot be checked: {exc}"
        return _git_problem(workspace, git, git_info, linux_user, uid)
    return None


def _git_problem(
    workspace: Path, git: Path, git_info: os.stat_result, linux_user: str, uid: int
) -> str | None:
    """Why the ``.git`` of the tree holding ``workspace`` is not one ``linux_user`` owns."""
    if stat.S_ISLNK(git_info.st_mode):
        return f"{git} is a symlink: an agy workspace is a clone with a repository of its own"
    if not stat.S_ISDIR(git_info.st_mode):
        return (
            f"{git} is a file, so the workspace {workspace} is a linked worktree whose "
            "repository is another one's: write access to it is write access to that "
            "repository. An agy task works in a clone its user owns (docs/runbook.md)"
        )
    if git_info.st_uid != uid:
        return f"{git} is owned by uid {git_info.st_uid}, not by {linux_user} (uid {uid})"
    return None
