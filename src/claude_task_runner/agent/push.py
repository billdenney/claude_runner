"""The agent pushes the worker's branch, never the worker (ADR-0048 section 6).

The worker user holds no push credentials; the agent user does. The agent never runs
git in the worker's clone as itself: that clone's ``.git/config`` is the worker's to
write, and git runs the commands it names (``core.fsmonitor``, hooks, ``core.sshCommand``,
a credential helper), which would run them as the agent with its key and credentials
(ADR-0045 section 8). So:

1. **as the worker user**, git reads the branch, its head, and the clone's ``origin``,
   and writes a bundle of the branch into the run directory;
2. **the agent** copies that bundle into a file of its own
   (:func:`agent.worker_files.copy_worker_file`: a regular file of the worker's, of a
   bounded size), verifies it, fetches it into a bare mirror it owns with every object
   checked (``fsckObjects``), and pushes the commit from there with its own
   configuration and credentials, never asking for a password.

A push is made only to an ``origin`` in ``[push] remotes``, only of a branch whose name
git accepts (``check-ref-format --branch``) and that matches ``[push] branches``
(:func:`fnmatch.fnmatchcase`, whose ``*`` matches ``/`` too), only of a commit that descends from the attempt's start,
never forced, and only while ``time_left`` says the deadline has not passed (checked
again right before the push itself). No git command may run past the deadline: each
one's timeout is the time left.

A push the remote rejects is reported pushed when the commit is already on the remote
branch: an agent that went down between its push and its record of it pushes again, and
by then the branch may have moved on.
"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from claude_task_runner.agent.config import PushSettings
from claude_task_runner.agent.protocol import PushStatus
from claude_task_runner.agent.units import safe_name
from claude_task_runner.agent.worker_files import WorkerFileError, copy_worker_file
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


class _Late(RuntimeError):
    """The deadline passed before a git command could start."""


def _timeout(time_left: Callable[[], float]) -> float:
    left = time_left()
    if left <= 0:
        raise _Late("the lease's deadline has passed")
    return min(GIT_TIMEOUT_S, left)


_AGENT_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0"}
"""git never asks the agent's terminal (it has none) for a password."""

_BATCH_SSH = "ssh -o BatchMode=yes"
"""The ssh command when the agent's environment names none: no password prompt."""


def _worker_git(
    worker_user: str,
    cwd: str,
    args: Sequence[str],
    run: Runner | None,
    time_left: Callable[[], float],
) -> str:
    try:
        done = run_as_user(
            worker_user,
            ["git", "-C", cwd, *args],
            set_home=True,
            timeout=_timeout(time_left),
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


def _agent_git(args: Sequence[str], run: Runner | None, time_left: Callable[[], float]) -> str:
    env = {**os.environ, **_AGENT_GIT_ENV}
    env.setdefault("GIT_SSH_COMMAND", _BATCH_SSH)
    try:
        done = (run or subprocess.run)(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=_timeout(time_left),
            check=False,
            cwd="/",
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _PushFailed(f"git {args[0]} could not run: {exc}") from exc
    if done.returncode != 0:
        raise _PushFailed(
            f"git {' '.join(args[:3])} exited {done.returncode}: "
            f"{done.stderr.strip() or '(no message)'}"
        )
    return str(done.stdout).strip()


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
    time_left: Callable[[], float],
    worker_uid: int,
    run_worker: Runner | None = None,
    run_agent: Runner | None = None,
) -> PushOutcome:
    """Push the workspace's branch as the module docstring says; never raises.
    ``time_left`` is the seconds until the lease's deadline; ``worker_uid`` owns the
    bundle the worker writes."""
    branch: str | None = None
    commit: str | None = None

    def worker(args: Sequence[str]) -> str:
        return _worker_git(worker_user, cwd, args, run_worker, time_left)

    def agent(args: Sequence[str]) -> str:
        return _agent_git(args, run_agent, time_left)

    try:
        branch = worker(["rev-parse", "--abbrev-ref", "HEAD"])
        commit = worker(["rev-parse", "HEAD"])
        if start_sha is not None and commit == start_sha:
            return PushOutcome("nothing", branch, commit, "no commit since the attempt started")
        try:
            agent(["check-ref-format", "--branch", branch])
        except _PushFailed as exc:
            raise _PushFailed(f"{branch!r} is not a branch name git accepts: {exc}") from exc
        if not any(fnmatch.fnmatchcase(branch, pattern) for pattern in settings.branches):
            raise _PushFailed(f"branch {branch!r} matches no [push] branches pattern")
        remote = worker(["remote", "get-url", "origin"])
        if remote not in settings.remotes:
            raise _PushFailed(f"origin {remote!r} is not one of the [push] remotes")
        worker(["bundle", "create", str(run_dir / BUNDLE_FILE), f"refs/heads/{branch}"])
        mirror = mirror_path(mirrors_dir, remote)
        if not mirror.is_dir():
            mirrors_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            agent(["init", "--quiet", "--bare", str(mirror)])
        ref = f"refs/ctr/{safe_name(task_id)}"
        fetched_ref = False
        try:
            with tempfile.TemporaryDirectory(dir=mirrors_dir) as scratch:
                own = Path(scratch) / BUNDLE_FILE
                copy_worker_file(run_dir, BUNDLE_FILE, own, owner_uid=worker_uid)
                agent(["-C", str(mirror), "bundle", "verify", "--quiet", str(own)])
                agent(
                    [
                        "-C",
                        str(mirror),
                        "-c",
                        "transfer.fsckObjects=true",
                        "-c",
                        "fetch.fsckObjects=true",
                        "fetch",
                        "--quiet",
                        str(own),
                        f"+refs/heads/{branch}:{ref}",
                    ]
                )
                fetched_ref = True
            fetched = agent(["-C", str(mirror), "rev-parse", ref])
            if fetched != commit:
                raise _PushFailed(f"the bundle holds {fetched}, not the workspace's head {commit}")
            if start_sha is not None:
                try:
                    agent(["-C", str(mirror), "merge-base", "--is-ancestor", start_sha, commit])
                except _PushFailed as exc:
                    raise _PushFailed(
                        f"{commit} does not descend from the attempt's start {start_sha}: {exc}"
                    ) from exc
            try:
                agent(
                    ["-C", str(mirror), "push", "--quiet", remote, f"{commit}:refs/heads/{branch}"]
                )
            except _PushFailed:
                if not _on_remote(agent, mirror, remote, branch, commit, task_id, run_agent):
                    raise
                logger.info("task %s: %s is already on %s of %s", task_id, commit, branch, remote)
        finally:
            if fetched_ref:
                _drop_ref(mirror, ref, run_agent)
    except _Late as exc:
        return PushOutcome("skipped", branch, commit, str(exc))
    except (_PushFailed, WorkerFileError, OSError) as exc:
        logger.warning("task %s: the push failed: %s", task_id, exc)
        return PushOutcome("failed", branch, commit, str(exc))
    return PushOutcome("pushed", branch, commit)


def _on_remote(
    agent: Callable[[Sequence[str]], str],
    mirror: Path,
    remote: str,
    branch: str,
    commit: str,
    task_id: str,
    run: Runner | None,
) -> bool:
    """Whether ``commit`` is on ``remote``'s ``branch`` already: the branch is fetched
    into the mirror, objects checked, and asked whether it descends from ``commit``.
    ``False`` when that cannot be told."""
    ref = f"refs/ctr-remote/{safe_name(task_id)}"
    try:
        agent(
            [
                "-C",
                str(mirror),
                "-c",
                "transfer.fsckObjects=true",
                "-c",
                "fetch.fsckObjects=true",
                "fetch",
                "--quiet",
                remote,
                f"+refs/heads/{branch}:{ref}",
            ]
        )
    except (_PushFailed, _Late) as exc:
        logger.warning("task %s: could not fetch %s of %s: %s", task_id, branch, remote, exc)
        return False
    try:
        agent(["-C", str(mirror), "merge-base", "--is-ancestor", commit, ref])
    except (_PushFailed, _Late):
        return False
    else:
        return True
    finally:
        _drop_ref(mirror, ref, run)


def _drop_ref(mirror: Path, ref: str, run: Runner | None) -> None:
    """Remove the task's ref from the mirror, and let git collect what no ref holds any
    more (``gc --auto``, which does nothing until enough has gathered)."""
    for args in (["update-ref", "-d", ref], ["gc", "--auto", "--quiet"]):
        try:
            _agent_git(["-C", str(mirror), *args], run, lambda: GIT_TIMEOUT_S)
        except (_PushFailed, _Late) as exc:
            logger.warning("git %s in %s failed: %s", args[0], mirror, exc)
            return
