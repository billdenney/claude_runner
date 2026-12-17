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

The workspace may not be the worker user's home, a directory that holds it, or a place inside
the home's ``.gemini`` or the runner's state directory: the user owns its own home, so the
ownership rule alone lets it through, and the worker's own sign-in and the hook roots are there.
A subdirectory of the home (``~/work/repo``) is the normal case and is allowed.
"""

from __future__ import annotations

import os
import pwd
import stat
from collections.abc import Sequence
from pathlib import Path


def _inside(path: str, root: str) -> bool:
    """Whether ``path`` is ``root`` or beneath it (real paths)."""
    return path == root or path.startswith(root.rstrip("/") + "/")


def _placement_problem(
    real: str, linux_user: str, homes: Sequence[str], state_dir: str | None
) -> str | None:
    """Why the real path ``real`` is a place an agy worker's own files and its guard live, or
    ``None``: the user's home (the one the host lists and the one the account names), a directory
    that holds it, the home's ``.gemini``, or the state directory."""
    for home in dict.fromkeys(os.path.realpath(h) for h in homes if h):
        advice = f"Use a subdirectory of it, such as {home}/work/<repo>."
        if real == home:
            return (
                f"the workspace {real} is the home of {linux_user}: agy keeps its sign-in and "
                f"configuration in {home}/.gemini, and the worker may write there. {advice}"
            )
        if _inside(home, real):
            return (
                f"the workspace {real} holds the home of {linux_user} ({home}), and with it "
                f"agy's configuration in {home}/.gemini. {advice}"
            )
        if _inside(real, os.path.join(home, ".gemini")):
            return (
                f"the workspace {real} is inside agy's own configuration ({home}/.gemini). {advice}"
            )
    if state_dir:
        state = os.path.realpath(state_dir)
        if _inside(real, state):
            return (
                f"the workspace {real} is inside the runner's agy state directory ({state}), "
                "where the hook roots are. Use a clone elsewhere, in a subdirectory of the home."
            )
        if _inside(state, real):
            return (
                f"the workspace {real} holds the runner's agy state directory ({state}), where "
                "the hook roots are. Use a subdirectory of the home, such as ~/work/<repo>."
            )
    return None


def workspace_problem(
    workspace: Path,
    linux_user: str | None,
    *,
    homes: Sequence[str] = (),
    state_dir: str | None = None,
) -> str | None:
    """Why ``workspace`` is not a place ``linux_user``'s worker may be started in, or ``None``.

    It must exist, be a real directory owned by that user, and, when it is in a git
    working tree, that tree's ``.git`` must be a directory owned by that user: a ``.git``
    that is a file (a linked worktree, pointing into another repository) or a symlink
    is refused. The tree is the nearest directory at or above the workspace (by its real
    path, so a symlinked parent does not hide one) that holds a ``.git``: a subdirectory of a
    linked worktree is as much a way into the operator's repository as its root.

    The workspace is also refused when its real path is the user's home (the one the host
    lists, and each of ``homes``, the account's own), holds the home, is inside the home's
    ``.gemini`` or is, holds or is inside ``state_dir``; a symlinked parent that leads there is
    followed. A subdirectory of the home is allowed.
    """
    if not linux_user:
        return "an agy task runs as its own Linux user, and its account has no linux_user"
    try:
        entry = pwd.getpwnam(linux_user)
        uid, listed_home = entry.pw_uid, entry.pw_dir
    except KeyError:
        return f"the Linux user {linux_user!r} of this agy account does not exist"
    try:
        info = os.lstat(workspace)
    except FileNotFoundError:
        return (
            f"the workspace {workspace} does not exist: the pre-dispatch hook must make "
            f"the clone that {linux_user} owns (docs/runbook.md)"
        )
    except (OSError, ValueError) as exc:  # ValueError: a path with a NUL byte
        return f"the workspace {workspace} cannot be checked: {exc}"
    if problem := owned_directory_problem(workspace, info, linux_user, uid):
        return problem
    real = Path(os.path.realpath(workspace))
    if placement := _placement_problem(str(real), linux_user, [listed_home, *homes], state_dir):
        return placement
    for directory in (real, *real.parents):
        git = directory / ".git"
        try:
            git_info = os.lstat(git)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"{git} cannot be checked: {exc}"
        return git_dir_problem(workspace, git, git_info, linux_user, uid)
    return None


def owned_directory_problem(
    workspace: Path, info: os.stat_result, linux_user: str, uid: int
) -> str | None:
    """Why ``workspace``, whose ``lstat`` is ``info``, is not a plain directory (not a
    symlink) that ``linux_user`` (``uid``) owns, or ``None``."""
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return f"the workspace {workspace} is not a plain directory"
    if info.st_uid != uid:
        return (
            f"the workspace {workspace} is owned by uid {info.st_uid}, not by {linux_user} "
            f"(uid {uid}): an agy worker works in a clone its own user owns"
        )
    return None


def clone_problem(workspace: Path, linux_user: str, uid: int) -> str | None:
    """Why ``workspace`` is not a clone that ``linux_user`` (``uid``) owns, or ``None``.

    A clone here is a plain directory holding a ``.git`` directory of its own (not a
    gitfile, which makes it a linked worktree, and not a symlink), both owned by that user.
    Unlike :func:`workspace_problem` the ``.git`` must be the workspace's own, not an
    enclosing tree's: this is the check for a directory that is about to be removed whole.
    Raises :class:`OSError` when the workspace or its ``.git`` cannot be looked at.
    """
    if problem := owned_directory_problem(workspace, os.lstat(workspace), linux_user, uid):
        return problem
    git = workspace / ".git"
    try:
        git_info = os.lstat(git)
    except FileNotFoundError:
        return f"the workspace {workspace} has no .git: it is not a clone"
    return git_dir_problem(workspace, git, git_info, linux_user, uid)


def git_dir_problem(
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
