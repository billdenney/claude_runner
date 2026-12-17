"""``claude-task-runner install`` and ``install uninstall`` — wire up
or remove the watchdog (systemd or cron) with operator confirmation.

Per ADR-0014, every cutoff is configurable, but the *interactive*
nature of install (TTY confirmation, ``crontab -`` invocation,
``systemctl`` call) makes this the I/O bookend to the pure planning
modules in :mod:`cron.install` / :mod:`cron.systemd_unit`.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import typer
from rich.console import Console
from rich.prompt import Confirm

from claude_task_runner.cli._helpers import (
    CWD_DEFAULT_LABEL,
    broken_accounts_message,
    cli_console,
    literal,
    load_settings_or_exit,
    require_queue_option,
    resolve_per_queue_config,
    styled,
)
from claude_task_runner.clock import RealClock
from claude_task_runner.config.loader import config_error_exit_status, resolve_accounts
from claude_task_runner.cron import install as cron_install
from claude_task_runner.cron import registry as registry_mod
from claude_task_runner.cron import systemd_unit as systemd_mod

app = typer.Typer(no_args_is_help=False, invoke_without_command=False, rich_markup_mode=None)


def _watchdog_script_path() -> Path:
    """Resolve the absolute path to the packaged ``watchdog.sh``."""
    return Path(__file__).resolve().parent.parent / "cron" / "watchdog.sh"


def _supervisor_command(queue_dir: Path, config: Path | None = None) -> str:
    """Build the absolute command line systemd should invoke.

    Uses ``shutil.which`` so the ExecStart= line is fully-qualified
    (systemd does not search PATH by default for user units).

    When the operator passes ``--config`` to ``install``, propagate it
    into the ExecStart line so the supervisor that systemd launches
    reads the same per-queue TOML the operator validated against.
    Previously the ``--config`` flag was accepted by ``install`` but
    dropped on the floor, leaving the supervisor to fall back to
    defaults (e.g. wrong ``config_dir`` -> wrong Claude account).
    ``config`` must be absolute, as ``install`` makes it: the unit runs
    with ``WorkingDirectory=<queue>``, where a relative path would name
    a file under the queue rather than the one ``install`` checked.
    """
    exe = shutil.which("claude-task-runner")
    if exe is None:
        typer.echo("claude-task-runner not found on PATH; is the package installed?", err=True)
        raise typer.Exit(code=2)
    # The unit holds these three as ExecStart= words without quoting or escaping; a path with a
    # character systemd would read there raises UnitSettingError, which `install` reports and
    # exits 2 on.
    cmd = (
        f"{systemd_mod.require_plain_unit_path(exe, 'the claude-task-runner executable', argument=True)}"
        f" supervisor start --queue {systemd_mod.require_plain_unit_path(queue_dir, '--queue', argument=True)}"
    )
    if config is not None:
        cmd += f" --config {systemd_mod.require_plain_unit_path(config, '--config', argument=True)}"
    return cmd


def _detect_init_system(preferred: str) -> str:
    """Decide whether to use systemd or cron.

    ``preferred`` is the operator's ``[supervisor].preferred_init_system``
    setting: ``"auto"``, ``"systemd"``, or ``"cron"``.
    """
    if preferred == "systemd":
        return "systemd"
    if preferred == "cron":
        return "cron"
    # auto-detect
    if systemd_mod.is_systemd_user_available():
        return "systemd"
    return "cron"


@app.callback(invoke_without_command=True)
def install(
    ctx: typer.Context,
    *,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Per-queue claude_runner.toml."
    ),
    queue_dir: Path = typer.Option(
        Path.cwd,
        "--queue",
        help="Queue directory the supervisor should manage.",
        show_default=CWD_DEFAULT_LABEL,
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the y/N confirmation."),
) -> None:
    """Install the supervisor watchdog (systemd preferred, cron fallback).

    Auto-detects which init system to use based on
    ``[supervisor].preferred_init_system`` (default ``auto``). Shows
    the proposed change and asks for confirmation before writing.

    systemd: writes a ``--user`` unit that runs the supervisor for
    ``--queue`` and restarts it when it fails. A unit that is already
    running keeps its supervisor, so when the new unit would start it
    differently, such as for another queue, ``install`` says so and how
    to restart it. The queue's ``[watchdog]`` sets the unit's restart
    policy. With ``[supervisor].adopt_workers`` off, a stop drains, and
    ``[task_caps].max_duration_s_per_task`` sets how long it waits for
    in-flight tasks (0: until they finish). Re-run ``install`` after
    changing either.

    cron: adds a crontab line that runs ``watchdog tick`` every minute
    and registers ``--queue`` in ``~/.claude_task_runner/queues.json``,
    with ``--config`` if given, replacing any queue registered there:
    one supervisor runs per user, so the watchdog manages one queue, as
    the systemd unit runs one. A tick takes the queue's [watchdog]
    settings from that config, else from <queue>/claude_runner.toml, and
    starts the supervisor with the same file. A
    tick restarts that queue's supervisor when it is not running, even
    one stopped with ``supervisor stop`` or ``drain``, and backs off
    after repeated crashes. While another supervisor holds the per-user
    lock, such as the replaced queue's, a tick starts none, and
    ``install`` says how to hand over.
    """
    if ctx.invoked_subcommand is not None:
        return  # Subcommand handles itself.

    console = cli_console()
    # Before any plan is shown: a queue that is not there would be recreated,
    # by the unit's supervisor under systemd or by the next tick under cron.
    queue_path = require_queue_option(queue_dir, console)
    resolved_config = resolve_per_queue_config(config, queue_path)
    if resolved_config is not None:
        # Absolute, naming the file loaded below: the unit runs with
        # WorkingDirectory=<queue>, where a relative path names another.
        resolved_config = resolved_config.absolute()
    settings = load_settings_or_exit(resolved_config, console, lead="not installed")
    # The supervisor this installs would refuse to start, so say so now.
    resolution = resolve_accounts(settings)
    if resolution.broken:
        console.print(
            broken_accounts_message(
                resolution,
                refused="not installed",
                then="run install again",
                if_transient="but the supervisor would not start until it does",
            ),
            style="bold red",
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=config_error_exit_status(transient=resolution.only_transient))

    init_system = _detect_init_system(settings.supervisor.preferred_init_system)
    console.print(
        literal(
            styled("Detected init system:", "bold"),
            f" {init_system} (setting: {settings.supervisor.preferred_init_system})",
        )
    )

    if init_system == "systemd":
        # No watchdog registration here: systemd restarts the unit
        # itself, and nothing on this path runs `watchdog tick`.
        # Registering would only matter if a cron block were also
        # installed, and then the tick would restart a supervisor that
        # `Restart=on-failure` deliberately left stopped, outside the
        # unit's control.
        try:
            sd_plan = systemd_mod.build_install_plan(
                supervisor_command=_supervisor_command(queue_path, resolved_config),
                queue_dir=queue_path,
                # The queue's [watchdog] sets RestartSec, StartLimitBurst
                # and StartLimitIntervalSec.
                watchdog=settings.watchdog,
                # With adoption off, [task_caps].max_duration_s_per_task
                # sets TimeoutStopSec: how long a stop waits for the drain.
                task_caps=settings.task_caps,
                # ADR-0025: generate fast-stop wiring when adoption is on so
                # the unit's ExecStop / TimeoutStopSec match runtime behaviour.
                adopt_workers=settings.supervisor.adopt_workers,
            )
        except systemd_mod.UnitSettingError as exc:
            # Without markup, so the "[watchdog]" or "[task_caps]" in the
            # message is printed.
            console.print(
                f"systemd install failed: {exc}. Nothing was written.",
                style="bold red",
                markup=False,
                emoji=False,
                highlight=False,
                soft_wrap=True,
            )
            raise typer.Exit(code=2) from exc
        verb = "replace" if sd_plan.block_existed else "create"
        console.print(
            literal(
                "\n",
                styled(f"Will {verb} systemd user unit at:", "bold"),
                f"\n  {sd_plan.unit_path}\n",
            )
        )
        console.print("[bold]Unit text:[/]")
        for line in sd_plan.unit_text.splitlines():
            console.print(literal("  ", line))
        console.print(
            literal("\n", styled("Then run:", "bold"), f" {' '.join(sd_plan.enable_command)}\n")
        )
        # Asked only when the new unit would start the supervisor
        # differently, so an unchanged or policy-only install asks nothing.
        changed = systemd_mod.changed_start_directives(sd_plan.existing_text, sd_plan.unit_text)
        running = bool(changed) and systemd_mod.is_unit_active()
        if running:
            console.print(
                _running_unit_note(sd_plan.existing_text, changed, queue_path) + "\n",
                markup=False,
                emoji=False,
                highlight=False,
                soft_wrap=True,
            )
        if not yes and not Confirm.ask("Apply this change?", default=False):
            console.print("[yellow]Aborted.[/]")
            raise typer.Exit(code=1)
        try:
            systemd_mod.apply_plan(sd_plan)
        except systemd_mod.SystemdError as exc:
            console.print(literal(styled("systemd install failed:", "bold red"), " ", exc))
            raise typer.Exit(code=2) from exc
        if running:
            console.print(
                "[green]systemd unit installed.[/] Its running supervisor keeps the old "
                "command until the unit restarts (see above).",
                soft_wrap=True,
            )
        else:
            console.print("[green]systemd unit installed and started.[/]")
        return

    # cron path
    try:
        cron_plan = cron_install.build_install_plan(watchdog_path=_watchdog_script_path())
    except cron_install.CrontabError as exc:
        console.print(
            literal(
                styled("crontab install failed:", "bold red"), " ", exc, " Nothing was written."
            )
        )
        raise typer.Exit(code=2) from exc
    verb = "replace" if cron_plan.block_existed else "add"
    console.print(
        literal("\n", styled(f"Will {verb} the managed block in your crontab:", "bold"), "\n")
    )
    if cron_plan.diff_lines:
        for line in cron_plan.diff_lines:
            color = "green" if line.startswith("+") else "red"
            console.print(literal("  ", styled(line, color)))
    else:
        console.print("  [dim](no visible diff — block already up to date)[/]")
    # The crontab line runs `watchdog tick` with no --queue or --config: a
    # tick manages only the queue in this registry, with the config
    # recorded for it, else <queue>/claude_runner.toml.
    recorded_config = resolved_config if config is not None else None
    registry = registry_mod.queues_registry_path()
    console.print(
        literal("\n", styled(f"Will register this queue with the watchdog in {registry}:", "bold"))
    )
    console.print(literal("  ", queue_path))
    if recorded_config is not None:
        console.print(
            f"  with config {recorded_config}",
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )
    _show_replaced_queues(console, queue_path)
    if not yes and not Confirm.ask("\nApply this change?", default=False):
        console.print("[yellow]Aborted.[/]")
        raise typer.Exit(code=1)

    # Register before touching the crontab, so a failed registry write
    # leaves nothing changed. The other order could leave a cron line
    # whose ticks have no queue to manage.
    try:
        replaced = registry_mod.register_queue(queue_path, config=recorded_config)
    except OSError as exc:
        console.print(literal(styled("watchdog registration failed:", "bold red"), " ", exc))
        raise typer.Exit(code=2) from exc
    console.print(literal(f"Registered {queue_path} with the watchdog.", style="green"))

    backup = cron_install.backup_crontab(cron_plan.existing_text, clock=RealClock())
    console.print(literal(f"Backed up existing crontab to {backup}", style="dim"))
    try:
        cron_install.apply_plan(cron_plan)
    except cron_install.CrontabError as exc:
        console.print(literal(styled("crontab install failed:", "bold red"), " ", exc))
        raise typer.Exit(code=2) from exc
    console.print("[green]crontab updated.[/]")
    note = registry_mod.handover_note(queue_path, replaced)
    if note is not None:
        console.print(note, markup=False, emoji=False, highlight=False, soft_wrap=True)


def _show_replaced_queues(console: Console, queue: Path) -> None:
    """List the queues that registering ``queue`` replaces, before the y/N prompt.

    One supervisor runs per user, so the watchdog manages one queue, and
    registering one replaces whatever the registry lists now. Read
    without side effects: a corrupt registry is only reported here, and
    ``register_queue`` keeps a copy of it as ``queues.json.broken``.
    Paths are printed without Rich markup, so a ``[`` stays as typed."""
    try:
        current = registry_mod.read_registered_queues()
    except registry_mod.RegistryError as exc:
        console.print(
            f"It replaces the registry, which is unreadable ({exc}); "
            "a copy is kept as queues.json.broken.",
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )
        return
    replaced = [q for q in dict.fromkeys(current) if q != queue]
    if not replaced:
        return
    console.print("[bold]It replaces, since the watchdog manages one queue:[/]")
    for q in replaced:
        console.print(f"  {q}", markup=False, emoji=False, highlight=False, soft_wrap=True)


def _running_unit_note(existing_text: str | None, changed: list[str], queue: Path) -> str:
    """Say that the active unit keeps its supervisor on the old command.

    ``systemctl --user enable --now`` does not restart an active unit,
    and systemd applies ``changed`` only when it next starts the service.
    Switching queues, a drain first lets the old queue's in-flight tasks
    finish; the drained supervisor exits 0, which the unit does not
    restart, so it is started by hand."""
    what = ", ".join(changed)
    old = systemd_mod.unit_queue(existing_text) if existing_text is not None else None
    if old is not None and old != queue:
        return (
            f"The unit is running the supervisor for {old}. Installing does not restart it, "
            f"and systemd applies the new {what} only when the unit next starts, so that "
            "supervisor keeps running until then.\n"
            "To let its in-flight tasks finish, then switch, run:\n"
            f"  claude-task-runner supervisor drain --queue {old}\n"
            "  systemctl --user start claude-task-runner\n"
            "To switch at once, run:\n"
            "  systemctl --user restart claude-task-runner"
        )
    return (
        "The unit is running. Installing does not restart it, and systemd applies the new "
        f"{what} only when the unit next starts. To apply it now, run:\n"
        "  systemctl --user restart claude-task-runner"
    )


@app.command("uninstall")
def uninstall(
    *,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Per-queue claude_runner.toml."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the y/N confirmation."),
) -> None:
    """Remove the watchdog's systemd unit and/or cron block.

    Leaves ``~/.claude_task_runner/queues.json`` as it is. Once no cron
    block is installed, lists the queues it still holds with the
    ``watchdog unregister`` command for each. No tick reads the registry
    without the cron block, and a later cron ``install`` replaces it
    with its own queue.
    """
    console = cli_console()
    load_settings_or_exit(config, console)  # a config that does not load ends the command here

    # The unit file is looked for whichever init system [supervisor].preferred_init_system
    # names, since a unit installed under another setting would otherwise remain and keep
    # restarting the supervisor. Looking for either one is harmless when it is absent.
    console.print("[bold]Uninstalling watchdog:[/] both systemd and cron will be checked.")

    # systemd
    unit_path = systemd_mod.systemd_unit_path()
    if unit_path.exists():
        console.print(literal(styled("systemd unit:", "bold"), f" {unit_path} — will be removed"))
        if not yes and not Confirm.ask("Remove systemd unit?", default=False):
            console.print("[yellow]systemd uninstall skipped.[/]")
        else:
            try:
                removed = systemd_mod.uninstall()
            except systemd_mod.SystemdError as exc:
                console.print(
                    literal(styled("systemd uninstall failed:", "bold red"), " ", exc),
                    literal("Nothing was removed; fix that and run the uninstall again."),
                )
                raise typer.Exit(code=2) from exc
            if removed:
                console.print("[green]systemd unit removed.[/]")
    else:
        console.print("[dim]No systemd unit installed.[/]")

    # cron
    try:
        cron_plan = cron_install.build_uninstall_plan()
    except cron_install.CrontabError as exc:
        console.print(literal(f"No crontab access ({exc}); skipping cron.", style="dim"))
        return

    if not cron_plan.block_existed:
        console.print("[dim]No managed block in crontab; nothing to remove there.[/]")
        _report_registered_queues(console)
        return

    console.print("\n[bold]crontab change:[/]")
    for line in cron_plan.diff_lines:
        color = "green" if line.startswith("+") else "red"
        console.print(literal("  ", styled(line, color)))
    if not yes and not Confirm.ask("\nRemove the cron block?", default=False):
        console.print("[yellow]cron uninstall skipped.[/]")
        return

    backup = cron_install.backup_crontab(cron_plan.existing_text, clock=RealClock())
    console.print(literal(f"Backed up existing crontab to {backup}", style="dim"))
    try:
        cron_install.apply_plan(cron_plan)
    except cron_install.CrontabError as exc:
        console.print(literal(styled("cron uninstall failed:", "bold red"), " ", exc))
        raise typer.Exit(code=2) from exc
    console.print("[green]crontab block removed.[/]")
    _report_registered_queues(console)


def _report_registered_queues(console: Console) -> None:
    """List what ``queues.json`` still holds once no cron block is installed.

    ``uninstall`` leaves the registry alone. No tick reads it without the
    cron block, and a later cron ``install`` replaces it with its own
    queue, so this is for an operator who wants it gone now. Printed
    without Rich markup, so a ``[`` in a path stays as typed. A corrupt
    registry is reported and left as it is; the uninstall itself has
    already succeeded."""
    registry = registry_mod.queues_registry_path()
    try:
        queues = registry_mod.read_registered_queues()
    except registry_mod.RegistryError as exc:
        console.print(
            f"warning: {exc}; uninstall left it as it is.",
            style="yellow",
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )
        return
    if not queues:
        return
    count, them = ("1 queue", "it") if len(queues) == 1 else (f"{len(queues)} queues", "them")
    console.print(
        f"{registry} still lists {count}. No tick reads it without the cron block, and "
        f"a later cron install replaces the list with its own queue. To drop {them} now:",
        markup=False,
        emoji=False,
        highlight=False,
        soft_wrap=True,
    )
    for q in queues:
        console.print(
            f"  claude-task-runner watchdog unregister --queue {q}",
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )
