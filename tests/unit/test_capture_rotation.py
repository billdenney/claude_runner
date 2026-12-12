"""``usage.capture._rotate_captures``: keep the newest ``capture_rotation_count`` .cap files."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from claude_task_runner.usage.capture import _rotate_captures


def _seed(directory: Path, count: int) -> list[str]:
    """``count`` capture files whose names sort oldest first, plus a file that is not a capture."""
    names = [f"2026110{i // 10}T{i % 10:02d}0000Z.cap" for i in range(count)]
    for name in names:
        (directory / name).write_bytes(b"x")
    (directory / "notes.txt").write_text("keep me")
    return names


def _left(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.glob("*.cap"))


@pytest.mark.parametrize(
    ("count", "keep"),
    [(0, 5), (1, 5), (3, 5), (5, 5), (7, 10), (11, 20), (1, 200), (120, 200)],
)
def test_a_directory_within_the_limit_loses_nothing(tmp_path: Path, count: int, keep: int) -> None:
    """A negative excess used to slice from the end: 7 files with keep=10 lost the oldest 4,
    and the directory settled at about half the limit."""
    names = _seed(tmp_path, count)
    _rotate_captures(tmp_path, keep)
    assert _left(tmp_path) == sorted(names)
    assert (tmp_path / "notes.txt").read_text() == "keep me"


@pytest.mark.parametrize(
    ("count", "keep", "dropped"), [(6, 5, 1), (9, 5, 4), (12, 3, 9), (6, 1, 5)]
)
def test_the_oldest_files_beyond_the_limit_are_dropped(
    tmp_path: Path, count: int, keep: int, dropped: int
) -> None:
    names = _seed(tmp_path, count)
    _rotate_captures(tmp_path, keep)
    assert _left(tmp_path) == sorted(names)[dropped:]
    assert len(_left(tmp_path)) == keep
    assert (tmp_path / "notes.txt").exists()


def test_a_limit_of_zero_keeps_every_capture(tmp_path: Path) -> None:
    names = _seed(tmp_path, 4)
    _rotate_captures(tmp_path, 0)
    assert _left(tmp_path) == sorted(names)


def test_a_file_that_cannot_be_removed_does_not_stop_the_rotation(tmp_path: Path) -> None:
    names = _seed(tmp_path, 6)
    real_unlink = Path.unlink

    def refuse_the_first(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == sorted(names)[0]:
            raise PermissionError(13, "Permission denied", str(self))
        real_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(Path, "unlink", refuse_the_first):
        _rotate_captures(tmp_path, 3)
    assert _left(tmp_path) == sorted(names)[:1] + sorted(names)[3:]


def test_one_capture_added_per_round_never_loses_more_than_the_excess(tmp_path: Path) -> None:
    """The way the supervisor uses it: add one file, rotate, repeat. The count climbs to the
    limit and stays there; with the slice bug it fell back to half the limit every round."""
    counts = []
    for i in range(14):
        (tmp_path / f"20261101T{i:02d}0000Z.cap").write_bytes(b"x")
        _rotate_captures(tmp_path, 10)
        counts.append(len(_left(tmp_path)))
    assert counts == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10, 10, 10, 10]
