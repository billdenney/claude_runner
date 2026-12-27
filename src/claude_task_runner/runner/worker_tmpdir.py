"""Per-task on-disk temporary directory for workers launched as another Linux user.

On hosts where ``/tmp`` is a small tmpfs with a fixed inode ceiling (for example,
1,048,576 inodes), workers running R / ``rxode2`` model builds can create on the order of
13,000 files per ``Rtmp*`` directory owned by the worker user at mode 0700. When a pool
of workers fills ``/tmp``'s inode table, every session on the host loses the ability to
spawn shell commands (``ENOSPC``) even with tens of gigabytes of space free.

Each worker launched as another Linux user therefore receives ``TMPDIR``, ``TMP`` and
``TEMP`` pointing to a per-task directory on disk under the worker's own work root (the
parent of its workspace, such as ``/srv/agy-work/.ctr-tmp/<task>``), falling back to the
worker user's home when the work root is absent, under ``/tmp``, or not owned by that
user. The directory is created before the worker starts and removed once it exits.
"""

from __future__ import annotations

import logging
import os
import pwd
from pathlib import Path

from claude_task_runner.agent.units import safe_name
from claude_task_runner.as_user import AsUserError, Runner, run_as_user, run_as_user_ok

logger = logging.getLogger(__name__)

TMP_DIR_NAME = ".ctr-tmp"
"""Hidden directory under the worker's work root (or home) holding per-task temp dirs."""

TMP_ENV_NAMES = ("TMPDIR", "TMP", "TEMP")
"""Environment variables pinned to the per-task disk temporary directory."""

WORKER_TMPDIR_REMOVE_TIMEOUT_S = 60
"""Seconds allowed for ``rm -rf`` of a per-task temp directory (may hold 10k+ Rtmp files)."""

_TMP_ROOT = Path("/tmp")


def is_under_tmp(path: Path) -> bool:
    """Whether ``path`` (or its resolved real path) is ``/tmp`` or inside ``/tmp``."""
    for candidate in (path, Path(os.path.realpath(path))):
        if candidate == _TMP_ROOT or _TMP_ROOT in candidate.parents:
            return True
    return False


def _owned_by_other_user(directory: Path, linux_user: str) -> bool:
    """True when ``directory`` exists on disk and is owned by a uid other than ``linux_user``."""
    try:
        uid = pwd.getpwnam(linux_user).pw_uid
        info = os.lstat(directory)
    except (KeyError, OSError):
        return False
    return info.st_uid != uid


def worker_tmpdir_path(
    task_id: str,
    *,
    working_dir: Path | None,
    worker_home: str | Path | None,
    linux_user: str | None = None,
) -> Path:
    """Deterministic per-task disk temp directory for a worker run as another user.

    Prefers ``<working_dir.parent>/.ctr-tmp/<safe_task_id>`` (under the worker's own work
    root, sibling to the task's git clone/worktree so temp files never pollute git status
    or get wiped by ``git clean``). Falls back to ``<worker_home>/.ctr-tmp/<safe_task_id>``
    when ``working_dir`` is absent, its parent is ``/`` or under ``/tmp`` (while
    ``worker_home`` is outside ``/tmp``), or its parent exists and is owned by another user.
    """
    leaf = safe_name(task_id)
    home_path = Path(worker_home) if worker_home is not None else None

    if working_dir is not None:
        work_root = working_dir.parent
        use_work_root = work_root != working_dir
        if (
            use_work_root
            and home_path is not None
            and is_under_tmp(work_root)
            and not is_under_tmp(home_path)
        ):
            use_work_root = False
        if (
            use_work_root
            and home_path is not None
            and linux_user
            and _owned_by_other_user(work_root, linux_user)
        ):
            use_work_root = False
        if use_work_root:
            return work_root / TMP_DIR_NAME / leaf

    if home_path is not None:
        return home_path / TMP_DIR_NAME / leaf

    raise ValueError(f"cannot determine worker tmpdir for task {task_id!r}: no working_dir or home")


def tmpdir_env(path: Path) -> dict[str, str]:
    """The ``TMPDIR``, ``TMP`` and ``TEMP`` mapping for ``path``."""
    value = str(path)
    return {name: value for name in TMP_ENV_NAMES}


def create_worker_tmpdir(
    linux_user: str,
    path: Path,
    *,
    run: Runner | None = None,
) -> None:
    """Create ``path`` as ``linux_user`` at mode 0700 before the worker starts."""
    run_as_user_ok(
        linux_user,
        ["mkdir", "-p", "-m", "700", str(path)],
        what="mkdir tmpdir",
        run=run,
    )


def remove_worker_tmpdir(
    linux_user: str,
    path: Path,
    *,
    run: Runner | None = None,
) -> None:
    """Remove ``path`` as ``linux_user`` after the worker exits. Best-effort: logs a
    warning on failure rather than masking the task's outcome."""
    try:
        done = run_as_user(
            linux_user,
            ["rm", "-rf", "--", str(path)],
            timeout=WORKER_TMPDIR_REMOVE_TIMEOUT_S,
            run=run,
        )
    except AsUserError as exc:
        logger.warning("could not remove worker tmpdir %s as %r: %s", path, linux_user, exc)
        return
    if done.returncode != 0:
        logger.warning(
            "rm -rf of worker tmpdir %s as %r exited %d: %s",
            path,
            linux_user,
            done.returncode,
            (done.stderr or "").strip() or "(no message)",
        )
