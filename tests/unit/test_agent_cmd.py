"""``claude-task-runner agent run`` and the agent's run loop."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

import claude_task_runner.agent.agent as agent_mod
from claude_task_runner.agent.agent import run_agent
from claude_task_runner.agent.client import AgentLinkError
from claude_task_runner.agent.keys import new_key, write_key_file
from claude_task_runner.cli import app

from .test_agent_host import GOOD

runner = CliRunner()


def test_run_refuses_a_settings_file_that_does_not_load(tmp_path: Path) -> None:
    result = runner.invoke(app, ["agent", "run", "--config", str(tmp_path / "none.toml")])
    assert result.exit_code == 78
    assert "cannot read" in result.output


def test_run_refuses_a_key_file_others_can_read(tmp_path: Path) -> None:
    key_file = tmp_path / "agent.key"
    key = new_key()
    write_key_file(key_file, key)
    key_file.chmod(0o644)
    config = tmp_path / "agent.toml"
    config.write_text(GOOD.replace('"/etc/a/agent.key"', f'"{key_file}"'))
    result = runner.invoke(app, ["agent", "run", "--config", str(config)])
    assert result.exit_code == 78
    assert "chmod 600" in result.output
    assert key not in result.output


class _Agent:
    """Counts the loop's calls; the link is down after the first tick."""

    connected = True

    def __init__(self, stop: threading.Event) -> None:
        self.stop = stop
        self.ticks = 0
        self.polls = 0

    def free_slots(self) -> int:
        return 1

    def poll_once(self) -> bool:
        self.polls += 1
        return False

    def tick(self) -> None:
        self.ticks += 1
        if self.ticks == 2:
            raise AgentLinkError("down")
        if self.ticks >= 3:
            self.stop.set()


def test_the_run_loop_survives_an_unreachable_supervisor_and_stops_when_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = threading.Event()
    fake = _Agent(stop)
    monkeypatch.setattr(agent_mod, "TICK_S", 0.01)
    monkeypatch.setattr(agent_mod, "RETRY_S", 0.01)
    run_agent(fake, stop)  # type: ignore[arg-type]
    assert fake.ticks == 3
    assert fake.polls >= 1
