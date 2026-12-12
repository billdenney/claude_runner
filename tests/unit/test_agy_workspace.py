"""An agy task works in a clone its own user owns (ADR-0045 section 8)."""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_task_runner.backends.agy.workspace import workspace_problem

from ._git_world import isolate_git

ME = pwd.getpwuid(os.getuid()).pw_name


def _other_user(monkeypatch: pytest.MonkeyPatch, name: str = "agyuser") -> None:
    """Make ``name`` a user the host knows, with a uid that is not the test's."""
    real = pwd.getpwnam

    def getpwnam(user: str) -> object:
        if user == name:
            return SimpleNamespace(pw_uid=os.getuid() + 7)
        return real(user)

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)


def _git(work: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every git of these tests runs against a throwaway config: a developer's own
    (commit.gpgsign, a hooks path, a template directory) must not decide whether the set-up
    works."""
    isolate_git(tmp_path, monkeypatch)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


class TestAWorkspaceTheUserOwns:
    def test_a_plain_directory_it_owns_is_fine(self, work: Path) -> None:
        assert workspace_problem(work, ME) is None

    def test_a_clone_with_a_git_directory_of_its_own_is_fine(self, work: Path) -> None:
        _git(work, "init", "-q")
        assert (work / ".git").is_dir()
        assert workspace_problem(work, ME) is None


class TestRefusals:
    def test_no_linux_user(self, work: Path) -> None:
        assert "has no linux_user" in (workspace_problem(work, None) or "")
        assert "has no linux_user" in (workspace_problem(work, "") or "")

    def test_a_user_the_host_does_not_have(self, work: Path) -> None:
        assert "does not exist" in (workspace_problem(work, "no-such-user-zz9") or "")

    def test_a_workspace_that_is_not_there_says_who_makes_it(self, tmp_path: Path) -> None:
        got = workspace_problem(tmp_path / "gone", ME) or ""
        assert "does not exist" in got and "pre-dispatch hook" in got

    def test_a_file_or_a_symlink_is_not_a_workspace(self, work: Path, tmp_path: Path) -> None:
        plain = tmp_path / "file"
        plain.write_text("x")
        assert "not a plain directory" in (workspace_problem(plain, ME) or "")
        link = tmp_path / "link"
        link.symlink_to(work)
        assert "not a plain directory" in (workspace_problem(link, ME) or "")

    def test_a_directory_another_user_owns(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _other_user(monkeypatch)
        got = workspace_problem(work, "agyuser") or ""
        assert f"is owned by uid {os.getuid()}, not by agyuser (uid {os.getuid() + 7})" in got

    def test_a_linked_worktree_is_refused_by_its_git_file(self, work: Path, tmp_path: Path) -> None:
        main = tmp_path / "main"
        main.mkdir()
        _git(main, "init", "-q", "-b", "main")
        _git(
            main,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        )
        linked = tmp_path / "linked"
        _git(main, "worktree", "add", "-q", str(linked), "-b", "side")
        assert (linked / ".git").is_file()
        got = workspace_problem(linked, ME) or ""
        assert "is a file" in got and "linked worktree" in got and "docs/runbook.md" in got

    def test_a_git_symlink_is_refused(self, work: Path, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere.git"
        elsewhere.mkdir()
        (work / ".git").symlink_to(elsewhere)
        assert "is a symlink" in (workspace_problem(work, ME) or "")

    def test_a_git_directory_another_user_owns(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (work / ".git").mkdir()
        real = os.lstat

        def lstat(path: object, *a: object, **k: object) -> os.stat_result:
            info = real(path, *a, **k)  # type: ignore[arg-type]
            if str(path).endswith(".git"):
                fields = list(info)
                fields[4] = os.getuid() + 1  # st_uid
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(os, "lstat", lstat)
        assert ".git is owned by uid" in (workspace_problem(work, ME) or "").replace(
            str(work) + "/", ""
        )


def _linked_worktree(tmp_path: Path) -> Path:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(
        main,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@e",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    return linked


class TestTheRepositoryAWorkspaceIsInIsTheOneChecked:
    """A subdirectory of a working tree is as much a way into its repository as its root."""

    def test_a_subdirectory_of_a_linked_worktree_is_refused(self, tmp_path: Path) -> None:
        linked = _linked_worktree(tmp_path)
        sub = linked / "packages" / "app"
        sub.mkdir(parents=True)
        got = workspace_problem(sub, ME) or ""
        assert "is a file" in got and str(linked / ".git") in got

    def test_a_subdirectory_of_a_clone_the_user_owns_is_fine(self, work: Path) -> None:
        _git(work, "init", "-q")
        sub = work / "packages" / "app"
        sub.mkdir(parents=True)
        assert workspace_problem(sub, ME) is None

    def test_a_symlinked_parent_does_not_hide_the_repository(self, tmp_path: Path) -> None:
        linked = _linked_worktree(tmp_path)
        (linked / "packages").mkdir()
        shortcut = tmp_path / "shortcut"
        shortcut.symlink_to(linked)
        got = workspace_problem(shortcut / "packages", ME) or ""
        assert "is a file" in got

    def test_an_enclosing_git_directory_another_user_owns_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outer = tmp_path / "outer"
        (outer / ".git").mkdir(parents=True)
        inner = outer / "clone"
        inner.mkdir()
        real = os.lstat

        def lstat(path: object, *a: object, **k: object) -> os.stat_result:
            info = real(path, *a, **k)  # type: ignore[arg-type]
            if str(path) == str(outer / ".git"):
                fields = list(info)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(os, "lstat", lstat)
        assert "is owned by uid" in (workspace_problem(inner, ME) or "")

    def test_the_nearest_repository_decides(self, tmp_path: Path) -> None:
        """A clone of its own inside a directory that is a linked worktree is its own repository."""
        linked = _linked_worktree(tmp_path)
        clone = linked / "vendor" / "clone"
        clone.mkdir(parents=True)
        _git(clone, "init", "-q")
        assert workspace_problem(clone, ME) is None

    def test_no_repository_anywhere_above_is_fine(self, work: Path) -> None:
        assert workspace_problem(work, ME) is None
