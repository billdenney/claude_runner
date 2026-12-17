"""``claude-task-runner agent-key new``: one key, its digest for ``[[agents]]``."""

from __future__ import annotations

import re
from pathlib import Path

from typer.testing import CliRunner

from claude_task_runner.agent.keys import key_digest, read_key_file
from claude_task_runner.cli import app

runner = CliRunner()


def test_new_prints_the_key_once_and_its_digest_entry() -> None:
    result = runner.invoke(app, ["agent-key", "new", "picasso"])
    assert result.exit_code == 0, result.output
    keys = re.findall(r"ctra1_[0-9a-f]{64}", result.output)
    assert len(keys) == 1
    assert f'key_sha256 = ["{key_digest(keys[0])}"]' in result.output
    assert 'name = "picasso"' in result.output


def test_new_with_a_key_file_writes_it_and_prints_only_the_digest(tmp_path: Path) -> None:
    path = tmp_path / "picasso.key"
    result = runner.invoke(app, ["agent-key", "new", "picasso", "--key-file", str(path)])
    assert result.exit_code == 0, result.output
    key = read_key_file(path)
    assert key not in result.output
    assert f'key_sha256 = ["{key_digest(key)}"]' in result.output


def test_new_never_replaces_a_key_file(tmp_path: Path) -> None:
    path = tmp_path / "picasso.key"
    path.write_text("old")
    result = runner.invoke(app, ["agent-key", "new", "picasso", "--key-file", str(path)])
    assert result.exit_code == 1
    assert "cannot write the key file" in result.output
    assert path.read_text() == "old"
    assert "ctra1_" not in result.output


def test_new_refuses_a_name_that_is_not_an_agent_name() -> None:
    result = runner.invoke(app, ["agent-key", "new", "-bad name"])
    assert result.exit_code == 2
    assert "ctra1_" not in result.output
