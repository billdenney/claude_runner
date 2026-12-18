"""``claude-task-runner agent`` -- the worker agent of a host (ADR-0048).

* ``agent run --config FILE`` -- run the agent until it is stopped (SIGTERM or
  SIGINT): connect to the supervisor named in ``FILE``, settle the leases it holds,
  and run, renew, report and push the workers of the accounts it serves. Its workers
  are units of the worker user's own service manager, so stopping the agent leaves
  them running; the agent takes them back when it starts again.

Exit codes: 0 when stopped; 78 when the settings file or the key file cannot be used,
the journal directory is on a tmpfs, the worker user does not exist, or the host's
boot id cannot be read.
"""

from __future__ import annotations

import signal
import threading
from pathlib import Path
from types import FrameType

import typer

from claude_task_runner.agent.agent import Agent, AgentStartError, run_agent
from claude_task_runner.agent.client import AgentClient
from claude_task_runner.agent.config import AgentConfigError, load_agent_config
from claude_task_runner.agent.journal import Journal, JournalError, check_persistent
from claude_task_runner.agent.keys import AgentKeyError, read_key_file
from claude_task_runner.agent.units import WorkerUnits

app = typer.Typer(no_args_is_help=True, rich_markup_mode=None)

EX_CONFIG = 78


@app.command("run")
def run(
    config: Path = typer.Option(..., "--config", help="The agent's settings file (TOML)."),
) -> None:
    """Run the agent until it is stopped."""
    try:
        settings = load_agent_config(config)
        key = read_key_file(settings.key_file)
        check_persistent(settings.journal_dir)
        client = AgentClient(settings.host, settings.port, pins=settings.pins, key=key)
        agent = Agent(
            settings, client, WorkerUnits(settings.worker_user), Journal(settings.journal_dir)
        )
    except (AgentConfigError, AgentKeyError, JournalError, AgentStartError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(EX_CONFIG) from exc
    stop = threading.Event()

    def _on_signal(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    run_agent(agent, stop)
