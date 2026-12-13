"""Which claude_runner.toml a watchdog tick uses for a queue: the order of the choices."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from claude_task_runner.cli.watchdog_cmd import _queue_config
from claude_task_runner.cron.registry import Registry

EXPLICIT = Path("/somewhere/explicit.toml")
RECORDED = Path("/somewhere/recorded.toml")


def _queue_toml(queue: Path, kind: str) -> Path | None:
    """Put a ``claude_runner.toml`` in the queue as a file, a directory or a dangling symlink."""
    toml = queue / "claude_runner.toml"
    if kind == "file":
        toml.write_text("")
    elif kind == "directory":
        toml.mkdir()
    elif kind == "dangling symlink":
        toml.symlink_to(queue / "nowhere")
    return None if kind == "none" else toml


@pytest.mark.parametrize(
    ("explicit", "recorded", "kind"),
    list(
        itertools.product(
            (False, True), (False, True), ("none", "file", "directory", "dangling symlink")
        )
    ),
    ids=lambda v: v if isinstance(v, str) else str(int(v)),
)
def test_the_tick_config_wins_then_the_recorded_one_then_the_queues_own_file(
    tmp_path: Path, explicit: bool, recorded: bool, kind: str
) -> None:
    queue = tmp_path / "q"
    queue.mkdir()
    toml = _queue_toml(queue, kind)
    registry = Registry(queues=[queue], configs={queue: RECORDED} if recorded else {})
    chosen = _queue_config(EXPLICIT if explicit else None, registry, queue)
    if explicit:
        assert chosen == EXPLICIT
    elif recorded:
        assert chosen == RECORDED
    else:
        assert chosen == toml  # the queue's own file as supervisor start finds it, or None


def test_a_config_recorded_for_another_queue_is_not_this_ones(tmp_path: Path) -> None:
    queue, other = tmp_path / "q", tmp_path / "other"
    queue.mkdir()
    other.mkdir()
    registry = Registry(queues=[queue, other], configs={other: RECORDED})
    assert _queue_config(None, registry, queue) is None
