"""Workers as transient systemd units of the worker user (ADR-0048 sections 2 and 7).

Every command here runs as the worker user through ``sudo -n -u`` (:mod:`as_user`), in
that user's own service manager (``systemctl --user``, which needs the user to linger):

* the worker is a **transient service** named after its lease, so it belongs to
  neither the agent nor ``sudo``: stopping or upgrading the agent does not stop it, and
  the agent finds it again from the lease alone. Its output goes to files in the run
  directory, and a small ``sh`` wrapper writes its exit status beside them;
* its **deadline** is a transient timer of the same manager that stops the service.
  ``systemd`` does not let ``RuntimeMaxSec`` of a running unit be changed, so each
  acknowledged renewal arms a new timer (:meth:`WorkerUnits.arm_deadline`) and then
  stops the one before (:meth:`WorkerUnits.clear_deadline`). The deadline holds while
  the agent is down: the timer belongs to the worker user's manager.

A question this module cannot answer (``sudo`` refused, no user manager, no
``systemctl``) is :class:`UnitError`, never "inactive".
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from claude_task_runner.agent.worker_files import read_worker_file
from claude_task_runner.as_user import AS_USER_TIMEOUT_S, AsUserError, Runner, run_as_user_ok
from claude_task_runner.config.linux_user import ENV_PAIR_NAMES

STOP_TIMEOUT_S = 15
"""How long systemd waits after SIGTERM before it sends SIGKILL to a worker."""

STDOUT_FILE = "stdout.jsonl"
STDERR_FILE = "stderr"
"""In the run directory: the worker's output streams."""

EXIT_FILE = "exit-code"
"""In the run directory: the worker's exit status, written by its wrapper as it exits.
A worker that was stopped (its whole unit killed) leaves none."""

_USER_MANAGER = 'XDG_RUNTIME_DIR=/run/user/$(id -u); export XDG_RUNTIME_DIR; exec "$@"'
"""Run a command against the calling user's own service manager."""

_WRAPPER = 'rc=0; "$@" || rc=$?; printf "%s\\n" "$rc" > "$CTR_EXIT_FILE"; exit "$rc"'

_SAFE = re.compile(r"[A-Za-z0-9-]")

_ACTIVE = frozenset({"active", "activating", "deactivating", "reloading", "refreshing"})
_INACTIVE = frozenset({"inactive", "failed"})
"""What ``systemctl is-active`` prints for a unit that runs, and for one that does not
(a unit not loaded is ``inactive``)."""


class UnitError(RuntimeError):
    """A ``systemctl`` or ``systemd-run`` call as the worker user failed or could not run."""


class TerminateFailed(UnitError):
    """A worker's unit is still active after it was stopped."""


def safe_name(task_id: str) -> str:
    """``task_id`` with every character but ASCII letters, digits and ``-`` spelled as
    its UTF-8 bytes, each ``_xx`` (``_`` itself too, and ``.``, which git and paths give
    meaning to): safe in a unit name, a git ref and a file name. Every ``_`` starts an
    escape of exactly two hex digits, so no two task ids share a name."""
    return "".join(
        ch if _SAFE.fullmatch(ch) else "".join(f"_{byte:02x}" for byte in ch.encode("utf-8"))
        for ch in task_id
    )


def unit_name(task_id: str, attempt: int, restarts: int) -> str:
    """The worker unit of a lease (without ``.service``): its task, attempt and restart."""
    return f"ctr-worker-{safe_name(task_id)}-a{attempt}-r{restarts}"


def deadline_unit(unit: str, stamp: int) -> str:
    """A deadline timer of ``unit`` (without ``.timer``). ``stamp`` makes each one's name
    new, also across an agent restart; the journal keeps the current one's name."""
    return f"{unit}-deadline-{stamp}"


class WorkerUnits:
    """The worker user's units; ``run`` replaces :func:`subprocess.run` in tests."""

    def __init__(self, worker_user: str, *, run: Runner | None = None) -> None:
        self._user = worker_user
        self._run = run

    def _as_worker(
        self,
        argv: Sequence[str],
        *,
        ok: Collection[int] = (0,),
        timeout: float = AS_USER_TIMEOUT_S,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return run_as_user_ok(
                self._user,
                ["sh", "-c", _USER_MANAGER, "sh", *argv],
                ok=ok,
                what=" ".join(argv[:2]),
                set_home=True,
                timeout=timeout,
                run=self._run,
            )
        except AsUserError as exc:
            raise UnitError(str(exc)) from exc

    def start(
        self,
        unit: str,
        *,
        argv: Sequence[str],
        env: Mapping[str, str],
        cwd: str,
        run_dir: Path,
    ) -> None:
        """Start the worker ``argv`` in ``cwd`` as the unit ``unit``.

        ``env`` may hold only the names that may be shown on a command line
        (:data:`config.linux_user.ENV_PAIR_NAMES`): a unit's environment is in its
        command line here. Its output goes to :data:`STDOUT_FILE` and :data:`STDERR_FILE` in
        ``run_dir``, which is the lease's own (a restart is a new unit and run directory).
        """
        for name in env:
            if name not in ENV_PAIR_NAMES or name == "HOME":
                raise UnitError(
                    f"the grant's environment names {name!r}: only "
                    f"{sorted(ENV_PAIR_NAMES - {'HOME'})} may be passed to a worker unit"
                )
        setenv = [f"--setenv={k}={v}" for k, v in env.items()]
        self._as_worker(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                f"--unit={unit}",
                f"--working-directory={cwd}",
                "--property=KillMode=control-group",
                f"--property=TimeoutStopSec={STOP_TIMEOUT_S}",
                f"--property=StandardOutput=truncate:{run_dir / STDOUT_FILE}",
                f"--property=StandardError=truncate:{run_dir / STDERR_FILE}",
                f"--setenv=CTR_EXIT_FILE={run_dir / EXIT_FILE}",
                *setenv,
                "--",
                "/bin/sh",
                "-c",
                _WRAPPER,
                "sh",
                *argv,
            ]
        )

    def is_active(self, unit: str) -> bool:
        """Whether the worker unit runs (or is starting or stopping). ``systemctl`` exits
        non-zero for a unit that does not run, as it does when it cannot ask, so only
        its words are read; anything else is :class:`UnitError`."""
        done = self._as_worker(
            ["systemctl", "--user", "is-active", f"{unit}.service"], ok=range(0, 256)
        )
        word = done.stdout.strip()
        if word in _ACTIVE:
            return True
        if word in _INACTIVE:
            return False
        raise UnitError(
            f"systemctl is-active {unit} as {self._user!r} exited {done.returncode} "
            f"with {word or 'no answer'!r}: {done.stderr.strip() or '(no message)'}"
        )

    def stop(self, unit: str) -> None:
        """Stop the worker unit and confirm it is gone; :class:`TerminateFailed` if not.
        The stop may take systemd's whole ``TimeoutStopSec`` before its SIGKILL."""
        self._as_worker(
            ["systemctl", "--user", "stop", f"{unit}.service"],
            ok=(0, 5),
            timeout=STOP_TIMEOUT_S + AS_USER_TIMEOUT_S,
        )
        if self.is_active(unit):
            raise TerminateFailed(f"worker unit {unit} is still active after it was stopped")

    def arm_deadline(self, unit: str, seconds: float, *, timer: str) -> None:
        """Stop ``unit`` in ``seconds`` with the new timer ``timer``."""
        self._as_worker(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                f"--unit={timer}",
                f"--on-active={max(1, int(seconds))}s",
                "--timer-property=AccuracySec=1s",
                "systemctl",
                "--user",
                "stop",
                f"{unit}.service",
            ]
        )

    def clear_deadline(self, timer: str) -> None:
        """Stop a deadline timer; one that is not loaded is already gone."""
        self._as_worker(["systemctl", "--user", "stop", f"{timer}.timer"], ok=(0, 5))

    @staticmethod
    def exit_code(run_dir: Path, *, owner_uid: int) -> int | None:
        """The worker's exit status, or ``None`` when it was stopped before writing one.
        Read as :func:`agent.worker_files.read_worker_file` reads, which raises
        :class:`agent.worker_files.WorkerFileError` for a file not the worker's."""
        data = read_worker_file(run_dir, EXIT_FILE, owner_uid=owner_uid, limit=64)
        if data is None:
            return None
        text = data.decode("ascii", errors="replace").strip()
        return int(text) if text.lstrip("-").isdigit() else None
