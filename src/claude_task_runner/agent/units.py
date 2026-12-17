"""Workers as transient systemd units of the worker user (ADR-0048 sections 2 and 7).

Every command here runs as the worker user through ``sudo -n -u`` (:mod:`as_user`), in
that user's own service manager (``systemctl --user``, which needs the user to linger):

* the worker is a **transient service** named after its lease, so it belongs to
  neither the agent nor ``sudo``: stopping or upgrading the agent does not stop it, and
  the agent finds it again from the lease alone. Its output goes to files in the run
  directory, and a small ``sh`` wrapper writes its exit status beside them;
* its **deadline** is a transient timer of the same manager that stops the service.
  ``systemd`` does not let ``RuntimeMaxSec`` of a running unit be changed, so each
  acknowledged renewal starts a new timer and then stops the one before. The deadline
  holds while the agent is down: the timer belongs to the worker user's manager.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from claude_task_runner.as_user import AsUserError, Runner, run_as_user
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

_UNIT_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


class UnitError(RuntimeError):
    """A ``systemctl`` or ``systemd-run`` call as the worker user failed or could not run."""


class TerminateFailed(UnitError):
    """A worker's unit is still active after it was stopped."""


def unit_name(task_id: str, attempt: int, restarts: int) -> str:
    """The worker unit of a lease (without ``.service``): its task, attempt and restart."""
    safe = _UNIT_CHARS.sub(lambda m: f"_{ord(m.group()):02x}", task_id)
    return f"ctr-worker-{safe}-a{attempt}-r{restarts}"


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
        self, argv: Sequence[str], *, ok: Sequence[int] = (0,)
    ) -> subprocess.CompletedProcess[str]:
        try:
            done = run_as_user(
                self._user,
                ["sh", "-c", _USER_MANAGER, "sh", *argv],
                set_home=True,
                run=self._run,
            )
        except AsUserError as exc:
            raise UnitError(str(exc)) from exc
        if done.returncode not in ok:
            raise UnitError(
                f"{' '.join(argv[:2])} as {self._user!r} exited {done.returncode}: "
                f"{done.stderr.strip() or '(no message)'}"
            )
        return done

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
        """Whether the worker unit runs (or is starting or stopping)."""
        done = self._as_worker(
            ["systemctl", "--user", "is-active", f"{unit}.service"], ok=range(0, 256)
        )
        return done.stdout.strip() in ("active", "activating", "deactivating", "reloading")

    def stop(self, unit: str) -> None:
        """Stop the worker unit and confirm it is gone; :class:`TerminateFailed` if not."""
        self._as_worker(["systemctl", "--user", "stop", f"{unit}.service"], ok=(0, 5))
        if self.is_active(unit):
            raise TerminateFailed(f"worker unit {unit} is still active after it was stopped")

    def set_deadline(self, unit: str, seconds: float, *, timer: str, previous: str | None) -> None:
        """Stop ``unit`` in ``seconds`` with the new timer ``timer``, then stop ``previous``."""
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
        if previous is not None and previous != timer:
            self.clear_deadline(previous)

    def clear_deadline(self, timer: str) -> None:
        """Stop a deadline timer; one that is not loaded is already gone."""
        self._as_worker(["systemctl", "--user", "stop", f"{timer}.timer"], ok=(0, 5))

    @staticmethod
    def exit_code(run_dir: Path) -> int | None:
        """The worker's exit status, or ``None`` when it was stopped before writing one."""
        try:
            text = (run_dir / EXIT_FILE).read_text(encoding="ascii").strip()
        except OSError:
            return None
        return int(text) if text.lstrip("-").isdigit() else None
