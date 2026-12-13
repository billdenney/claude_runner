"""path_stat: "nothing is there" is False/None, "cannot check" raises, on every Python."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from claude_task_runner import path_stat


@pytest.fixture
def world(tmp_path: Path) -> Path:
    (tmp_path / "dir").mkdir()
    (tmp_path / "file").write_text("x")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    return tmp_path


@pytest.fixture
def sealed(tmp_path: Path) -> Iterator[Path]:
    if os.geteuid() == 0:
        pytest.skip("root searches a directory of mode 000")
    directory = tmp_path / "sealed"
    (directory / "inner").mkdir(parents=True)
    directory.chmod(0)
    yield directory
    directory.chmod(0o755)


@pytest.mark.parametrize(
    ("name", "exists", "is_dir", "is_file"),
    [
        ("dir", True, True, False),
        ("file", True, False, True),
        ("missing", False, False, False),
        ("file/below-a-file", False, False, False),  # ENOTDIR
        ("dangling", False, False, False),
        ("loop", False, False, False),  # ELOOP
    ],
)
def test_what_is_there_and_what_is_not(
    world: Path, name: str, exists: bool, is_dir: bool, is_file: bool
) -> None:
    path = world / name
    assert (path_stat.exists(path), path_stat.is_dir(path), path_stat.is_file(path)) == (
        exists,
        is_dir,
        is_file,
    )


def test_stat_if_present_without_following_sees_the_dangling_link(world: Path) -> None:
    assert path_stat.stat_if_present(world / "dangling") is None
    found = path_stat.stat_if_present(world / "dangling", follow_symlinks=False)
    assert found is not None


@pytest.mark.parametrize("check", [path_stat.exists, path_stat.is_dir, path_stat.is_file])
def test_a_path_under_a_directory_that_cannot_be_searched_raises(
    sealed: Path, check: Callable[[Path], bool]
) -> None:
    with pytest.raises(PermissionError):
        check(sealed / "inner")
