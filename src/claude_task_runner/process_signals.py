"""The one place the runner sends a signal to a process.

``os.kill`` and ``os.killpg`` take numbers that can mean far more than one
process. ``os.kill(0, sig)`` and ``os.killpg(0, sig)`` signal the caller's
own process group. ``os.kill(-1, sig)`` signals every process the user may
signal, and so does ``os.killpg(1, sig)``, because glibc implements
``killpg(pgrp)`` as ``kill(-pgrp)``. A wrong recorded pid reaches those
numbers easily: a state YAML with ``pid: 1``, a test that borrows pid 1 as
a live worker, or a pid now held by a kernel thread, whose process group
is 0. On 2026-09-26 the test suite sent SIGTERM and then SIGKILL to process
group 1 this way, twice, and killed every process of the user running it.

So every signal the runner sends goes through :func:`kill`,
:func:`killpg` or :func:`signal_group_of`. They refuse a pid or process
group of 1 or less, and this process's own pid or group, before sending
anything: a refusal logs at ERROR and raises :class:`UnsafeSignalTarget`.
Liveness probes (signal 0) go through :func:`kill` as well, so a probe of
pid 1 does not report init as a live worker.

They also refuse a pid or group above :data:`PID_T_MAX`. No process can have
one, and ``os.kill``, ``os.killpg`` and ``os.getpgid`` raise
``OverflowError`` for it, which is not an ``OSError``: a corrupt recorded
pid would otherwise escape every ``except OSError`` around a probe.

``tests/unit/test_process_signals.py`` fails if code under ``src`` calls
``os.kill`` or ``os.killpg`` anywhere else.

A worker that runs as another Linux user (``sudo -n -u <user>``) is a process the
supervisor may not signal: its process group holds the ``sudo`` wrapper, which the
supervisor can signal, and the command, which only that user can. So
:func:`signal_group_as_user` and :func:`group_alive_as_user` do the same to a group
*as that user*, through ``sudo``, behind the same refusals.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
from collections.abc import Callable
from typing import Any

from claude_task_runner.config.linux_user import SudoUnavailable, sudo_command
from claude_task_runner.config.paths import ConfigDirError, user_home

logger = logging.getLogger(__name__)

PID_T_MAX = 2**31 - 1
"""The largest value a C ``pid_t`` holds, so the largest pid or process
group ``os.kill``, ``os.killpg`` and ``os.getpgid`` accept: above it they
raise ``OverflowError``. A recorded pid at or below it that no process has
(the kernel's ``pid_max`` is at most 2**22) is just a dead one."""


class UnsafeSignalTarget(ValueError):
    """A signal was about to go to a pid or process group the runner must never signal.

    Raised before anything is sent. The message says what was refused and
    why, and the refusal has already been logged at ERROR.
    """


def _pid_hazard(pid: int) -> str | None:
    """Why ``pid`` must never be signalled, or ``None`` when it is one other process."""
    if pid == 0:
        return "pid 0 means this process's own process group"
    if pid == 1:
        return "pid 1 is init, and process group 1 is every process the user owns"
    if pid < 0:
        return "a negative pid is a process group, and -1 is every process the user owns"
    if pid > PID_T_MAX:
        return f"no process has a pid above {PID_T_MAX}, the largest a C pid_t holds"
    if pid == os.getpid():
        return "it is this process"
    return None


def _pgid_hazard(pgid: int) -> str | None:
    """Why process group ``pgid`` must never be signalled, or ``None``."""
    if pgid == 0:
        return "process group 0 means this process's own group"
    if pgid == 1:
        return "killpg(1) is kill(-1), which signals every process the user owns"
    if pgid < 0:
        return "a process group id is never negative"
    if pgid > PID_T_MAX:
        return f"no process group has an id above {PID_T_MAX}, the largest a C pid_t holds"
    if pgid == os.getpgrp():
        return "it is this process's own group"
    return None


def _action(sig: int) -> str:
    """``"probe"`` for signal 0, else ``"send SIGTERM to"`` and the like."""
    if sig == 0:
        return "probe"
    try:
        return f"send {signal.Signals(sig).name} to"
    except ValueError:
        return f"send signal {sig} to"


def _refuse(action: str, target: str, hazard: str) -> UnsafeSignalTarget:
    message = f"refusing to {action} {target}: {hazard}"
    logger.error(message)
    return UnsafeSignalTarget(message)


def refuse_unsafe_pid(pid: int, action: str) -> None:
    """Raise :class:`UnsafeSignalTarget` when ``pid`` is one the runner must never signal.

    ``action`` completes "refusing to <action> pid <pid>" in the message,
    such as ``"scan the process tree of"`` for a walk whose match leads to
    a signal.
    """
    hazard = _pid_hazard(pid)
    if hazard is not None:
        raise _refuse(action, f"pid {pid}", hazard)


def kill(pid: int, sig: int) -> None:
    """``os.kill(pid, sig)``, refusing a pid of 1 or less, above :data:`PID_T_MAX`,
    or this process's own.

    Raises :class:`UnsafeSignalTarget` without sending anything on a
    refusal; otherwise raises whatever ``os.kill`` raises.
    """
    refuse_unsafe_pid(pid, _action(sig))
    os.kill(pid, sig)


def killpg(pgid: int, sig: int) -> None:
    """``os.killpg(pgid, sig)``, refusing a group of 1 or less, above
    :data:`PID_T_MAX`, or this process's own.

    Raises :class:`UnsafeSignalTarget` without sending anything on a
    refusal; otherwise raises whatever ``os.killpg`` raises.
    """
    hazard = _pgid_hazard(pgid)
    if hazard is not None:
        raise _refuse(_action(sig), f"process group {pgid}", hazard)
    os.killpg(pgid, sig)


def signal_group_of(pid: int, sig: int) -> None:
    """Send ``sig`` to the process group ``pid`` belongs to.

    Checks ``pid`` before asking for its group, since ``os.getpgid(0)`` is
    this process's group, and then checks the group: a pid now held by a
    kernel thread belongs to group 0. Raises :class:`UnsafeSignalTarget`
    on a refusal and :class:`ProcessLookupError` when ``pid`` is gone.
    """
    refuse_unsafe_pid(pid, _action(sig))
    killpg(os.getpgid(pid), sig)


class UserSignalFailed(RuntimeError):
    """A signal, or a probe, meant to run as another user could not be made.

    ``sudo`` is missing or refused, the user is not known, the command timed out, or
    ``kill`` failed for a reason other than the group being gone. Whether the group
    survives is then unknown, and a caller treats that as it treats a worker it could not
    stop.
    """


_USER_KILL_TIMEOUT_S = 15


def _kill_as_user(
    linux_user: str, pgid: int, sig: int, run: Callable[..., Any] | None
) -> subprocess.CompletedProcess[str]:
    hazard = _pgid_hazard(pgid)
    if hazard is not None:
        raise _refuse(f"signal as {linux_user!r}", f"process group {pgid}", hazard)
    if sig == 0:
        name, flags = "0", ["-0"]  # a probe: is any member of the group there
    else:
        name = signal.Signals(sig).name.removeprefix("SIG")
        flags = ["-s", name]
    try:
        argv = sudo_command(
            linux_user, ["kill", *flags, "--", f"-{pgid}"], home=str(user_home(linux_user))
        ).argv
        return (run or subprocess.run)(
            argv,
            capture_output=True,
            text=True,
            timeout=_USER_KILL_TIMEOUT_S,
            check=False,
            cwd="/",
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    except (SudoUnavailable, ConfigDirError, OSError, subprocess.SubprocessError) as exc:
        raise UserSignalFailed(
            f"kill -s {name} -{pgid} as {linux_user!r} could not run: {exc}"
        ) from exc


_NO_SUCH_GROUP = "No such process"


def signal_group_as_user(
    linux_user: str, pgid: int, sig: int, *, run: Callable[..., Any] | None = None
) -> None:
    """Send ``sig`` to process group ``pgid`` as ``linux_user``.

    The command is ``sudo -n -u <user> kill -s SIG -- -<pgid>``.

    A group that is gone is not an error. Raises :class:`UnsafeSignalTarget` (nothing run)
    for a group the runner must never signal, and :class:`UserSignalFailed` when the
    signal could not be sent.
    """
    done = _kill_as_user(linux_user, pgid, sig, run)
    if done.returncode == 0 or _NO_SUCH_GROUP in done.stderr:
        return
    raise UserSignalFailed(
        f"kill as {linux_user!r} of process group {pgid} exited {done.returncode}: "
        f"{done.stderr.strip() or '(no message)'}"
    )


def group_alive_as_user(
    linux_user: str, pgid: int, *, run: Callable[..., Any] | None = None
) -> bool:
    """Whether process group ``pgid`` still has a member ``linux_user`` can signal.

    ``kill -0`` as that user. Raises :class:`UserSignalFailed` when that cannot be asked,
    so a refusal by ``sudo`` is never read as "gone".
    """
    done = _kill_as_user(linux_user, pgid, 0, run)
    if done.returncode == 0:
        return True
    if _NO_SUCH_GROUP in done.stderr:
        return False
    raise UserSignalFailed(
        f"kill -0 as {linux_user!r} of process group {pgid} exited {done.returncode}: "
        f"{done.stderr.strip() or '(no message)'}"
    )
