"""The agent pushes the worker's branch, never the worker (ADR-0048 section 6).

The worker user holds no push credentials; the agent user does. The agent never runs
git in the worker's clone as itself: that clone's ``.git/config`` is the worker's to
write, and git runs the commands it names (``core.fsmonitor``, hooks, ``core.sshCommand``,
a credential helper), which would run them as the agent with its key and credentials
(ADR-0045 section 8). So:

1. **as the worker user**, git reads the branch, its head, and the clone's ``origin``,
   and writes a bundle of the branch into the run directory;
2. **the agent** copies that bundle into a file of its own (refusing a link or anything
   that is not a regular file), verifies it, fetches it into a bare mirror it owns, and
   pushes the commit from there with its own configuration and credentials.

A push is made only to an ``origin`` in ``[push] remotes``, only of a branch that
matches ``[push] branches``, never forced, and only while ``may_push`` says the
deadline has not passed (checked again right before the push itself).
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from claude_task_runner.agent.config import PushSettings
from claude_task_runner.agent.protocol import PushStatus
from claude_task_runner.as_user import AsUserError, Runner, run_as_user

logger = logging.getLogger(__name__)

GIT_TIMEOUT_S = 300.0

BUNDLE_FILE = "push.bundle"


@dataclass(frozen=True)
class PushOutcome:
    status: PushStatus
    branch: str | None = None
    commit: str | None = None
    detail: str = ""


class _PushFailed(RuntimeError):
    pass


def _worker_git(worker_user: str, cwd: str, args: Sequence[str], run: Runner | None) -> str:
    try:
        done = run_as_user(
            worker_user,
            ["git", "-C", cwd, *args],
            set_home=True,
            timeout=GIT_TIMEOUT_S,
            run=run,
        )
    except AsUserError as exc:
        raise _PushFailed(str(exc)) from exc
    if done.returncode != 0:
        raise _PushFailed(
            f"git {args[0]} as {worker_user!r} exited {done.returncode}: "
            f"{done.stderr.strip() or '(no message)'}"
        )
    return done.stdout.strip()


def _agent_git(args: Sequence[str], run: Runner | None) -> str:
    try:
        done = (run or subprocess.run)(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
            cwd="/",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _PushFailed(f"git {args[0]} could not run: {exc}") from exc
    if done.returncode != 0:
        raise _PushFailed(
            f"git {' '.join(args[:3])} exited {done.returncode}: "
            f"{done.stderr.strip() or '(no message)'}"
        )
    return str(done.stdout).strip()


def copy_regular_file(source: Path, target: Path) -> None:
    """Copy ``source`` to the new file ``target`` only if ``source`` is a regular file
    (not a link, a directory or a FIFO), so what is read is what was checked."""
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _PushFailed(f"{source} is not a regular file")
        with (
            os.fdopen(fd, "rb", closefd=False) as src,
            open(target, "xb") as dst,
        ):
            shutil.copyfileobj(src, dst)
    finally:
        os.close(fd)


def mirror_path(mirrors_dir: Path, remote: str) -> Path:
    """The agent's bare mirror for ``remote``."""
    return mirrors_dir / f"{hashlib.sha256(remote.encode()).hexdigest()[:16]}.git"


def push_workspace(
    *,
    worker_user: str,
    cwd: str,
    run_dir: Path,
    mirrors_dir: Path,
    settings: PushSettings,
    task_id: str,
    start_sha: str | None,
    may_push: Callable[[], bool],
    run_worker: Runner | None = None,
    run_agent: Runner | None = None,
) -> PushOutcome:
    """Push the workspace's branch as the module docstring says; never raises."""
    branch: str | None = None
    commit: str | None = None
    try:
        branch = _worker_git(worker_user, cwd, ["rev-parse", "--abbrev-ref", "HEAD"], run_worker)
        commit = _worker_git(worker_user, cwd, ["rev-parse", "HEAD"], run_worker)
        if start_sha is not None and commit == start_sha:
            return PushOutcome("nothing", branch, commit, "no commit since the attempt started")
        if not any(fnmatch.fnmatchcase(branch, pattern) for pattern in settings.branches):
            raise _PushFailed(f"branch {branch!r} matches no [push] branches pattern")
        remote = _worker_git(worker_user, cwd, ["remote", "get-url", "origin"], run_worker)
        if remote not in settings.remotes:
            raise _PushFailed(f"origin {remote!r} is not one of the [push] remotes")
        if not may_push():
            return PushOutcome("skipped", branch, commit, "the lease's deadline has passed")
        bundle = run_dir / BUNDLE_FILE
        _worker_git(
            worker_user, cwd, ["bundle", "create", str(bundle), f"refs/heads/{branch}"], run_worker
        )
        mirror = mirror_path(mirrors_dir, remote)
        if not mirror.is_dir():
            mirrors_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            _agent_git(["init", "--quiet", "--bare", str(mirror)], run_agent)
        with tempfile.TemporaryDirectory(dir=mirrors_dir) as scratch:
            own = Path(scratch) / BUNDLE_FILE
            copy_regular_file(bundle, own)
            _agent_git(["-C", str(mirror), "bundle", "verify", "--quiet", str(own)], run_agent)
            ref = f"refs/ctr/{task_id}"
            _agent_git(
                ["-C", str(mirror), "fetch", "--quiet", str(own), f"+refs/heads/{branch}:{ref}"],
                run_agent,
            )
        fetched = _agent_git(["-C", str(mirror), "rev-parse", ref], run_agent)
        if fetched != commit:
            raise _PushFailed(f"the bundle holds {fetched}, not the workspace's head {commit}")
        if not may_push():
            return PushOutcome("skipped", branch, commit, "the lease's deadline has passed")
        _agent_git(
            ["-C", str(mirror), "push", "--quiet", remote, f"{commit}:refs/heads/{branch}"],
            run_agent,
        )
    except (_PushFailed, OSError) as exc:
        logger.warning("task %s: the push failed: %s", task_id, exc)
        return PushOutcome("failed", branch, commit, str(exc))
    return PushOutcome("pushed", branch, commit)
