"""Worktree reclamation (ADR-0034) against a real fixture repository.

The contract: a task's worktree goes only when the task is ``completed``, its
branch is merged into ``origin/main`` (as seen after a fetch), and nothing
uncommitted would be lost. Every other case keeps the worktree -- and the
branch -- untouched. See ``_git_world.py`` for the repository layout.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pwd
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_args

import pydantic
import pytest

from claude_task_runner import as_user as as_user_mod
from claude_task_runner import path_stat
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings, WorktreeReclaimSettings
from claude_task_runner.queue.schema import Task, TaskStatus
from claude_task_runner.queue.store import (
    state_path_for,
    task_path_for,
    todo_dir,
    write_task_atomic,
)
from claude_task_runner.runner import git_as as git_as_mod
from claude_task_runner.worktree import reclaim as reclaim_mod
from claude_task_runner.worktree.reclaim import (
    CloneScope,
    KeepReason,
    Outcome,
    ReclaimError,
    ReclaimReport,
    ReclaimResult,
    reclaim_worktrees,
)

from . import _fake_sudo as fake_sudo
from ._fake_sudo import FakeSudo
from ._git_world import World, git, real

NON_COMPLETED_STATUSES = sorted(set(get_args(TaskStatus)) - {"completed"})
"""Every status the reclaim must never touch, enumerated from the schema so a
newly added status is covered (and kept) automatically."""

LOCK_REL = ".run/setup_worktree.lock"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World.create(tmp_path, monkeypatch)


def scope_for(world: World, owners: tuple[str, ...] | None = None) -> CloneScope:
    return world.clone_scope((OWNER,) if owners is None else owners)


def run(
    world: World,
    *,
    apply: bool = True,
    settings: WorktreeReclaimSettings | None = None,
    **kwargs: Any,
) -> ReclaimReport:
    kwargs.setdefault("clones", scope_for(world))
    return reclaim_worktrees(
        world.queue, settings or WorktreeReclaimSettings(), apply=apply, **kwargs
    )


def only_at(report: ReclaimReport, path: Path) -> ReclaimResult:
    [match] = [r for r in report.results if r.working_dir == str(path)]
    return match


def only(report: ReclaimReport, task_id: str) -> ReclaimResult:
    matches = [r for r in report.results if r.task_id == task_id]
    assert len(matches) == 1, report.results
    return matches[0]


def assert_untouched(world: World, task_id: str) -> None:
    wt = world.worktree(task_id)
    assert (wt / ".git").is_file(), f"{wt} was removed"
    assert real(wt) in world.registered_worktrees()
    assert world.branch_exists(f"claude/{task_id}")


def move_yaml(world: World, task_id: str, directory: str = "done", *, copy: bool = False) -> Path:
    """Move (or copy) a task's YAML out of ``todo/``, as a queue's own tooling does."""
    src = task_path_for(world.queue, task_id)
    dst = world.queue / directory / src.name
    dst.parent.mkdir(parents=True, exist_ok=True)
    if copy:
        shutil.copy2(src, dst)
    else:
        src.rename(dst)
    return dst


# ---------------------------------------------------------------------------
# reclaimed
# ---------------------------------------------------------------------------


class TestReclaimed:
    def test_completed_merged_clean_worktree_is_reclaimed(self, world: World) -> None:
        wt = world.add_task("t-merged")
        # The merge landed from the consolidator, so repo's own origin/main is
        # stale: only the reclaim's fetch can reveal that the branch is merged.
        assert not world.is_ancestor("claude/t-merged", "origin/main")

        report = run(world)

        result = only(report, "t-merged")
        assert result.outcome is Outcome.RECLAIMED
        assert result.reason is None
        assert result.forced is False
        assert result.discarded == ()
        assert result.branch_deleted is True
        assert result.branch == "claude/t-merged"
        assert not wt.exists()
        assert real(wt) not in world.registered_worktrees()
        assert not world.branch_exists("claude/t-merged")
        assert world.is_ancestor("origin/main", "origin/main")
        assert report.ok is True
        assert report.errors == ()
        assert report.counts() == {
            "seen": 1,
            "reclaimed": 1,
            "would_reclaim": 0,
            "kept": 0,
            "failed": 0,
            "branch_kept": 0,
            "kept_by_reason": {},
        }

    def test_task_that_committed_nothing_is_reclaimed(self, world: World) -> None:
        """A clean skip: the branch still points at its fork point on main."""
        wt = world.add_task("t-skip", commit=False, merge=False)
        result = only(run(world), "t-skip")
        assert result.outcome is Outcome.RECLAIMED
        assert not wt.exists()
        assert not world.branch_exists("claude/t-skip")

    def test_ignored_build_output_does_not_block(self, world: World) -> None:
        """git's own worktree removal treats ignored files as disposable."""
        wt = world.add_task("t-build")
        (wt / "src").mkdir()
        (wt / "src" / "model.o").write_bytes(b"\x7fELF")
        result = only(run(world), "t-build")
        assert result.outcome is Outcome.RECLAIMED
        assert result.forced is False
        assert not wt.exists()

    def test_deliverable_outside_the_worktree_is_irrelevant(self, world: World) -> None:
        report_path = world.queue / "reports" / "t-report.md"
        report_path.parent.mkdir()
        report_path.write_text("# done\n")
        wt = world.add_task("t-report", deliverable_paths=[report_path])
        result = only(run(world), "t-report")
        assert result.outcome is Outcome.RECLAIMED
        assert not wt.exists()
        assert report_path.exists()

    def test_dry_run_touches_nothing(self, world: World) -> None:
        world.add_task("t-dry")
        report = run(world, apply=False)
        result = only(report, "t-dry")
        assert result.outcome is Outcome.WOULD_RECLAIM
        assert result.branch_deleted is None
        assert report.applied is False
        assert_untouched(world, "t-dry")
        assert report.summary() == (
            "dry run: 1 worktree(s) seen; 1 reclaimable; kept 0 (status), 0 (unmerged), "
            "0 (uncommitted work), 0 (other); 0 failed"
        )


# ---------------------------------------------------------------------------
# the discardable-untracked allow-list
# ---------------------------------------------------------------------------


def _write_problems(wt: Path) -> None:
    problems = wt / "tests" / "testthat" / "_problems"
    problems.mkdir()
    (problems / "test-model-1.md").write_text("failure snapshot\n")


class TestAllowList:
    def test_allow_listed_untracked_paths_are_reclaimed_with_force(self, world: World) -> None:
        wt = world.add_task("t-problems")
        _write_problems(wt)
        result = only(run(world), "t-problems")
        assert result.outcome is Outcome.RECLAIMED
        assert result.forced is True
        assert result.discarded == ("tests/testthat/_problems/",)
        assert result.branch_deleted is True
        assert not wt.exists()

    def test_dry_run_reports_the_force(self, world: World) -> None:
        wt = world.add_task("t-problems")
        _write_problems(wt)
        result = only(run(world, apply=False), "t-problems")
        assert result.outcome is Outcome.WOULD_RECLAIM
        assert result.forced is True
        assert result.discarded == ("tests/testthat/_problems/",)
        assert_untouched(world, "t-problems")

    def test_untracked_file_outside_the_allow_list_keeps_it(self, world: World) -> None:
        wt = world.add_task("t-notes")
        (wt / "notes.txt").write_text("half-finished thought\n")
        result = only(run(world), "t-notes")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.DIRTY)
        assert result.detail == "uncommitted: ?? notes.txt"
        assert_untouched(world, "t-notes")

    def test_allow_listed_plus_other_untracked_keeps_it(self, world: World) -> None:
        wt = world.add_task("t-mixed")
        _write_problems(wt)
        (wt / "models" / "Draft_2024.R").write_text("draft\n")
        result = only(run(world), "t-mixed")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.DIRTY)
        assert result.detail == "uncommitted: ?? models/Draft_2024.R"
        assert (wt / "tests" / "testthat" / "_problems" / "test-model-1.md").exists()

    def test_modified_tracked_file_under_the_prefix_keeps_it(self, world: World) -> None:
        """The allow-list covers UNTRACKED paths only."""
        wt = world.add_task("t-tracked", extra_files=("tests/testthat/_problems/keep.md",))
        (wt / "tests" / "testthat" / "_problems" / "keep.md").write_text("edited\n")
        result = only(run(world), "t-tracked")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.DIRTY)
        assert result.detail == "uncommitted:  M tests/testthat/_problems/keep.md"

    def test_empty_allow_list_requires_a_clean_status(self, world: World) -> None:
        wt = world.add_task("t-strict")
        _write_problems(wt)
        settings = WorktreeReclaimSettings(discardable_untracked=[])
        result = only(run(world, settings=settings), "t-strict")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.DIRTY)
        assert result.detail == "uncommitted: ?? tests/testthat/_problems/"

    def test_wholly_untracked_parent_is_not_matched_by_a_deeper_entry(self, world: World) -> None:
        """git collapses an all-untracked tree to its top directory; that is
        not the allow-listed path, so the worktree is kept rather than guessed."""
        wt = world.add_task("t-deep")
        (wt / "build" / "cache").mkdir(parents=True)
        (wt / "build" / "cache" / "blob").write_text("x\n")
        settings = WorktreeReclaimSettings(discardable_untracked=["build/cache/"])
        result = only(run(world, settings=settings), "t-deep")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.DIRTY)
        assert result.detail == "uncommitted: ?? build/"

    def test_file_entry_matches_exactly(self, world: World) -> None:
        wt = world.add_task("t-file")
        (wt / "Rplots.pdf").write_text("%PDF\n")
        settings = WorktreeReclaimSettings(discardable_untracked=["Rplots.pdf"])
        result = only(run(world, settings=settings), "t-file")
        assert result.outcome is Outcome.RECLAIMED
        assert result.discarded == ("Rplots.pdf",)


# ---------------------------------------------------------------------------
# kept
# ---------------------------------------------------------------------------


class TestKept:
    def test_named_statuses_are_in_the_enumeration(self) -> None:
        assert {"awaiting_sidecar", "running", "failed", "deferred"} <= set(NON_COMPLETED_STATUSES)

    @pytest.mark.parametrize("status", NON_COMPLETED_STATUSES)
    def test_every_other_status_keeps_its_worktree(self, world: World, status: str) -> None:
        world.add_task("t-status", status=status)  # merged + clean: status alone fails
        result = only(run(world), "t-status")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.STATUS)
        assert result.detail == f"status={status}"
        assert_untouched(world, "t-status")

    def test_missing_state_file_keeps_it(self, world: World) -> None:
        world.add_task("t-nostate", status=None)
        result = only(run(world), "t-nostate")
        assert (result.reason, result.detail) == (KeepReason.STATUS, "no state file")
        assert_untouched(world, "t-nostate")

    def test_unreadable_state_file_keeps_it(self, world: World) -> None:
        world.add_task("t-corrupt")
        state_path_for(world.queue, "t-corrupt").write_text("status: [completed\n")
        result = only(run(world), "t-corrupt")
        assert result.reason is KeepReason.STATUS
        assert result.detail.startswith("state unreadable: ")
        assert_untouched(world, "t-corrupt")

    def test_pushed_but_unmerged_branch_is_kept(self, world: World) -> None:
        world.add_task("t-open", merge=False)
        result = only(run(world), "t-open")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.UNMERGED)
        assert result.detail == "claude/t-open is not an ancestor of origin/main"
        assert_untouched(world, "t-open")

    def test_commit_made_after_the_merge_is_kept(self, world: World) -> None:
        wt = world.add_task("t-followup")
        world.commit(wt, "models/followup.R")
        result = only(run(world), "t-followup")
        assert result.reason is KeepReason.UNMERGED
        assert_untouched(world, "t-followup")

    def test_merge_into_local_main_only_is_kept(self, world: World) -> None:
        world.add_task("t-local", merge=False)
        git(world.repo, "merge", "-q", "--no-ff", "-m", "local only", "claude/t-local")
        assert world.is_ancestor("claude/t-local", "main")
        result = only(run(world), "t-local")
        assert result.reason is KeepReason.UNMERGED
        assert_untouched(world, "t-local")

    def test_modified_tracked_file_is_kept(self, world: World) -> None:
        wt = world.add_task("t-edit")
        (wt / "models" / "t-edit.R").write_text("# edited, not committed\n")
        result = only(run(world), "t-edit")
        assert (result.reason, result.detail) == (
            KeepReason.DIRTY,
            "uncommitted:  M models/t-edit.R",
        )
        assert_untouched(world, "t-edit")

    def test_staged_change_is_kept(self, world: World) -> None:
        wt = world.add_task("t-staged")
        (wt / "models" / "Staged_2025.R").write_text("staged\n")
        git(wt, "add", "models/Staged_2025.R")
        result = only(run(world), "t-staged")
        assert (result.reason, result.detail) == (
            KeepReason.DIRTY,
            "uncommitted: A  models/Staged_2025.R",
        )
        assert_untouched(world, "t-staged")

    def test_many_dirty_entries_are_summarised(self, world: World) -> None:
        wt = world.add_task("t-busy")
        for name in ("a", "b", "c", "d", "e"):
            (wt / f"{name}.R").write_text("x\n")
        result = only(run(world), "t-busy")
        assert result.detail == "uncommitted: ?? a.R; ?? b.R; ?? c.R (+2 more)"

    def test_gitignored_deliverable_inside_the_worktree_is_kept(self, world: World) -> None:
        """Ignored files are normally disposable -- but not the task's output."""
        wt = world.add_task("t-deliv", deliverable_paths=[Path("out/summary.o")])
        (wt / "out").mkdir()
        (wt / "out" / "summary.o").write_text("the task's product\n")
        result = only(run(world), "t-deliv")
        assert (result.reason, result.detail) == (
            KeepReason.DIRTY,
            "declared deliverable out/summary.o is gitignored; removal would delete it",
        )
        assert_untouched(world, "t-deliv")

    def test_a_deliverable_directory_holding_ignored_files_is_kept(self, world: World) -> None:
        """The directory itself is not ignored (a pattern ignores ``*.o``), so asking git whether
        the declared path is ignored says no, and the worktree removal would delete its content."""
        wt = world.add_task("t-dir", deliverable_paths=[Path("out")])
        (wt / "out").mkdir()
        (wt / "out" / "summary.o").write_text("the task's product\n")
        result = only(run(world), "t-dir")
        assert (result.reason, result.detail) == (
            KeepReason.DIRTY,
            "declared deliverable out holds gitignored files (out/summary.o); "
            "removal would delete them",
        )
        assert_untouched(world, "t-dir")

    def test_a_deliverable_directory_names_only_a_few_of_its_ignored_files(
        self, world: World
    ) -> None:
        wt = world.add_task("t-many", deliverable_paths=[Path("out")])
        (wt / "out").mkdir()
        for name in ("a", "b", "c", "d", "e"):
            (wt / "out" / f"{name}.o").write_text("x\n")
        result = only(run(world), "t-many")
        assert result.detail == (
            "declared deliverable out holds gitignored files (out/a.o, out/b.o, out/c.o (+2 more)); "
            "removal would delete them"
        )

    def test_a_committed_deliverable_directory_is_fine(self, world: World) -> None:
        wt = world.add_task(
            "t-committed-dir", extra_files=("out/summary.md",), deliverable_paths=[Path("out")]
        )
        result = only(run(world), "t-committed-dir")
        assert result.outcome is Outcome.RECLAIMED
        assert not wt.exists()

    def test_a_deliverable_directory_is_looked_into_where_git_is_asked_for_a_literal_path(
        self, world: World
    ) -> None:
        """A directory named like a glob is that directory, not a pattern over its neighbours."""
        wt = world.add_task("t-literal", deliverable_paths=[Path("[ab]")])
        (wt / "[ab]").mkdir()
        (wt / "a").mkdir()
        (wt / "a" / "x.o").write_text("not the deliverable\n")
        result = only(run(world), "t-literal")
        assert result.outcome is Outcome.RECLAIMED, (result.reason, result.detail)

    def test_committed_deliverable_inside_the_worktree_is_fine(self, world: World) -> None:
        wt = world.add_task(
            "t-committed",
            extra_files=("out/summary.md",),
            deliverable_paths=[Path("out/summary.md")],
        )
        result = only(run(world), "t-committed")
        assert result.outcome is Outcome.RECLAIMED
        assert not wt.exists()

    def test_in_flight_task_is_kept(self, world: World) -> None:
        """The dispatcher writes completed before its post-dispatch hook runs."""
        world.add_task("t-hook")
        result = only(run(world, in_flight_task_ids={"t-hook"}), "t-hook")
        assert (result.reason, result.detail) == (
            KeepReason.IN_FLIGHT,
            "a dispatch thread still holds the task",
        )
        assert_untouched(world, "t-hook")

    def test_worktree_on_another_branch_is_kept(self, world: World) -> None:
        wt = world.add_task("t-switched")
        git(wt, "switch", "-q", "-c", "scratch")
        result = only(run(world), "t-switched")
        assert (result.reason, result.detail) == (
            KeepReason.BRANCH_MISMATCH,
            "branch scratch is checked out; expected claude/t-switched",
        )
        assert result.branch == "scratch"
        assert (wt / ".git").is_file()

    def test_detached_head_is_kept(self, world: World) -> None:
        wt = world.add_task("t-detached")
        git(wt, "switch", "-q", "--detach")
        result = only(run(world), "t-detached")
        assert (result.reason, result.detail) == (
            KeepReason.BRANCH_MISMATCH,
            "a detached HEAD is checked out; expected claude/t-detached",
        )
        assert (wt / ".git").is_file()

    def test_locked_worktree_is_kept(self, world: World) -> None:
        wt = world.add_task("t-locked")
        git(world.repo, "worktree", "lock", "--reason", "operator inspecting", str(wt))
        result = only(run(world), "t-locked")
        assert (result.reason, result.detail) == (
            KeepReason.LOCKED,
            "git worktree lock: operator inspecting",
        )
        assert_untouched(world, "t-locked")

    def test_main_worktree_is_never_removed(self, world: World) -> None:
        world.write_task("t-root", working_dir=world.repo)
        world.write_state("t-root", "completed")
        result = only(run(world), "t-root")
        assert result.reason is KeepReason.NOT_LINKED_WORKTREE
        assert (world.repo / ".git").is_dir()

    def test_gitfile_checkout_that_is_its_repos_main_worktree_is_kept(self, world: World) -> None:
        """``.git`` is a file here too, but it is no linked worktree."""
        solo = world.root / "solo"
        git(world.root, "init", "-q", "--separate-git-dir", str(world.root / "solo.git"), str(solo))
        assert (solo / ".git").is_file()
        world.write_task("t-solo", working_dir=solo)
        world.write_state("t-solo", "completed")
        result = only(run(world), "t-solo")
        assert result.reason is KeepReason.NOT_LINKED_WORKTREE
        assert result.detail == f"not a linked worktree of {real(world.root / 'solo.git')}"
        assert (solo / ".git").is_file()

    def test_working_dir_shared_by_two_tasks_is_kept(self, world: World) -> None:
        wt = world.add_task("t-a")
        world.write_task("t-b", working_dir=wt)
        world.write_state("t-b", "completed")
        report = run(world)
        for task_id in ("t-a", "t-b"):
            result = only(report, task_id)
            assert (result.reason, result.detail) == (
                KeepReason.SHARED_WORKING_DIR,
                "working_dir is named by 2 tasks: t-a, t-b",
            )
        assert_untouched(world, "t-a")


# ---------------------------------------------------------------------------
# failures
# ---------------------------------------------------------------------------


def _fail_git(
    monkeypatch: pytest.MonkeyPatch, prefix: list[str], stderr: str = "fatal: simulated"
) -> None:
    real_git = reclaim_mod._git

    def fake(
        args: list[str], *, cwd: Path, timeout_s: float, user: str | None = None
    ) -> reclaim_mod._GitResult:
        if args[: len(prefix)] == prefix:
            return reclaim_mod._GitResult(128, "", stderr)
        return real_git(args, cwd=cwd, timeout_s=timeout_s, user=user)

    monkeypatch.setattr(reclaim_mod, "_git", fake)


class TestFailures:
    def test_fetch_failure_keeps_everything_and_is_an_error(self, world: World) -> None:
        world.add_task("t-offline")
        git(world.repo, "remote", "set-url", "origin", str(world.root / "missing.git"))
        report = run(world)
        result = only(report, "t-offline")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.FETCH_FAILED)
        assert len(report.errors) == 1
        assert report.errors[0].startswith(f"git fetch origin main in {real(world.repo)}: ")
        assert result.detail == report.errors[0]
        assert report.ok is False
        assert_untouched(world, "t-offline")

    def test_failed_removal_is_reported_and_keeps_the_branch(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-stuck")
        _fail_git(monkeypatch, ["worktree", "remove"], "fatal: simulated removal failure")
        report = run(world)
        result = only(report, "t-stuck")
        assert result.outcome is Outcome.FAILED
        assert result.detail == "git worktree remove: fatal: simulated removal failure"
        assert result.branch_deleted is None
        assert report.ok is False
        assert_untouched(world, "t-stuck")

    def test_status_probe_failure_is_a_git_error(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-probe")
        _fail_git(monkeypatch, ["--no-optional-locks", "status"])
        result = only(run(world), "t-probe")
        assert (result.reason, result.detail) == (
            KeepReason.GIT_ERROR,
            "git status: fatal: simulated",
        )
        assert result.is_error is True
        assert_untouched(world, "t-probe")

    def test_merge_base_error_is_a_git_error(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-mb")
        _fail_git(monkeypatch, ["merge-base"])
        result = only(run(world), "t-mb")
        assert (result.reason, result.detail) == (
            KeepReason.GIT_ERROR,
            "git merge-base: fatal: simulated",
        )

    def test_git_branch_d_refusal_keeps_the_branch(self, world: World) -> None:
        """``git branch -d`` checks the branch's upstream, not origin/main. An
        upstream that lacks the commits makes git refuse -- and the refusal is
        honoured, never overridden with ``-D``."""
        wt = world.add_task("t-upstream")
        seed = git(world.repo, "rev-list", "--max-parents=0", "HEAD")
        git(world.repo, "push", "-q", "origin", f"{seed}:refs/heads/stale")
        git(world.repo, "branch", "-q", "--set-upstream-to=origin/stale", "claude/t-upstream")

        report = run(world)

        result = only(report, "t-upstream")
        assert result.outcome is Outcome.RECLAIMED
        assert result.branch_deleted is False
        assert result.detail.startswith("git branch -d kept the branch: ")
        assert "not fully merged" in result.detail
        assert not wt.exists()
        assert world.branch_exists("claude/t-upstream")
        assert report.ok is True
        assert report.counts()["branch_kept"] == 1
        assert report.summary().endswith("; 1 branch(es) kept by git branch -d")

    def test_missing_git_binary_is_reported_not_raised(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-nogit")
        monkeypatch.setenv("PATH", str(world.root / "empty-bin"))
        result = only(run(world), "t-nogit")
        assert result.reason is KeepReason.GIT_ERROR
        assert result.detail.startswith("git rev-parse: cannot run git: ")

    def test_git_timeout_is_reported_not_raised(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-slow")

        def timeout(*args: Any, **kwargs: Any) -> None:
            raise reclaim_mod.subprocess.TimeoutExpired(cmd="git", timeout=0.5)

        monkeypatch.setattr(reclaim_mod.subprocess, "run", timeout)
        settings = WorktreeReclaimSettings(git_timeout_s=0.5)
        result = only(run(world, settings=settings), "t-slow")
        assert result.reason is KeepReason.GIT_ERROR
        assert result.detail == (
            "git rev-parse: git rev-parse --path-format=absolute --git-common-dir "
            "timed out after 0.5s"
        )


# ---------------------------------------------------------------------------
# limit and locking
# ---------------------------------------------------------------------------


class TestWhatTheSupervisorCannotLookAt:
    """A directory the supervisor cannot search must not end the pass over every other task."""

    @pytest.fixture
    def locked(self, world: World) -> Iterator[Path]:
        if os.geteuid() == 0:
            pytest.skip("root can search a directory of mode 000")
        directory = world.root / "locked"
        (directory / "wt").mkdir(parents=True)
        yield directory
        directory.chmod(0o755)

    def test_one_unsearchable_working_dir_is_kept_with_its_reason_and_the_rest_go_on(
        self, world: World, locked: Path
    ) -> None:
        world.write_task("t-locked", working_dir=locked / "wt")
        world.write_state("t-locked", "completed")
        good = world.add_task("t-good")
        locked.chmod(0)

        report = run(world)

        result = only(report, "t-locked")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.GIT_ERROR)
        assert result.detail.startswith("cannot look for .git: [Errno 13] Permission denied")
        assert only(report, "t-good").outcome is Outcome.RECLAIMED
        assert not good.exists()
        assert report.errors == ()
        assert not report.ok, "a task the supervisor could not look at is an error, not a skip"

    @staticmethod
    @contextlib.contextmanager
    def _unsearchable(method: str, path: Path, *, after: int = 0) -> Iterator[None]:
        """Within the block ``path_stat.<method>`` raises as an unsearchable directory does, for
        ``path`` only, from its ``after + 1``-th call on."""
        real = getattr(path_stat, method)
        calls = {"n": 0}

        def patched(target: Path) -> bool:
            if target == path:
                calls["n"] += 1
                if calls["n"] > after:
                    raise PermissionError(13, "Permission denied", str(target))
            return bool(real(target))

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(path_stat, method, patched)
            yield

    def test_the_screen_keeps_a_task_whose_dot_git_cannot_be_looked_at(self, world: World) -> None:
        """The pass found a ``.git``; asking whether it is a file, to tell a linked worktree
        from a main one, is the check that raises."""
        bad = world.add_task("t-screen")
        good = world.add_task("t-fine")
        with self._unsearchable("is_file", bad / ".git"):
            report = run(world)

        result = only(report, "t-screen")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.GIT_ERROR)
        assert result.detail.startswith("cannot look for .git: [Errno 13] Permission denied")
        assert only(report, "t-fine").outcome is Outcome.RECLAIMED
        assert not good.exists()
        assert_untouched(world, "t-screen")

    def test_the_cleanliness_check_keeps_a_task_whose_deliverable_cannot_be_looked_at(
        self, world: World
    ) -> None:
        bad = world.add_task("t-deliverable", deliverable_paths=[Path("out")])
        good = world.add_task("t-fine")
        with self._unsearchable("exists", bad / "out"):
            report = run(world)

        result = only(report, "t-deliverable")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.GIT_ERROR)
        assert result.detail.startswith("cannot look for out: [Errno 13] Permission denied")
        assert only(report, "t-fine").outcome is Outcome.RECLAIMED
        assert not good.exists()
        assert_untouched(world, "t-deliverable")

    def test_the_removal_keeps_a_task_whose_dot_git_cannot_be_looked_at_by_then(
        self, world: World
    ) -> None:
        """Under the lock, just before removing, ``.git`` is looked at again; the screen found it
        fine, and then the directory became unsearchable."""
        bad = world.add_task("t-late")
        good = world.add_task("t-fine")
        with self._unsearchable("is_file", bad / ".git", after=1):
            report = run(world)

        result = only(report, "t-late")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.GIT_ERROR)
        assert result.detail.startswith("cannot look for .git: [Errno 13] Permission denied")
        assert only(report, "t-fine").outcome is Outcome.RECLAIMED
        assert not good.exists()
        assert_untouched(world, "t-late")

    def test_a_dry_run_makes_no_directory_in_a_queue_that_has_no_runtime_directory(
        self, world: World
    ) -> None:
        """Looking at a queue is not a write to it: the state of a task is read where it would be,
        and a queue on a read-only file system can be reported on."""
        wt = world.add_task("t-unstated", status=None)
        runtime = world.queue / ".claude_task_runner"
        shutil.rmtree(runtime, ignore_errors=True)
        assert (wt / ".git").is_file()

        report = run(world, apply=False)

        result = only(report, "t-unstated")
        assert (result.reason, result.detail) == (KeepReason.STATUS, "no state file")
        assert not runtime.exists()

    def test_the_status_of_a_task_with_no_state_file_creates_nothing(self, tmp_path: Path) -> None:
        queue = tmp_path / "q"
        (queue / "todo").mkdir(parents=True)
        assert reclaim_mod._task_status(queue, "x") == (None, "no state file")
        assert sorted(p.name for p in queue.iterdir()) == ["todo"]


class TestLimit:
    def test_limit_caps_removals_and_defers_the_rest(self, world: World) -> None:
        for n in range(3):
            world.add_task(f"t-{n}")
        report = run(world, limit=2)
        assert [(r.task_id, r.outcome, r.reason) for r in report.results] == [
            ("t-0", Outcome.RECLAIMED, None),
            ("t-1", Outcome.RECLAIMED, None),
            ("t-2", Outcome.KEPT, KeepReason.LIMIT),
        ]
        assert only(report, "t-2").detail == "this pass already reached its limit of 2"
        assert report.ok is True
        assert_untouched(world, "t-2")

    def test_unmerged_worktrees_do_not_count_against_the_limit(self, world: World) -> None:
        world.add_task("t-0", merge=False)
        world.add_task("t-1")
        report = run(world, limit=1)
        assert [(r.task_id, r.outcome) for r in report.results] == [
            ("t-0", Outcome.KEPT),
            ("t-1", Outcome.RECLAIMED),
        ]

    def test_limit_must_be_positive(self, world: World) -> None:
        with pytest.raises(ReclaimError, match="limit must be at least 1, got 0"):
            run(world, limit=0)


@contextlib.contextmanager
def hold_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


def _intercept_removal_lock(monkeypatch: pytest.MonkeyPatch, action: Any, *, nth: int = 2) -> None:
    """Run ``action`` inside the lock taken for the removal (the second one by
    default: the first guards the fetch, which a clone has none of)."""
    real_lock = reclaim_mod._hook_lock
    calls = {"n": 0}

    @contextlib.contextmanager
    def intercepting(path: Path | None, timeout_s: float) -> Iterator[None]:
        calls["n"] += 1
        with real_lock(path, timeout_s):
            if calls["n"] == nth:
                action()
            yield

    monkeypatch.setattr(reclaim_mod, "_hook_lock", intercepting)


class TestLocking:
    def test_busy_hook_lock_keeps_the_worktree(self, world: World) -> None:
        world.add_task("t-busy")
        settings = WorktreeReclaimSettings(lock_file=LOCK_REL, lock_timeout_s=0.3)
        with hold_lock(world.queue / LOCK_REL):
            report = run(world, settings=settings)
        result = only(report, "t-busy")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.LOCK_BUSY)
        assert result.detail == f"{world.queue / LOCK_REL} still held after 0.3s"
        assert report.ok is True, "a busy lock is retried next pass, not an error"
        assert_untouched(world, "t-busy")

    def test_removal_waits_for_the_hook_lock(self, world: World) -> None:
        wt = world.add_task("t-wait")
        lock = world.root / "locks" / "hook.lock"  # absolute lock_file
        settings = WorktreeReclaimSettings(lock_file=str(lock), lock_timeout_s=30)
        held = threading.Event()
        seen: dict[str, bool] = {}

        def hook() -> None:
            with hold_lock(lock):
                held.set()
                time.sleep(0.5)
                seen["worktree_while_held"] = wt.exists()

        thread = threading.Thread(target=hook)
        thread.start()
        assert held.wait(5)
        report = run(world, settings=settings)
        thread.join(5)

        assert seen == {"worktree_while_held": True}
        assert only(report, "t-wait").outcome is Outcome.RECLAIMED
        assert not wt.exists()

    def test_status_is_rechecked_before_removal(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-flip")
        _intercept_removal_lock(monkeypatch, lambda: world.write_state("t-flip", "pending"))
        result = only(run(world), "t-flip")
        assert (result.reason, result.detail) == (
            KeepReason.STATUS,
            "status changed to pending before removal",
        )
        assert_untouched(world, "t-flip")

    def test_work_that_appears_before_removal_is_not_forced_away(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first check saw only discardable paths (so --force was due);
        the re-check under the lock must see the new file and back off."""
        wt = world.add_task("t-late")
        _write_problems(wt)
        _intercept_removal_lock(monkeypatch, lambda: (wt / "late.R").write_text("new work\n"))
        result = only(run(world), "t-late")
        assert (result.reason, result.detail) == (KeepReason.DIRTY, "uncommitted: ?? late.R")
        assert (wt / "late.R").exists()
        assert_untouched(world, "t-late")

    def test_worktree_removed_concurrently_is_reported_gone(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wt = world.add_task("t-gone")
        _intercept_removal_lock(monkeypatch, lambda: git(world.repo, "worktree", "remove", str(wt)))
        result = only(run(world), "t-gone")
        assert (result.reason, result.detail) == (
            KeepReason.GONE,
            "the worktree disappeared before removal",
        )
        assert result.is_error is False


# ---------------------------------------------------------------------------
# queue discovery
# ---------------------------------------------------------------------------


class TestQueueDiscovery:
    def test_directory_without_todo_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ReclaimError, match="has no todo/ subdirectory"):
            reclaim_worktrees(tmp_path, WorktreeReclaimSettings(), apply=False)

    def test_tasks_without_a_checkout_are_not_listed(self, world: World) -> None:
        world.write_task("t-none", working_dir=None)
        world.write_task("t-never", working_dir=world.worktree("t-never"))
        world.write_task("t-relative", working_dir=Path("relative/dir"))
        report = run(world)
        assert report.results == ()
        assert report.tasks_scanned == 3
        assert report.summary() == (
            "applied: 0 worktree(s) seen; 0 reclaimed; kept 0 (status), 0 (unmerged), "
            "0 (uncommitted work), 0 (other); 0 failed"
        )

    def test_unparseable_task_yaml_is_reported(self, world: World) -> None:
        (todo_dir(world.queue) / "broken.yaml").write_text("id: [\n")
        world.add_task("t-ok")
        report = run(world)
        assert report.unparseable_tasks == ("broken",)
        assert report.tasks_scanned == 2
        assert only(report, "t-ok").outcome is Outcome.RECLAIMED
        assert report.ok is True

    def test_one_fetch_per_repository(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        for n in range(3):
            world.add_task(f"t-{n}")
        real_git = reclaim_mod._git
        fetches: list[list[str]] = []

        def counting(
            args: list[str], *, cwd: Path, timeout_s: float, user: str | None = None
        ) -> reclaim_mod._GitResult:
            if args[0] == "fetch":
                fetches.append(args)
            return real_git(args, cwd=cwd, timeout_s=timeout_s, user=user)

        monkeypatch.setattr(reclaim_mod, "_git", counting)
        report = run(world)
        assert fetches == [
            ["fetch", "--quiet", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"]
        ]
        assert report.counts()["reclaimed"] == 3

    def test_no_candidates_means_no_fetch(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-running", status="running")
        _fail_git(monkeypatch, ["fetch"])
        report = run(world)
        assert report.errors == ()
        assert only(report, "t-running").reason is KeepReason.STATUS

    def test_worktree_name_placeholder(self, world: World) -> None:
        """A queue whose worktree directory, not task id, names the branch."""
        wt = world.root / "elsewhere" / "wt-7"
        git(world.repo, "worktree", "add", "-q", "-b", "task/wt-7", str(wt), "origin/main")
        world.write_task("t-7", working_dir=wt)
        world.write_state("t-7", "completed")
        settings = WorktreeReclaimSettings(branch_template="task/{worktree_name}")
        result = only(run(world, settings=settings), "t-7")
        assert result.outcome is Outcome.RECLAIMED
        assert result.branch == "task/wt-7"
        assert not wt.exists()
        assert not world.branch_exists("task/wt-7")


class TestTaskDirs:
    """``task_dirs``: task YAMLs a queue moved out of ``todo/`` (2026-09-30)."""

    def test_task_moved_to_done_is_reclaimed(self, world: World) -> None:
        wt = world.add_task("t-done")
        move_yaml(world, "t-done")
        report = run(world)
        result = only(report, "t-done")
        assert result.outcome is Outcome.RECLAIMED
        assert result.branch_deleted is True
        assert not wt.exists()
        assert not world.branch_exists("claude/t-done")
        assert report.tasks_scanned == 1

    @pytest.mark.parametrize("status", NON_COMPLETED_STATUSES)
    def test_done_location_is_not_evidence_of_completion(self, world: World, status: str) -> None:
        world.add_task("t-done", status=status)
        move_yaml(world, "t-done")
        result = only(run(world), "t-done")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.STATUS)
        assert result.detail == f"status={status}"
        assert_untouched(world, "t-done")

    def test_unmerged_task_in_done_is_kept(self, world: World) -> None:
        world.add_task("t-done", merge=False)
        move_yaml(world, "t-done")
        result = only(run(world), "t-done")
        assert (result.outcome, result.reason) == (Outcome.KEPT, KeepReason.UNMERGED)
        assert_untouched(world, "t-done")

    def test_task_in_todo_and_done_is_considered_once(self, world: World) -> None:
        """Counting both copies would call the worktree shared and keep it forever."""
        wt = world.add_task("t-both")
        move_yaml(world, "t-both", copy=True)
        report = run(world)
        result = only(report, "t-both")
        assert result.outcome is Outcome.RECLAIMED
        assert report.tasks_scanned == 2
        assert not wt.exists()

    def test_first_listed_directory_wins(self, world: World) -> None:
        wt = world.add_task("t-both")
        stale = Task(id="t-both", title="t-both", prompt="extract", working_dir=None)
        (world.queue / "done").mkdir()
        write_task_atomic(stale, world.queue / "done" / "t-both.yaml")

        assert only(run(world, apply=False), "t-both").outcome is Outcome.WOULD_RECLAIM
        done_first = WorktreeReclaimSettings(task_dirs=["done", "todo"])
        report = run(world, apply=False, settings=done_first)
        assert report.results == ()
        assert report.tasks_scanned == 2
        assert wt.exists()

    def test_working_dir_shared_across_directories_is_kept(self, world: World) -> None:
        wt = world.add_task("t-a")
        world.write_task("t-b", working_dir=wt)
        world.write_state("t-b", "completed")
        move_yaml(world, "t-b")
        report = run(world)
        for task_id in ("t-a", "t-b"):
            result = only(report, task_id)
            assert (result.reason, result.detail) == (
                KeepReason.SHARED_WORKING_DIR,
                "working_dir is named by 2 tasks: t-a, t-b",
            )
        assert_untouched(world, "t-a")

    def test_todo_only_ignores_done(self, world: World) -> None:
        world.add_task("t-done")
        move_yaml(world, "t-done")
        report = run(world, settings=WorktreeReclaimSettings(task_dirs=["todo"]))
        assert report.results == ()
        assert report.tasks_scanned == 0
        assert_untouched(world, "t-done")

    def test_missing_done_directory_is_skipped_not_created(self, world: World) -> None:
        wt = world.add_task("t-todo")
        report = run(world)
        assert only(report, "t-todo").outcome is Outcome.RECLAIMED
        assert report.tasks_scanned == 1
        assert not wt.exists()
        assert not (world.queue / "done").exists()

    def test_nested_directory(self, world: World) -> None:
        wt = world.add_task("t-arch")
        move_yaml(world, "t-arch", "archive/2026")
        settings = WorktreeReclaimSettings(task_dirs=["todo", "archive/2026"])
        assert only(run(world, settings=settings), "t-arch").outcome is Outcome.RECLAIMED
        assert not wt.exists()

    def test_unparseable_yaml_outside_todo_names_its_directory(self, world: World) -> None:
        (todo_dir(world.queue) / "broken.yaml").write_text("id: [\n")
        (world.queue / "done").mkdir()
        (world.queue / "done" / "torn.yaml").write_text("id: [\n")
        world.add_task("t-ok")
        move_yaml(world, "t-ok")
        report = run(world)
        assert report.unparseable_tasks == ("broken", "done/torn")
        assert report.tasks_scanned == 3
        assert only(report, "t-ok").outcome is Outcome.RECLAIMED
        assert report.ok is True


class TestReportShape:
    def test_to_json(self, world: World) -> None:
        wt = world.add_task("t-json")
        _write_problems(wt)
        world.add_task("t-open", merge=False)
        payload = run(world, apply=False).to_json()
        assert payload["ok"] is True
        assert payload["applied"] is False
        assert payload["remote"] == "origin"
        assert payload["parent_branch"] == "main"
        assert payload["tasks_scanned"] == 2
        assert payload["counts"] == {
            "seen": 2,
            "reclaimed": 0,
            "would_reclaim": 1,
            "kept": 1,
            "failed": 0,
            "branch_kept": 0,
            "kept_by_reason": {"unmerged": 1},
        }
        assert payload["results"] == [
            {
                "task_id": "t-json",
                "working_dir": str(wt),
                "kind": "worktree",
                "branch": "claude/t-json",
                "outcome": "would_reclaim",
                "reason": None,
                "detail": "",
                "forced": True,
                "discarded": ["tests/testthat/_problems/"],
                "branch_deleted": None,
            },
            {
                "task_id": "t-open",
                "working_dir": str(world.worktree("t-open")),
                "kind": "worktree",
                "branch": "claude/t-open",
                "outcome": "kept",
                "reason": "unmerged",
                "detail": "claude/t-open is not an ancestor of origin/main",
                "forced": False,
                "discarded": [],
                "branch_deleted": None,
            },
        ]

    def test_summary_counts_every_reason_class(self) -> None:
        def result(outcome: Outcome, reason: KeepReason | None = None) -> ReclaimResult:
            return ReclaimResult(task_id="t", working_dir="/w", outcome=outcome, reason=reason)

        report = ReclaimReport(
            applied=True,
            remote="origin",
            parent_branch="main",
            tasks_scanned=9,
            results=(
                result(Outcome.RECLAIMED),
                result(Outcome.KEPT, KeepReason.STATUS),
                result(Outcome.KEPT, KeepReason.STATUS),
                result(Outcome.KEPT, KeepReason.UNMERGED),
                result(Outcome.KEPT, KeepReason.DIRTY),
                result(Outcome.KEPT, KeepReason.LOCKED),
                result(Outcome.KEPT, KeepReason.LIMIT),
                result(Outcome.FAILED),
            ),
        )
        assert report.summary() == (
            "applied: 8 worktree(s) seen; 1 reclaimed; kept 2 (status), 1 (unmerged), "
            "1 (uncommitted work), 2 (other); 1 failed"
        )
        assert report.ok is False


class TestEdgeCases:
    def test_bare_repository_with_linked_worktrees(self, world: World) -> None:
        """Repo-level commands run in the bare dir when there is no main checkout."""
        bare = world.root / "bare.git"
        git(world.root, "clone", "-q", "--bare", str(world.origin), str(bare))
        # A bare clone maps remote heads onto local heads; give it the usual
        # remote-tracking layout so origin/main exists, as in a hook setup.
        git(bare, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        git(bare, "fetch", "-q", "origin")
        wt = world.root / "bare-worktrees" / "t-bare"
        git(bare, "worktree", "add", "-q", "-b", "claude/t-bare", str(wt), "origin/main")
        world.commit(wt, "models/t-bare.R")
        git(wt, "push", "-q", "origin", "claude/t-bare")
        world.consolidate("t-bare")
        world.write_task("t-bare", working_dir=wt)
        world.write_state("t-bare", "completed")

        result = only(run(world), "t-bare")

        assert result.outcome is Outcome.RECLAIMED
        assert result.branch_deleted is True
        assert not wt.exists()
        assert git(bare, "branch", "--list", "claude/t-bare") == ""

    def test_real_rename_is_dirty(self, world: World) -> None:
        wt = world.add_task("t-mv")
        git(wt, "mv", "models/t-mv.R", "models/renamed.R")
        result = only(run(world), "t-mv")
        assert (result.reason, result.detail) == (
            KeepReason.DIRTY,
            "uncommitted: R  models/renamed.R",
        )

    def test_status_parser_skips_rename_sources_and_never_reads_junk_as_clean(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        porcelain = "R  new.R\0old.R\0?? tests/testthat/_problems/\0X\0"
        monkeypatch.setattr(
            reclaim_mod, "_git", lambda args, **kw: reclaim_mod._GitResult(0, porcelain, "")
        )
        blocking, discardable = reclaim_mod._worktree_dirt(Path("/wt"), WorktreeReclaimSettings())
        assert blocking == ["R  new.R", "X"]
        assert discardable == ["tests/testthat/_problems/"]

    def test_worktree_list_failure_is_a_git_error(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-list")
        _fail_git(monkeypatch, ["worktree", "list"])
        result = only(run(world), "t-list")
        assert (result.reason, result.detail) == (
            KeepReason.GIT_ERROR,
            "git worktree list: fatal: simulated",
        )
        assert_untouched(world, "t-list")

    def test_absent_deliverable_inside_the_worktree_does_not_block(self, world: World) -> None:
        wt = world.add_task("t-absent", deliverable_paths=[Path("out/never-written.md")])
        result = only(run(world), "t-absent")
        assert result.outcome is Outcome.RECLAIMED
        assert not wt.exists()

    def test_check_ignore_failure_is_a_git_error(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wt = world.add_task("t-ci", deliverable_paths=[Path("out/summary.o")])
        (wt / "out").mkdir()
        (wt / "out" / "summary.o").write_text("product\n")
        _fail_git(monkeypatch, ["check-ignore"])
        result = only(run(world), "t-ci")
        assert (result.reason, result.detail) == (
            KeepReason.GIT_ERROR,
            "git check-ignore out/summary.o: fatal: simulated",
        )
        assert_untouched(world, "t-ci")

    def test_lock_busy_at_removal_time_keeps_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add_task("t-late-lock")
        real_lock = reclaim_mod._hook_lock
        calls = {"n": 0}

        @contextlib.contextmanager
        def second_is_busy(path: Path | None, timeout_s: float) -> Iterator[None]:
            calls["n"] += 1
            if calls["n"] == 2:
                raise reclaim_mod._LockBusy("hook lock held")
            with real_lock(path, timeout_s):
                yield

        monkeypatch.setattr(reclaim_mod, "_hook_lock", second_is_busy)
        result = only(run(world), "t-late-lock")
        assert (result.reason, result.detail) == (KeepReason.LOCK_BUSY, "hook lock held")
        assert_untouched(world, "t-late-lock")


def test_unopenable_lock_file_is_a_could_not_run_error(world: World) -> None:
    world.add_task("t-lock")
    blocker = world.queue / "not-a-dir"
    blocker.write_text("a regular file where the lock's directory should be\n")
    settings = WorktreeReclaimSettings(lock_file="not-a-dir/setup_worktree.lock")
    with pytest.raises(
        ReclaimError, match=r"cannot open lock_file .*not-a-dir/setup_worktree\.lock"
    ):
        run(world, settings=settings)
    assert_untouched(world, "t-lock")


GONE_HOME = "~no-such-user-ctr-test"
"""A ``~user`` that names no user."""


def test_a_working_dir_that_cannot_be_expanded_skips_only_that_task(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Its worktree cannot be found, so it is kept, with an ERROR; the pass
    goes on and reclaims the others."""
    wt = world.add_task("t-ok")
    world.add_task("t-gone")
    world.write_task("t-gone", working_dir=Path(f"{GONE_HOME}/wt"))
    with caplog.at_level("ERROR", logger=reclaim_mod.__name__):
        report = run(world)
    assert only(report, "t-ok").outcome is Outcome.RECLAIMED
    assert not wt.exists()
    assert [r.task_id for r in report.results if r.task_id == "t-gone"] == []
    assert_untouched(world, "t-gone")
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "ERROR",
            f"worktree reclaim: skipping task t-gone: working_dir '{GONE_HOME}/wt' cannot be "
            "expanded: Could not determine home directory.",
        )
    ]


def test_a_lock_file_that_cannot_be_expanded_is_a_could_not_run_error(world: World) -> None:
    """The setting refuses it at load (``test_a_lock_file_that_cannot_be_expanded_is_refused``);
    settings built without validation still end in the pass's own error."""
    world.add_task("t-lock")
    settings = WorktreeReclaimSettings.model_construct(
        **{**WorktreeReclaimSettings().model_dump(), "lock_file": f"{GONE_HOME}/x.lock"}
    )
    with pytest.raises(ReclaimError) as excinfo:
        run(world, settings=settings)
    assert str(excinfo.value) == (
        f"[worktree_reclaim].lock_file '{GONE_HOME}/x.lock' cannot be expanded: "
        "Could not determine home directory."
    )
    assert_untouched(world, "t-lock")


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (f"{GONE_HOME}/x.lock", "cannot be expanded: Could not determine home directory."),
        ("/run/x\x00y.lock", "contains a NUL byte"),
    ],
    ids=["unknown-user", "nul"],
)
def test_a_lock_file_that_cannot_be_expanded_is_refused(value: str, reason: str) -> None:
    with pytest.raises(pydantic.ValidationError) as excinfo:
        WorktreeReclaimSettings(lock_file=value)
    assert f"[worktree_reclaim].lock_file {value!r} {reason}" in str(excinfo.value)


# ---------------------------------------------------------------------------
# workspace clones (an agy attempt's [backends.agy].workspace_template)
# ---------------------------------------------------------------------------


@pytest.fixture
def sudo(monkeypatch: pytest.MonkeyPatch) -> FakeSudo:
    """The supervisor is ``alice``, so a clone the test's own user owns is a worker's,
    and every command run as its owner runs here (and is recorded)."""
    fake = fake_sudo.install(monkeypatch)
    monkeypatch.setattr(git_as_mod, "run_as_user", fake)
    return fake


OWNER = pwd.getpwuid(os.getuid()).pw_name
"""The owner of every clone the tests make: the test's own user."""


class TestClones:
    def test_completed_pushed_clean_clone_is_removed_as_its_owner(
        self, world: World, sudo: FakeSudo
    ) -> None:
        clone = world.add_clone("t-agy")
        report = run(world)
        result = only(report, "t-agy")
        assert result.outcome is Outcome.RECLAIMED
        assert result.kind is reclaim_mod.Kind.CLONE
        assert result.working_dir == str(clone)
        assert result.reason is None
        assert result.branch is None
        assert result.branch_deleted is None
        assert not clone.exists()
        assert report.ok is True
        # Every git call and the removal ran as the clone's owner, never as the supervisor.
        assert sudo.calls, "nothing ran as the owner"
        assert {user for user, _, _ in sudo.calls} == {OWNER}
        assert sudo.calls[-1][1] == ["rm", "-rf", "--one-file-system", "--", real(clone)]
        assert all(argv[:3] == ["git", "-C", str(clone)] for _, argv, _ in sudo.calls[:-1])
        # Judged once in the pass and again under the lock, right before the removal.
        assert [argv[3:] for _, argv, _ in sudo.calls[:-1]][:2] == [
            ["stash", "list"],
            ["rev-list", "--oneline", "--all", "--not", "--remotes"],
        ]
        assert [argv[3] for _, argv, _ in sudo.calls[:-1]] == [
            "stash",
            "rev-list",
            "--no-optional-locks",  # git status
        ] * 2
        # The branch went to the remote, which keeps it.
        assert git(world.origin, "rev-parse", "--verify", "refs/heads/claude/t-agy")

    def test_a_clone_recorded_only_on_a_run_is_a_candidate(
        self, world: World, sudo: FakeSudo
    ) -> None:
        clone = world.add_clone("t-run", in_state=False)
        assert only(run(world), "t-run").outcome is Outcome.RECLAIMED
        assert not clone.exists()

    def test_a_clone_recorded_only_on_the_state_is_a_candidate(
        self, world: World, sudo: FakeSudo
    ) -> None:
        clone = world.add_clone("t-state", in_run=False)
        assert only(run(world), "t-state").outcome is Outcome.RECLAIMED
        assert not clone.exists()

    def test_every_distinct_clone_of_a_task_is_judged(self, world: World, sudo: FakeSudo) -> None:
        current = world.add_clone("t-two")
        stale = world.root / "old-agy-work" / "t-two"
        git(world.root, "clone", "-q", str(world.origin), str(stale))
        world.write_clone_state("t-two", "completed", [stale, current, current], current)
        report = run(world)
        assert sorted((r.working_dir, r.outcome, r.reason) for r in report.results) == [
            (str(current), Outcome.RECLAIMED, None),
            (str(stale), Outcome.KEPT, KeepReason.NOT_A_CLONE),
        ]
        assert only_at(report, stale).detail == (
            "not where a backend puts this task's workspace "
            f"(there: {real(world.root / 'agy-work' / 't-two')})"
        )
        assert (stale / ".git").is_dir()

    def test_dry_run_touches_nothing(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-dry")
        result = only(run(world, apply=False), "t-dry")
        assert result.outcome is Outcome.WOULD_RECLAIM
        assert (clone / ".git").is_dir()
        assert not any(argv[0] == "rm" for _, argv, _ in sudo.calls)

    def test_unpushed_commit_keeps_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-local", push=False)
        result = only(run(world), "t-local")
        assert result.outcome is Outcome.KEPT
        assert result.reason is KeepReason.UNPUSHED
        assert result.detail.startswith("1 commit(s) on no remote ref: ")
        assert result.detail.endswith(" Add models/t-local.R")
        assert (clone / ".git").is_dir()

    def test_a_commit_on_another_local_branch_keeps_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-side")
        git(clone, "checkout", "-q", "-b", "side")
        world.commit(clone, "side.R")
        git(clone, "checkout", "-q", "claude/t-side")
        result = only(run(world), "t-side")
        assert result.reason is KeepReason.UNPUSHED
        assert result.detail.endswith(" Add side.R")
        assert (clone / ".git").is_dir()

    def test_a_stash_keeps_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-stash")
        (clone / "models/t-stash.R").write_text("# edited\n")
        git(clone, "stash", "push", "-q", "-m", "parked")
        result = only(run(world), "t-stash")
        assert result.reason is KeepReason.DIRTY
        assert result.detail == "1 stash entry: stash@{0}: On claude/t-stash: parked"
        assert (clone / ".git").is_dir()

    def test_a_clone_with_no_remote_ref_keeps_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-orphan")
        git(clone, "remote", "remove", "origin")
        result = only(run(world), "t-orphan")
        assert result.reason is KeepReason.UNPUSHED
        assert (clone / ".git").is_dir()

    def test_uncommitted_work_keeps_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-dirty")
        (clone / "models" / "t-dirty.R").write_text("# edited after the push\n")
        (clone / "new.R").write_text("# never added\n")
        result = only(run(world), "t-dirty")
        assert result.outcome is Outcome.KEPT
        assert result.reason is KeepReason.DIRTY
        assert result.detail == "uncommitted:  M models/t-dirty.R; ?? new.R"
        assert (clone / "new.R").exists()

    def test_allow_listed_untracked_paths_go_with_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-problems")
        (clone / "tests" / "testthat" / "_problems").mkdir()
        (clone / "tests" / "testthat" / "_problems" / "x.R").write_text("# x\n")
        settings = WorktreeReclaimSettings(discardable_untracked=["tests/testthat/_problems/"])
        result = only(run(world, settings=settings), "t-problems")
        assert result.outcome is Outcome.RECLAIMED
        assert result.discarded == ("tests/testthat/_problems/",)
        assert not clone.exists()

    @pytest.mark.parametrize("status", NON_COMPLETED_STATUSES)
    def test_a_task_that_is_not_completed_keeps_it(
        self, world: World, sudo: FakeSudo, status: str
    ) -> None:
        clone = world.add_clone(f"t-{status}", status=status)
        result = only(run(world), f"t-{status}")
        assert result.reason is KeepReason.STATUS
        assert (clone / ".git").is_dir()

    def test_an_in_flight_task_keeps_it(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-busy")
        result = only(run(world, in_flight_task_ids={"t-busy"}), "t-busy")
        assert result.reason is KeepReason.IN_FLIGHT
        assert (clone / ".git").is_dir()

    def test_a_clone_the_supervisor_owns_is_kept(self, world: World) -> None:
        clone = world.add_clone("t-mine")
        result = only(run(world), "t-mine")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == (
            f"the workspace is owned by the supervisor's own user {OWNER}, "
            "not by a worker's own user"
        )
        assert (clone / ".git").is_dir()

    def test_a_linked_worktree_recorded_as_a_workspace_is_kept(
        self, world: World, sudo: FakeSudo
    ) -> None:
        linked = world.root / "agy-work" / "t-linked"
        git(
            world.repo, "worktree", "add", "-q", "-b", "claude/t-linked", str(linked), "origin/main"
        )
        world.write_task("t-linked", working_dir=world.worktree("t-linked"))
        world.write_clone_state("t-linked", "completed", [linked], linked)
        result = only(run(world), "t-linked")
        assert result.kind is reclaim_mod.Kind.CLONE
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail.startswith(
            f"{linked / '.git'} is a file, so the workspace {linked} is a linked worktree"
        )
        assert (linked / ".git").is_file()
        assert sudo.calls == []

    def test_a_clone_another_task_names_is_kept(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-one")
        world.write_task("t-other", working_dir=clone)
        result = only(run(world), "t-one")
        assert result.reason is KeepReason.SHARED_WORKING_DIR
        assert (clone / ".git").is_dir()

    def test_sudo_refusal_is_a_git_error_and_keeps_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = fake_sudo.install(monkeypatch, refuse=True)
        monkeypatch.setattr(git_as_mod, "run_as_user", fake)
        clone = world.add_clone("t-nosudo")
        report = run(world)
        result = only(report, "t-nosudo")
        assert result.reason is KeepReason.GIT_ERROR
        assert "sudo: a password is required" in result.detail
        assert report.ok is False
        assert (clone / ".git").is_dir()

    def test_a_failed_removal_is_reported(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-stuck")

        def refuse_rm(user: str, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == "rm":
                return subprocess.CompletedProcess(argv, 1, "", "rm: cannot remove: busy")
            return sudo(user, argv, **kw)

        monkeypatch.setattr(as_user_mod, "run_as_user", refuse_rm)
        result = only(run(world), "t-stuck")
        assert result.outcome is Outcome.FAILED
        assert result.detail == (
            f"rm -rf as {OWNER}: rm: cannot remove: busy; the removal may be partial: what is "
            "left has no .git, and later passes report it as partial"
        )
        assert (clone / ".git").is_dir()

    def test_work_that_appears_before_removal_keeps_it(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-late")
        _intercept_removal_lock(monkeypatch, lambda: world.commit(clone, "late.R"), nth=1)
        result = only(run(world), "t-late")
        assert result.reason is KeepReason.UNPUSHED
        assert (clone / "late.R").exists()

    def test_a_clone_and_a_worktree_share_the_limit(self, world: World, sudo: FakeSudo) -> None:
        world.add_task("t-a")
        world.add_clone("t-b")
        report = run(world, limit=1)
        assert [(r.task_id, r.outcome, r.reason) for r in report.results] == [
            ("t-a", Outcome.RECLAIMED, None),
            ("t-b", Outcome.KEPT, KeepReason.LIMIT),
        ]

    def test_a_claude_only_task_is_unchanged(self, world: World, sudo: FakeSudo) -> None:
        wt = world.add_task("t-claude")
        report = run(world)
        result = only(report, "t-claude")
        assert result.outcome is Outcome.RECLAIMED
        assert result.kind is reclaim_mod.Kind.WORKTREE
        assert result.branch_deleted is True
        assert not wt.exists()
        assert len(report.results) == 1
        assert sudo.calls == []

    def test_tags_and_added_worktrees_count_as_work(self, world: World, sudo: FakeSudo) -> None:
        tagged = world.add_clone("t-tag")
        git(tagged, "checkout", "-q", "--detach")
        world.commit(tagged, "tagged.R")
        git(tagged, "tag", "only-here")
        git(tagged, "checkout", "-q", "claude/t-tag")
        added = world.add_clone("t-wt")
        extra = world.root / "extra-wt"
        git(added, "worktree", "add", "-q", "--detach", str(extra))
        world.commit(extra, "extra.R")
        report = run(world)
        assert only(report, "t-tag").reason is KeepReason.UNPUSHED
        assert only(report, "t-tag").detail.endswith(" Add tagged.R")
        assert only(report, "t-wt").reason is KeepReason.UNPUSHED
        assert only(report, "t-wt").detail.endswith(" Add extra.R")
        assert (tagged / ".git").is_dir()
        assert (added / ".git").is_dir()

    def test_a_pass_with_no_scope_removes_no_clone(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-noscope")
        result = only(run(world, clones=None), "t-noscope")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == "this pass removes no workspace clone"
        assert (clone / ".git").is_dir()

    def test_a_clone_owned_by_no_account_s_user_is_kept(self, world: World, sudo: FakeSudo) -> None:
        clone = world.add_clone("t-stranger")
        result = only(run(world, clones=scope_for(world, owners=("agyworker",))), "t-stranger")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == (
            f"the workspace is owned by {OWNER}, the linux_user of no account whose "
            "workers own their workspace"
        )
        assert (clone / ".git").is_dir()

    def test_a_workspace_that_is_a_symlink_at_the_template_s_own_path_is_kept(
        self, world: World, sudo: FakeSudo
    ) -> None:
        elsewhere = world.root / "elsewhere"
        git(world.root, "clone", "-q", str(world.origin), str(elsewhere))
        (world.root / "agy-work").mkdir(exist_ok=True)
        link = world.root / "agy-work" / "t-sym"
        link.symlink_to(elsewhere)
        world.write_task("t-sym", working_dir=world.worktree("t-sym"))
        world.write_clone_state("t-sym", "completed", [link], link)
        result = only(run(world), "t-sym")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == f"the workspace {link} is not a plain directory"
        assert (elsewhere / ".git").is_dir()
        assert sudo.calls == []

    def test_a_clone_owned_by_root_is_kept(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-root")
        _lstat_uid(monkeypatch, lambda p: p == str(clone), 0)
        result = only(run(world), "t-root")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == "the workspace is owned by root, not by a worker's own user"
        assert (clone / ".git").is_dir()

    def test_a_git_directory_another_uid_owns_is_kept(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-gituid")
        _lstat_uid(monkeypatch, lambda p: p == str(clone / ".git"), os.getuid() + 1)
        result = only(run(world), "t-gituid")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == (
            f"{clone / '.git'} is owned by uid {os.getuid() + 1}, not by {OWNER} "
            f"(uid {os.getuid()})"
        )
        assert (clone / ".git").is_dir()

    def test_an_owner_change_before_removal_keeps_it(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-chown")

        def chown() -> None:
            monkeypatch.setattr(reclaim_mod, "_clone_owner", lambda path, owners: ("mallory", ""))

        _intercept_removal_lock(monkeypatch, chown, nth=1)
        result = only(run(world), "t-chown")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == f"the clone's owner changed from {OWNER} to mallory"
        assert (clone / ".git").is_dir()

    def test_a_workspace_that_leads_elsewhere_by_removal_time_is_kept(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-swap")
        moved = world.root / "moved"

        def swap() -> None:
            clone.rename(moved)
            clone.symlink_to(moved)

        _intercept_removal_lock(monkeypatch, swap, nth=1)
        result = only(run(world), "t-swap")
        assert result.reason is KeepReason.NOT_A_CLONE
        assert result.detail == (
            f"the workspace now leads to {real(moved)}, not {real(world.root)}/agy-work/t-swap"
        )
        assert (moved / ".git").is_dir()
        assert not any(argv[0] == "rm" for _, argv, _ in sudo.calls)

    def test_a_clone_that_disappears_before_removal_is_gone(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-vanish")
        _intercept_removal_lock(monkeypatch, lambda: shutil.rmtree(clone), nth=1)
        result = only(run(world), "t-vanish")
        assert result.outcome is Outcome.KEPT
        assert result.reason is KeepReason.GONE
        assert result.detail == "the clone disappeared before removal"
        assert not any(argv[0] == "rm" for _, argv, _ in sudo.calls)

    def test_an_rm_that_times_out_says_it_may_be_partial(
        self, world: World, sudo: FakeSudo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clone = world.add_clone("t-slow")
        timeouts: list[float] = []

        def slow_rm(user: str, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if argv[0] == "rm":
                timeouts.append(kw["timeout"])
                raise as_user_mod.AsUserError("rm -rf -- as 'x' could not run: timed out")
            return sudo(user, argv, **kw)

        monkeypatch.setattr(as_user_mod, "run_as_user", slow_rm)
        report = run(world)
        result = only(report, "t-slow")
        assert result.outcome is Outcome.FAILED
        assert result.detail == (
            "rm -rf -- as 'x' could not run: timed out; the removal may be partial: what is "
            "left has no .git, and later passes report it as partial"
        )
        assert timeouts == [reclaim_mod._CLONE_REMOVE_TIMEOUT_S]
        assert WorktreeReclaimSettings().git_timeout_s < reclaim_mod._CLONE_REMOVE_TIMEOUT_S
        assert report.ok is False
        assert (clone / ".git").is_dir()

    def test_what_a_cut_short_removal_leaves_is_reported_every_pass(
        self, world: World, sudo: FakeSudo
    ) -> None:
        clone = world.add_clone("t-half")
        shutil.rmtree(clone / ".git")
        for _ in range(2):
            report = run(world)
            result = only(report, "t-half")
            assert result.reason is KeepReason.PARTIAL
            assert result.is_error is True
            assert report.ok is False
        assert (clone / "models" / "t-half.R").exists()

    def test_a_directory_without_git_where_no_backend_puts_one_is_not_reported(
        self, world: World, sudo: FakeSudo
    ) -> None:
        stray = world.root / "stray"
        stray.mkdir()
        world.write_task("t-stray", working_dir=world.worktree("t-stray"))
        world.write_clone_state("t-stray", "completed", [stray], stray)
        assert run(world).results == ()

    def test_a_clone_holding_another_task_s_directory_is_kept(
        self, world: World, sudo: FakeSudo
    ) -> None:
        clone = world.add_clone("t-outer")
        world.write_task("t-inner", working_dir=clone / "nested")
        result = only(run(world), "t-outer")
        assert result.reason is KeepReason.SHARED_WORKING_DIR
        assert (
            result.detail == f"the clone holds {real(clone / 'nested')}, which task t-inner names"
        )
        assert (clone / ".git").is_dir()

    def test_a_clone_inside_another_task_s_directory_is_kept(
        self, world: World, sudo: FakeSudo
    ) -> None:
        clone = world.add_clone("t-in")
        world.write_task("t-around", working_dir=world.root / "agy-work")
        result = only(run(world), "t-in")
        assert result.reason is KeepReason.SHARED_WORKING_DIR
        assert result.detail == (
            f"the clone is inside {real(world.root / 'agy-work')}, which task t-around names"
        )
        assert (clone / ".git").is_dir()


def _lstat_uid(monkeypatch: pytest.MonkeyPatch, which: Any, uid: int) -> None:
    """Make ``os.lstat`` report ``uid`` as the owner of the paths ``which`` picks."""
    real_lstat = os.lstat

    def lstat(path: Any, *a: Any, **k: Any) -> os.stat_result:
        info = real_lstat(path, *a, **k)
        if which(str(path)):
            fields = list(info)
            fields[4] = uid  # st_uid
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "lstat", lstat)


def _agy_settings(template: str, *, linux_user: str | None = "agyworker") -> Settings:
    data = load_defaults()
    data["backends"] = {"agy": {"enabled": True, "workspace_template": template}}
    agy: dict[str, Any] = {"name": "work-agy", "backend": "agy", "config_dir": "/home/agyworker"}
    if linux_user is not None:
        agy["linux_user"] = linux_user
    data["accounts"] = [{"name": "mine", "config_dir": "/home/me/.claude"}, agy]
    return Settings.model_validate(data)


class TestCloneScope:
    def test_the_scope_is_the_agy_accounts_template_and_users(self, tmp_path: Path) -> None:
        scope = reclaim_mod.clone_scope(_agy_settings(str(tmp_path / "w" / "{task_id}")))
        assert scope is not None
        assert [b.name for b in scope.backends] == ["agy"]
        assert scope.owners == frozenset({"agyworker"})
        task = Task(id="t1", title="t", prompt="p")
        assert scope.expected(task) == frozenset({real(tmp_path / "w" / "t1")})

    def test_a_queue_with_no_agy_account_has_no_scope(self) -> None:
        assert reclaim_mod.clone_scope(Settings.model_validate(load_defaults())) is None

    def test_an_agy_account_with_no_template_has_no_scope(self) -> None:
        assert reclaim_mod.clone_scope(_agy_settings("")) is None
