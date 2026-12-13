"""What the skills tell an agent to run must do what the skill says.

Skill text is prose an agent follows literally, so a number or a command in it is
pinned here against the code it depends on.
"""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path

from typer.testing import CliRunner

from claude_task_runner.cli.sidecar_cmd import app
from claude_task_runner.config.loader import load_settings
from claude_task_runner.queue.store import queue_runtime_dir

from ._sidecar_files import make_request, write_request


def _skill_text(name: str) -> str:
    return (resources.files("claude_task_runner.skills") / name / "SKILL.md").read_text(
        encoding="utf-8"
    )


def _pattern_b() -> str:
    text = _skill_text("agent-bash-patterns")
    start = text.index("### Pattern B")
    return text[start : text.index("### Pattern C", start)]


def test_pattern_b_waits_less_than_the_kill_threshold_for_a_sleep_loop() -> None:
    """A poll that is silent as long as the reaper's threshold is killed as a stuck sleep
    loop, so Pattern B's ceiling plus the lag of the persisted heartbeat must stay under it."""
    section = _pattern_b()
    iterations = re.search(r"seq 1 (\d+)", section)
    pause = re.search(r"^\s*sleep (\d+)\s*$", section, re.MULTILINE)
    assert iterations is not None
    assert pause is not None
    ceiling_s = int(iterations.group(1)) * int(pause.group(1))
    caps = load_settings().task_caps
    assert ceiling_s + caps.heartbeat_persist_interval_s < caps.stuck_sleep_loop_kill_threshold_s


def _default_stated(text: str, setting: str) -> int:
    """The ``N s by default`` the skill gives right after ``setting``'s name."""
    found = re.search(rf"{setting}`?[^`\n\d]{{0,6}}\(?\s*(\d+) s\s+by default", text)
    assert found is not None, f"the skill does not state {setting}'s default"
    return int(found.group(1))


def test_pattern_b_names_the_two_settings_and_their_defaults() -> None:
    """The reasoning for Pattern B's ceiling cites the reaper's threshold and the heartbeat
    interval; the defaults it quotes are the ones the settings have."""
    text = _skill_text("agent-bash-patterns")
    caps = load_settings().task_caps
    assert _default_stated(text, "stuck_sleep_loop_kill_threshold_s") == (
        caps.stuck_sleep_loop_kill_threshold_s
    )
    assert (
        _default_stated(text, "heartbeat_persist_interval_s") == caps.heartbeat_persist_interval_s
    )


def test_a_notice_is_acknowledged_with_an_empty_answer_list(tmp_path: Path) -> None:
    """``runner-answer-sidecar`` tells the agent to acknowledge a request with no questions
    through ``sidecar answer --answers '[]'``: the request is open until then and not after."""
    assert "--answers '[]'" in _skill_text("runner-answer-sidecar")
    queue_dir = tmp_path / "q"
    queue_dir.mkdir()
    queue_runtime_dir(queue_dir)
    write_request(queue_dir, make_request("t1", question_ids=()))
    runner = CliRunner()

    def listing() -> dict[str, object]:
        result = runner.invoke(app, ["list", "--queue", str(queue_dir), "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)  # type: ignore[no-any-return]

    before = listing()
    assert (before["n_open"], before["n_outstanding_questions"]) == (1, 0)

    result = runner.invoke(app, ["answer", "t1", "1", "--queue", str(queue_dir), "--answers", "[]"])

    assert result.exit_code == 0, result.output
    after = listing()
    assert (after["n_open"], after["n_outstanding_questions"], after["sidecars"]) == (0, 0, [])


def test_the_usage_healthcheck_for_several_accounts_names_an_account() -> None:
    """``usage`` takes ``--account`` and the status skill's text must not say it may not."""
    text = _skill_text("runner-status")
    assert "once `usage` has `--account`" not in text
    assert "--account <name>" in text
