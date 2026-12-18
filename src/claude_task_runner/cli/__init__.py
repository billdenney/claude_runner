"""Top-level CLI entry point for ``claude-task-runner``."""

from __future__ import annotations

import os

import typer

from claude_task_runner.cli import (
    account_cmd,
    agent_cmd,
    agent_key_cmd,
    doctor_cmd,
    install_cmd,
    install_skills_cmd,
    queue_cmd,
    sidecar_cmd,
    supervisor_cmd,
    usage_cmd,
    watchdog_cmd,
    worktree_cmd,
)
from claude_task_runner.observability import LogFormat, configure_logging


def _early_configure_logging() -> None:
    """Configure logging before Typer parses args.

    Reads env-var overrides so operator-driven runs (one-off
    ``claude-task-runner doctor --check-api-usage``) can crank to
    DEBUG without editing the queue TOML. The defaults match the
    ``[logging]`` defaults in settings.toml so production behaviour
    is unchanged.

    Settings-driven configuration (per-queue ``[logging]`` block) is
    applied in commands that load settings — see e.g.
    :mod:`cli.supervisor_cmd`. The ``configure_logging`` call is
    idempotent so the later, fully-resolved call is a no-op when the
    env-var path already configured the same.
    """
    level = os.environ.get("CLAUDE_TASK_RUNNER_LOG_LEVEL", "INFO")
    fmt_raw = os.environ.get("CLAUDE_TASK_RUNNER_LOG_FORMAT", "text")
    fmt: LogFormat = fmt_raw if fmt_raw in ("text", "json") else "text"  # type: ignore[assignment]
    configure_logging(level=level, fmt=fmt)


_early_configure_logging()


app = typer.Typer(
    name="claude-task-runner",
    help="Window-aware task runner for Claude Code.",
    no_args_is_help=True,
    rich_markup_mode=None,
)
r"""The root command. ``rich_markup_mode=None`` prints help text as written.

Help text names config tables (``[queue]``, ``[[accounts]]``) and types
(``list[str]``). Typer's default, ``"rich"``, parses help as Rich console
markup, and Rich drops a lowercase ``[word]`` as a style tag:
``supervisor drain --help`` printed ``[task_caps].max_duration_s_per_task``
as ``.max_duration_s_per_task``. With ``None``, click prints help in its
plain format and re-wraps each paragraph, so a paragraph whose line breaks
matter (a list or a table) starts with a ``\b`` line. Typer applies the
root's mode to every subcommand. Each sub-app sets ``None`` too, because a
sub-app invoked on its own, as the unit tests do, uses its own.
``console.print`` markup is separate and unaffected.
``tests/unit/test_docs_cli_help.py`` gates all of this.
"""
# doctor, install, install-skills and usage register a callback, whose
# docstring is the group's --help text. They pass short_help=, the line the
# root listing prints, and not help=, which typer would print in place of
# the docstring. tests/unit/test_docs_cli_help.py checks both.
app.add_typer(usage_cmd.app, name="usage", short_help="Usage capture, parse, and drift check.")
app.add_typer(
    supervisor_cmd.app,
    name="supervisor",
    help="Start, stop, and inspect the supervisor.",
)
app.add_typer(
    account_cmd.app,
    name="account",
    help="List configured accounts; pause or resume their dispatch.",
)
app.add_typer(queue_cmd.app, name="queue", help="List and add tasks to a queue.")
app.add_typer(
    sidecar_cmd.app,
    name="sidecar",
    help="List, show, and answer sidecar requests.",
)
app.add_typer(
    install_cmd.app,
    name="install",
    short_help=(
        "Install the watchdog for one queue (systemd preferred, cron fallback). "
        "Installing it for another queue replaces the first."
    ),
)
app.add_typer(
    install_skills_cmd.app,
    name="install-skills",
    short_help="Install the task-runner skills into each account's Claude config directory.",
)
app.add_typer(
    watchdog_cmd.app,
    name="watchdog",
    help="Watchdog tick (the cron entry point) and queue registry.",
)
app.add_typer(
    doctor_cmd.app,
    name="doctor",
    short_help="Self-diagnostic battery (pass/warn/fail per check).",
)
app.add_typer(
    agent_cmd.app,
    name="agent",
    help="Run the worker agent of a host. It pulls tasks on leases.",
)
app.add_typer(
    agent_key_cmd.app,
    name="agent-key",
    help="Make the keys agents authenticate to the supervisor with.",
)
app.add_typer(
    worktree_cmd.app,
    name="worktree",
    help="Reclaim the git worktrees of completed, merged tasks.",
)


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
