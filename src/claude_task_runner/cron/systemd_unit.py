"""``--user`` systemd unit installer (alternative to cron watchdog).

Per ADR-0002 and the Plan agent's review, systemd is strictly better
than cron when available: native restart policies, journald log
integration, and single-instance enforcement via the unit's own state
machine.

The supervisor runs as a long-lived ``simple`` service with
``Restart=on-failure``. Systemd handles backoff, exit-code tracking,
and signals, so we don't need our :mod:`cron.backoff` module under
systemd. The unit's restart policy comes from the queue's
``[watchdog]`` table instead, and with ``[supervisor].adopt_workers``
off its stop timeout comes from ``[task_caps]`` (see
:func:`build_unit_text`). Nothing on
the systemd path runs ``watchdog tick``, and a systemd ``install``
does not register its queue with the cron watchdog.

When operators have neither systemd-as-PID-1 nor ``systemctl --user``
working (e.g. inside Docker without a tmpfiles.d setup), we fall back
to cron. Detection is in :func:`is_systemd_user_available`.
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from claude_task_runner.config.loader import CONFIG_ERROR_EXIT_STATUS
from claude_task_runner.config.schema import TaskCapsSettings, WatchdogSettings
from claude_task_runner.cron.command_env import c_locale_env

logger = logging.getLogger(__name__)

UNIT_NAME = "claude-task-runner"
"""systemd unit name; appended to ``~/.config/systemd/user/`` as
``<UNIT_NAME>.service``."""

_SYSTEMD_MAX_WHOLE_SECONDS = 18_446_744_073_708
"""The largest whole part of a time span, in seconds, that systemd
accepts: just under 2**64 microseconds. ``systemd-analyze timespan``
(systemd 255) rejects one more with "Numerical result out of range"."""

_SYSTEMD_MAX_UNSIGNED = 2**32 - 1
"""The largest ``StartLimitBurst=`` systemd accepts; one more is
"Failed to parse unsigned value"."""

START_DIRECTIVES = frozenset(
    {"Type", "Environment", "ExecStart", "WorkingDirectory", "StandardOutput", "StandardError"}
)
"""The unit's directives that systemd applies only when it starts the
service's main process. A running supervisor keeps the values it started
with: neither ``daemon-reload`` nor ``systemctl --user enable --now`` on
an active unit changes them. Checked on systemd 255 for ``ExecStart``."""

RELOADED_DIRECTIVES = frozenset(
    {
        "Description",
        "After",
        "StartLimitIntervalSec",
        "StartLimitBurst",
        "ExecStop",
        "KillMode",
        "TimeoutStopSec",
        "Restart",
        "RestartSec",
        "RestartPreventExitStatus",
        "WantedBy",
    }
)
"""The unit's other directives. systemd reads them from the reloaded unit
when it next stops the service or decides whether to restart it, so a
``daemon-reload`` applies them to a running supervisor. Checked on
systemd 255 for ``RestartSec``, ``StartLimitBurst``,
``StartLimitIntervalSec``, ``ExecStop``, ``TimeoutStopSec`` and
``KillMode``. A throwaway unit started with ``TimeoutStopSec=60`` and
reloaded with ``3`` stopped in 3 s, and one reloaded from 3 to 8 in 8 s.
Every directive that :func:`build_unit_text` writes is in exactly one of
these two sets."""


class SystemdError(RuntimeError):
    """Failure to interact with ``systemctl --user``."""


class UnitSettingError(ValueError):
    """A setting the unit cannot carry: systemd cannot parse its line, or
    would read it as something else.

    systemd ignores a unit line it cannot parse, with only a journal
    warning, and falls back to its own default: ``RestartSec=100ms``,
    and the manager's ``DefaultStartLimitBurst=`` (5),
    ``DefaultStartLimitIntervalSec=`` (10 s) and ``DefaultTimeoutStopSec=``
    (90 s) unless configured otherwise. So such a value is refused before
    the unit is written."""


@dataclass(frozen=True)
class SystemdInstallPlan:
    """Proposed systemd unit installation.

    Attributes
    ----------
    unit_path
        Where the unit file will be written.
    unit_text
        Full ``[Unit]/[Service]/[Install]`` content.
    enable_command
        The exact ``systemctl --user`` command sequence the operator
        will run after confirming.
    block_existed
        Whether a unit with this name already exists at ``unit_path``.
    existing_text
        That unit's text, or ``None`` when there is none. Compare it
        with ``unit_text`` through :func:`changed_start_directives`.
    """

    unit_path: Path
    unit_text: str
    enable_command: list[str]
    block_existed: bool
    existing_text: str | None = None


def is_systemd_user_available(systemctl_executable: str = "systemctl") -> bool:
    """Heuristic: can we use ``systemctl --user``?

    Checks both that ``systemctl`` is on PATH AND that ``--user`` mode
    actually responds. Returns False on any failure (missing binary,
    no D-Bus session, container without systemd, etc.).
    """
    if shutil.which(systemctl_executable) is None:
        return False
    try:
        proc = subprocess.run(
            [systemctl_executable, "--user", "is-system-running"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=c_locale_env(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    # ``is-system-running`` prints status text and exits 0/non-0 based
    # on whether the user manager is healthy. Even ``degraded`` (exit
    # 1) means user units are usable. We just need NOT-EXIT-127 and not
    # the "Failed to connect to user scope bus" stderr.
    if proc.returncode in (0, 1):
        return "running" in proc.stdout or "degraded" in proc.stdout
    return False


def systemd_unit_dir() -> Path:
    """Resolve ``~/.config/systemd/user/``."""
    return Path.home() / ".config" / "systemd" / "user"


def systemd_unit_path() -> Path:
    """Resolve ``<systemd_unit_dir>/<UNIT_NAME>.service``."""
    return systemd_unit_dir() / f"{UNIT_NAME}.service"


def _drain_command_from(supervisor_command: str) -> str:
    """Derive the ``supervisor drain`` invocation from the ``supervisor start`` one.

    Reuses the same binary path, ``--queue``, and ``--config`` so the
    unit's stop command can be generated without the caller having to
    pass it explicitly. Appends ``--no-wait`` so the ExecStop process
    returns immediately after signalling SIGUSR1; systemd's own
    main-PID wait (capped by ``TimeoutStopSec``) governs the drain
    duration. Falls back to a substring substitution that does nothing
    if ``supervisor_command`` doesn't include ``supervisor start`` —
    the operator can still hand-edit the unit.
    """
    return supervisor_command.replace(" supervisor start", " supervisor drain") + " --no-wait"


def _stop_command_from(supervisor_command: str) -> str:
    """Derive the ``supervisor stop`` invocation from the ``supervisor start`` one.

    The fast-stop ExecStop used when ``[supervisor].adopt_workers`` is on
    (ADR-0025): ``supervisor stop`` sends a single SIGTERM and returns,
    which trips the daemon's fast-stop handler (stop dispatching, exit
    promptly without joining worker threads). Reuses the same binary
    path, ``--queue``, and ``--config`` as ExecStart. Falls back to a
    no-op substring substitution if ``supervisor start`` isn't present.
    """
    return supervisor_command.replace(" supervisor start", " supervisor stop")


# Short ExecStop timeout for the adoption fast-stop path (ADR-0025).
# A stop ends the supervisor's sleep between ticks within
# `supervisor.daemon.SIGNAL_CHECK_INTERVAL_S` (0.5 s). A stop that arrives
# during a tick waits for the tick's usage poll, about 8 s on the live
# runner. A TTY capture that runs into its `[usage]` capture timeouts
# can take longer than 30 s, and such a stop still ends in SIGKILL. 30 s
# still lets `systemctl restart` be near-instant instead of waiting out
# the drain's ceiling, the task cap.
_ADOPT_TIMEOUT_STOP_SEC = 30


# What systemd reads in an ExecStart= argument other than as literal text: whitespace splits the
# command into arguments, quotes and backslash quote and escape, ``$`` expands a variable, and ``%``
# starts a specifier. (``;`` is a command separator only as a word of its own, so inside a path
# it is literal.) In a value such as WorkingDirectory= the rest of the line is the value, so only the
# specifier ``%`` is read, and a trailing backslash joins the next line to it. A control character
# is refused in both: a newline ends the directive and starts another, so a path holding one would
# write any directive into the unit.
_CONTROL = r"\x00-\x1f\x7f"
_NOT_PLAIN_IN_AN_ARGUMENT = re.compile(rf"""[\s%$"'\\{_CONTROL}]""")
_NOT_PLAIN_IN_A_VALUE = re.compile(rf"[%{_CONTROL}]")


def require_plain_unit_path(path: Path | str, what: str, *, argument: bool) -> str:
    """``path`` as text, fit for the unit line it goes into, or :class:`UnitSettingError`.

    The unit writes ``what`` without quoting or escaping it, so a path holding a character
    systemd reads there would reach it as several arguments, as another path, or as another
    directive. ``argument`` is True for a word of an ExecStart= command (the supervisor binary,
    ``--queue``, ``--config``) and False for a value such as WorkingDirectory=. A path that
    would be misread is refused and not written wrongly, which would fail to start on every run
    with exit status 2 or, with a newline in it, would write a directive of the caller's choosing.
    """
    text = str(path)
    pattern = _NOT_PLAIN_IN_AN_ARGUMENT if argument else _NOT_PLAIN_IN_A_VALUE
    if (bad := pattern.search(text)) is not None:
        forbidden = (
            "whitespace, a control character or any of % $ \" ' \\"
            if argument
            else "% or a control character"
        )
        line = "an ExecStart= argument" if argument else "a unit value"
        raise UnitSettingError(
            f"{what} {text!r} holds {bad.group(0)!r}, which the unit file cannot carry unquoted "
            f"in {line}; use a path without {forbidden}"
        )
    if not argument:
        if text.endswith("\\"):
            raise UnitSettingError(
                f"{what} {text!r} ends with a backslash, which a unit file reads as a line "
                "continuation; use a path that does not end with one"
            )
        if text != text.strip():
            raise UnitSettingError(
                f"{what} {text!r} starts or ends with whitespace, which a unit file strips from "
                "a value; use a path without it"
            )
    return text


def _timespan(seconds: float, setting: str) -> str:
    """``seconds`` as a systemd time span, for ``setting``, such as
    ``[watchdog].restart_cooldown_s``.

    Rounded to systemd's resolution of one microsecond, and never in
    exponent form, which systemd rejects (``1e-07``). A whole number
    renders without a fraction (``30.0`` as ``30``), and ``0.25`` as
    ``0.25``. A span under half a microsecond renders as ``0``, which
    systemd reads as no delay (``RestartSec``) or no rate limit
    (``StartLimitIntervalSec``); the cron watchdog treats such a span
    the same way. For ``TimeoutStopSec`` it reads ``0`` as no timeout,
    so :func:`_drain_timeout` refuses such a span.

    Raises :class:`UnitSettingError` for a span systemd would reject.
    """
    if not math.isfinite(seconds):
        raise UnitSettingError(f"{setting} = {seconds} is not a finite number of seconds")
    text = f"{seconds:.6f}".rstrip("0").rstrip(".")
    if int(text.partition(".")[0]) > _SYSTEMD_MAX_WHOLE_SECONDS:
        raise UnitSettingError(
            f"{setting} = {seconds} is longer than systemd accepts ({_SYSTEMD_MAX_WHOLE_SECONDS} s)"
        )
    return text


def _burst(count: int, setting: str) -> str:
    """``count`` as a ``StartLimitBurst=`` value, for ``setting``.

    Raises :class:`UnitSettingError` for a count systemd would reject.
    """
    if count > _SYSTEMD_MAX_UNSIGNED:
        raise UnitSettingError(
            f"{setting} = {count} is more than systemd accepts ({_SYSTEMD_MAX_UNSIGNED})"
        )
    return str(count)


def _drain_timeout(task_caps: TaskCapsSettings) -> str:
    """``TimeoutStopSec`` for the drain wiring: ``[task_caps].max_duration_s_per_task``.

    That is the longest the cap lets an attempt run, and every attempt
    in flight when a stop begins started before it. A cap of 0 is no
    limit, so the stop waits for as long as the tasks run: ``infinity``.

    Raises :class:`UnitSettingError` for a cap :func:`_timespan` refuses,
    and for one it would write as ``0``. systemd reads
    ``TimeoutStopSec=0`` as no timeout, not a short one (checked on
    systemd 255).
    """
    setting = "[task_caps].max_duration_s_per_task"
    cap = task_caps.max_duration_s_per_task
    if cap == 0:
        return "infinity"
    span = _timespan(cap, setting)
    if span == "0":
        raise UnitSettingError(
            f"{setting} = {cap} rounds to 0 at systemd's resolution of one microsecond, "
            "and systemd reads TimeoutStopSec=0 as no timeout"
        )
    return span


def build_unit_text(
    *,
    supervisor_command: str,
    queue_dir: Path,
    watchdog: WatchdogSettings,
    task_caps: TaskCapsSettings,
    description: str = "Claude Code task-runner supervisor",
    adopt_workers: bool = True,
) -> str:
    """Build the ``[Unit]/[Service]/[Install]`` text.

    ``supervisor_command`` is the full command line to invoke (e.g.
    ``/home/bill/.venv/bin/claude-task-runner supervisor start --queue
    /home/bill/queue``).

    ``task_caps`` is the queue's ``[task_caps]`` table. With adoption off
    its ``max_duration_s_per_task`` is the stop timeout (see below); with
    adoption on the unit does not use it.

    The restart policy comes from ``watchdog``, the queue's
    ``[watchdog]`` table (the settings :mod:`cron.backoff` takes for the
    cron watchdog):

    * ``RestartSec`` is ``restart_cooldown_s``: how long systemd waits
      after a crash before it restarts the supervisor.
    * ``StartLimitBurst`` is ``crash_loop_threshold`` and
      ``StartLimitIntervalSec`` is ``restart_backoff_max_s``: once the
      unit has been started more than that many times within that many
      seconds, systemd stops restarting it. It can be started by hand
      once the interval has passed, or at once after ``systemctl --user
      reset-failed``. The cron watchdog backs off and retries instead.
    * ``RestartPreventExitStatus`` is ``0`` and
      :data:`config.loader.CONFIG_ERROR_EXIT_STATUS` (78): a clean exit,
      and a ``supervisor start`` that refused to start because its
      configuration's content is wrong, are not restarted. The unit stays
      ``failed``, with the reason in the journal, until it is started
      again by hand. A start refused because a file could not be read yet
      exits 1 and is retried like a crash.

    With the package defaults (30 s, 5 and 600 s) the unit is the one
    this function wrote before it read ``[watchdog]``. Seconds are
    rendered by :func:`_timespan`. A value systemd would reject raises
    :class:`UnitSettingError`, so no unit is written that systemd would
    run with its own defaults instead.

    Stop wiring depends on ``adopt_workers`` (ADR-0025):

    * **Adoption ON (default).** ``ExecStop`` calls ``supervisor stop``
      (a single SIGTERM) so ``systemctl stop`` / ``restart`` trips the
      daemon's *fast stop*: it stops dispatching and exits promptly
      without joining worker threads. The file-backed workers keep
      running as independent processes and the next supervisor adopts
      them — so ``TimeoutStopSec`` is a short fixed bound
      (:data:`_ADOPT_TIMEOUT_STOP_SEC`), whatever ``task_caps`` says.
    * **Adoption OFF.** ``ExecStop`` calls ``supervisor drain --no-wait``
      (SIGUSR1). systemd sends SIGTERM as soon as it returns (checked on
      systemd 255), and the supervisor then exits once each dispatch
      thread has finished its attempt. ``TimeoutStopSec`` is
      ``task_caps.max_duration_s_per_task``, or ``infinity`` for a cap
      of 0 (see :func:`_drain_timeout`). It has no margin over the cap:
      an attempt in flight began before the stop, so its cap runs out no
      later than the timeout. The timeout does not cover time outside
      the cap: a pre-dispatch hook still running when the stop began,
      the post-dispatch hook, how late the dispatcher notices a spent
      cap (it checks when the agent emits an event), or a task's
      ``max_duration_s_override`` above the queue's cap. With the
      default cap, 14400 s, the unit is the one this function wrote
      before it read ``[task_caps]``. This is the historical PR-11
      wiring, except for the ``-`` prefix described below.

    In both cases ``KillMode=process`` keeps systemd from signalling the
    dispatched ``claude`` subprocesses if it ever escalates to SIGKILL
    on the main PID after ``TimeoutStopSec`` — required for adoption so
    the surviving workers aren't killed on supervisor stop, and harmless
    for the drain path.

    Also in both cases, ``ExecStop`` carries systemd's ``-`` prefix, so
    systemd ignores its exit status. systemd runs ExecStop even when the
    supervisor has already exited on its own (``supervisor stop`` or a
    finished drain). By then the supervisor has
    removed its PID file, so ``supervisor stop`` and ``supervisor drain``
    exit 1. Without the prefix, that exit 1 would leave the unit
    ``failed (Result: exit-code)`` after every clean exit. It would also
    make ``Restart=on-failure`` restart a supervisor that died of a
    signal systemd counts as clean (SIGHUP, SIGINT, SIGTERM or SIGPIPE).
    The restart would come from the failed ExecStop, not from how the
    supervisor exited.

    For ``systemctl restart``, systemd runs ExecStop, waits for the main
    PID to exit, then starts the unit again. ``Restart=on-failure``
    covers crashes only — it never fires for an operator-driven
    stop/restart.
    """
    if adopt_workers:
        stop_command = _stop_command_from(supervisor_command)
        timeout_stop = str(_ADOPT_TIMEOUT_STOP_SEC)
    else:
        stop_command = _drain_command_from(supervisor_command)
        timeout_stop = _drain_timeout(task_caps)
    restart_sec = _timespan(watchdog.restart_cooldown_s, "[watchdog].restart_cooldown_s")
    start_limit_burst = _burst(watchdog.crash_loop_threshold, "[watchdog].crash_loop_threshold")
    start_limit_interval = _timespan(
        watchdog.restart_backoff_max_s, "[watchdog].restart_backoff_max_s"
    )
    return (
        "[Unit]\n"
        f"Description={description}\n"
        "After=default.target\n"
        f"StartLimitIntervalSec={start_limit_interval}\n"
        f"StartLimitBurst={start_limit_burst}\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        # systemd-user units start with a near-empty environment. The
        # supervisor's `usage capture` spawns `claude` via pexpect, which
        # needs (a) a working TERM for the TUI to render at all, and (b)
        # PATH to include `~/.local/bin` so pipx-installed Claude binaries
        # resolve under `shutil.which("claude")`. Without these,
        # safe_poll() returns UsageCaptureSpawnError every tick and the
        # supervisor sits in IDLE forever even though the queue has work.
        # Operators can override with `systemctl --user edit
        # claude-task-runner.service` if their setup differs.
        "Environment=TERM=xterm-256color\n"
        "Environment=PATH=%h/.local/bin:/usr/local/sbin:"
        "/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
        f"ExecStart={supervisor_command}\n"
        # `-`: systemd ignores ExecStop's exit status (see docstring).
        # After a clean exit the supervisor has removed its PID file, so
        # ExecStop still runs and exits 1 ("No PID file"). Without the
        # prefix that marks the unit failed after every clean exit.
        f"ExecStop=-{stop_command}\n"
        f"WorkingDirectory={require_plain_unit_path(queue_dir, 'the queue directory', argument=False)}\n"
        # Stop wiring (see docstring): KillMode=process so dispatched
        # claude subprocesses are never signalled on supervisor stop —
        # essential for the adoption path where they must survive.
        "KillMode=process\n"
        f"TimeoutStopSec={timeout_stop}\n"
        "Restart=on-failure\n"
        f"RestartSec={restart_sec}\n"
        # Don't restart when the supervisor exits cleanly (a successful
        # drain or fast-stop), or refuses to start because its
        # configuration does not load: a restart would fail the same way
        # until the start limit stopped the unit anyway.
        f"RestartPreventExitStatus=0 {CONFIG_ERROR_EXIT_STATUS}\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def build_install_plan(
    *,
    supervisor_command: str,
    queue_dir: Path,
    watchdog: WatchdogSettings,
    task_caps: TaskCapsSettings,
    unit_path: Path | None = None,
    adopt_workers: bool = True,
) -> SystemdInstallPlan:
    """Compute what installing the systemd unit will do.

    ``watchdog`` is the queue's ``[watchdog]`` table, which sets the
    unit's restart policy (see :func:`build_unit_text`). ``task_caps``
    is its ``[task_caps]`` table, whose ``max_duration_s_per_task`` sets
    how long a stop waits for the drain when adoption is off. Neither
    has a default, so a caller cannot fall back to a hardcoded policy or
    timeout by leaving it out. ``adopt_workers`` selects the stop wiring
    (ADR-0025): True (default) wires the fast-stop ExecStop + short
    ``TimeoutStopSec``; False keeps the graceful-drain ExecStop, with the
    task cap as the timeout. The CLI passes the queue's
    ``[supervisor].adopt_workers`` so the generated unit matches the
    runtime behaviour.

    Raises :class:`UnitSettingError` for a ``[watchdog]`` value, or with
    adoption off a ``[task_caps].max_duration_s_per_task``, that the
    unit cannot carry.
    """
    target = unit_path if unit_path is not None else systemd_unit_path()
    unit_text = build_unit_text(
        supervisor_command=supervisor_command,
        queue_dir=queue_dir,
        watchdog=watchdog,
        task_caps=task_caps,
        adopt_workers=adopt_workers,
    )
    enable_command = [
        "systemctl",
        "--user",
        "enable",
        "--now",
        f"{UNIT_NAME}.service",
    ]
    existing_text = target.read_text() if target.exists() else None
    return SystemdInstallPlan(
        unit_path=target,
        unit_text=unit_text,
        enable_command=enable_command,
        block_existed=existing_text is not None,
        existing_text=existing_text,
    )


def _directive_values(unit_text: str) -> dict[str, list[str]]:
    """Map each directive in ``unit_text`` to its values, in file order."""
    values: dict[str, list[str]] = {}
    for line in unit_text.splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.startswith(("#", ";", "[")):
            values.setdefault(key.strip(), []).append(value.strip())
    return values


def changed_start_directives(old_text: str | None, new_text: str) -> list[str]:
    """Return the :data:`START_DIRECTIVES` whose values differ, sorted.

    ``old_text`` is the unit as it was, ``None`` when there was none.
    When the unit is active, a change to these reaches its supervisor
    only when the unit next starts; ``install`` says so. Other changes
    apply at ``daemon-reload`` (see :data:`RELOADED_DIRECTIVES`)."""
    if old_text is None:
        return []
    return [k for k in changed_directives(old_text, new_text) if k in START_DIRECTIVES]


def changed_directives(old_text: str, new_text: str) -> list[str]:
    """Return every directive whose values differ between two unit texts, sorted."""
    old, new = _directive_values(old_text), _directive_values(new_text)
    return sorted(k for k in old.keys() | new.keys() if old.get(k, []) != new.get(k, []))


def unit_queue(unit_text: str) -> Path | None:
    """Return the queue a unit runs: its ``WorkingDirectory=``, if it has one."""
    values = _directive_values(unit_text).get("WorkingDirectory")
    return Path(values[-1]) if values else None


def unit_exec_start(unit_text: str) -> str | None:
    """Return a unit's ``ExecStart=`` command line, if it has one."""
    values = _directive_values(unit_text).get("ExecStart")
    return values[-1] if values else None


def is_unit_active(systemctl_executable: str = "systemctl") -> bool:
    """Whether the unit's service is running, per ``systemctl --user is-active``.

    Only ``active`` counts. A unit that systemd is about to restart after
    a crash starts its next process from the reloaded unit anyway. False
    when ``systemctl`` is not on PATH, which :func:`apply_plan` then
    reports."""
    if shutil.which(systemctl_executable) is None:
        return False
    proc = subprocess.run(
        [systemctl_executable, "--user", "is-active", f"{UNIT_NAME}.service"],
        capture_output=True,
        text=True,
        check=False,
        env=c_locale_env(),
    )
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def apply_plan(
    plan: SystemdInstallPlan,
    *,
    systemctl_executable: str = "systemctl",
    daemon_reload: bool = True,
) -> None:
    """Write the unit file and run ``systemctl --user enable --now``.

    ``daemon_reload=True`` is the safe default — required when an
    existing unit text was changed. Tests can disable it to avoid the
    side effect.

    ``enable --now`` starts a stopped unit but does not restart an active
    one, so a running supervisor keeps any :data:`START_DIRECTIVES` it
    started with until the unit restarts.
    """
    plan.unit_path.parent.mkdir(parents=True, exist_ok=True)
    plan.unit_path.write_text(plan.unit_text)

    if shutil.which(systemctl_executable) is None:
        raise SystemdError(f"{systemctl_executable!r} not found on PATH")

    if daemon_reload:
        proc = subprocess.run(
            [systemctl_executable, "--user", "daemon-reload"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise SystemdError(f"daemon-reload failed: {proc.stderr.strip()}")

    # Substitute systemctl_executable for the leading "systemctl" in the
    # enable command so tests can pass a fake binary.
    enable_argv = [systemctl_executable, *plan.enable_command[1:]]
    proc = subprocess.run(
        enable_argv,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemdError(f"{' '.join(enable_argv)} failed: {proc.stderr.strip()}")


def uninstall(
    *,
    unit_path: Path | None = None,
    systemctl_executable: str = "systemctl",
) -> bool:
    """Disable + stop the unit, remove its file and reload systemd. Returns True if the
    unit existed and was removed; False if there was nothing to do.

    A ``disable --now`` that fails raises :class:`SystemdError` with systemctl's message, and
    nothing is removed: the unit may still be running, and its file is what a retry needs. A
    unit that systemd does not know (``does not exist``, ``not loaded``) is not a failure.

    The reload comes after the file is gone: a reload while it is still there
    re-reads it, and nothing reloads afterwards, so systemd would keep the
    definition of a unit that no longer exists until the next reload. A reload that exits
    non-zero is logged at WARNING. Failure to remove an existing unit file raises (via
    ``unlink``), after the reload; a reload that itself raises then is attached to that error
    as a note, not put in its place.
    """
    target = unit_path if unit_path is not None else systemd_unit_path()
    existed = target.exists()
    has_systemctl = shutil.which(systemctl_executable) is not None
    if has_systemctl:
        _disable_unit([systemctl_executable, "--user", "disable", "--now", f"{UNIT_NAME}.service"])
    reload_argv = [systemctl_executable, "--user", "daemon-reload"]
    try:
        if existed:
            target.unlink()
    except BaseException as first:
        # The reload then re-reads what is still there.
        if has_systemctl:
            try:
                _run_uninstall_step(reload_argv)
            except Exception as second:
                first.add_note(f"{' '.join(reload_argv)} also failed: {second!r}")
        raise
    if has_systemctl:
        _run_uninstall_step(reload_argv)
    return existed


_UNIT_UNKNOWN = re.compile(
    rf"Unit (?:file )?{re.escape(UNIT_NAME)}\.service (?:does not exist|not loaded)"
)
"""What ``systemctl disable --now`` says of a unit systemd has no file for or has not loaded."""


def _disable_unit(argv: list[str]) -> None:
    """Run ``systemctl --user disable --now`` for :func:`uninstall`.

    Raises :class:`SystemdError` naming systemctl's message, unless the message says the unit
    is not there (it is then already as uninstalling wants it).
    """
    proc = subprocess.run(argv, capture_output=True, text=True, check=False, env=c_locale_env())
    if proc.returncode == 0:
        return
    message = (proc.stderr or "").strip()
    if _UNIT_UNKNOWN.search(message):
        logger.debug("%s: %s", " ".join(argv), message)
        return
    raise SystemdError(f"{' '.join(argv)} failed with exit {proc.returncode}: {message}")


def _run_uninstall_step(argv: list[str]) -> None:
    """Run one ``systemctl`` step of :func:`uninstall`; a non-zero exit is logged, not raised."""
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        logger.warning(
            "systemctl uninstall step %r returned %d: %s",
            " ".join(argv),
            proc.returncode,
            (proc.stderr or "").strip(),
        )
