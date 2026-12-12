"""Tests for runner.session — resume or fresh planning."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from claude_task_runner.backends.claude import ClaudeBackend, session_jsonl_exists
from claude_task_runner.config.schema import SessionSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner.session import (
    CONTINUATION_PROMPT,
    ResumeStrategy,
    plan_next_spawn,
)


@pytest.fixture
def task() -> Task:
    return Task(
        id="001-foo",
        title="Foo",
        prompt="Original task prompt",
        model="claude-opus-4-7",
    )


def _settings(*, max_attempts: int = 3) -> SessionSettings:
    return SessionSettings(max_resume_attempts=max_attempts)


@pytest.fixture
def projects_dir(tmp_path: Path) -> Path:
    pd = tmp_path / "projects"
    pd.mkdir()
    return pd


def _seed_session_jsonl(projects_dir: Path, session_id: str) -> Path:
    proj = projects_dir / "some-project-slug"
    proj.mkdir(exist_ok=True)
    path = proj / f"{session_id}.jsonl"
    path.write_text('{"some": "session log"}\n')
    return path


class TestSessionJsonlExists:
    def test_missing_dir(self, tmp_path: Path) -> None:
        assert session_jsonl_exists("abc", claude_projects_dir=tmp_path / "nope") is False

    def test_missing_session(self, projects_dir: Path) -> None:
        assert session_jsonl_exists("abc", claude_projects_dir=projects_dir) is False

    def test_present_in_subdir(self, projects_dir: Path) -> None:
        _seed_session_jsonl(projects_dir, "abc-123")
        assert session_jsonl_exists("abc-123", claude_projects_dir=projects_dir) is True


def _exists_in(projects_dir: Path) -> Callable[[str], bool]:
    """The backend's answer for sessions kept under ``projects_dir``."""
    return lambda session_id: session_jsonl_exists(session_id, claude_projects_dir=projects_dir)


class TestPlanNextSpawn:
    def test_no_session_id_fresh(self, task: Task, projects_dir: Path) -> None:
        state = TaskState(task_id=task.id)
        plan = plan_next_spawn(
            task, state, settings=_settings(), session_exists=_exists_in(projects_dir)
        )
        assert plan.strategy is ResumeStrategy.FRESH
        assert plan.prompt == task.prompt
        assert plan.session_id is None

    def test_session_present_resume(self, task: Task, projects_dir: Path) -> None:
        _seed_session_jsonl(projects_dir, "sess-abc")
        state = TaskState(task_id=task.id, session_id="sess-abc")
        plan = plan_next_spawn(
            task, state, settings=_settings(), session_exists=_exists_in(projects_dir)
        )
        assert plan.strategy is ResumeStrategy.RESUME
        assert plan.prompt == CONTINUATION_PROMPT
        assert plan.session_id == "sess-abc"

    def test_resume_attempts_capped(self, task: Task, projects_dir: Path) -> None:
        _seed_session_jsonl(projects_dir, "sess-abc")
        state = TaskState(task_id=task.id, session_id="sess-abc", resume_attempts=3)
        plan = plan_next_spawn(
            task,
            state,
            settings=_settings(max_attempts=3),
            session_exists=_exists_in(projects_dir),
        )
        assert plan.strategy is ResumeStrategy.FRESH

    def test_session_missing_falls_back_to_fresh(self, task: Task, projects_dir: Path) -> None:
        # Session ID set but the backend does not have it.
        state = TaskState(task_id=task.id, session_id="missing-session")
        plan = plan_next_spawn(
            task, state, settings=_settings(), session_exists=_exists_in(projects_dir)
        )
        assert plan.strategy is ResumeStrategy.FRESH

    def test_extra_args_passed_through(self, task: Task, projects_dir: Path) -> None:
        state = TaskState(task_id=task.id)
        plan = plan_next_spawn(
            task,
            state,
            settings=_settings(),
            session_exists=_exists_in(projects_dir),
            extra_args=["--debug"],
        )
        assert plan.extra_args == ["--debug"]

    def test_the_backend_is_asked_only_when_there_is_a_session_to_resume(self, task: Task) -> None:
        asked: list[str] = []

        def session_exists(session_id: str) -> bool:
            asked.append(session_id)
            return True

        fresh = TaskState(task_id=task.id)
        capped = TaskState(task_id=task.id, session_id="s1", resume_attempts=3)
        resumable = TaskState(task_id=task.id, session_id="s2")
        for state in (fresh, capped, resumable):
            plan_next_spawn(
                task, state, settings=_settings(max_attempts=3), session_exists=session_exists
            )
        assert asked == ["s2"]


def _seed_account_session(config_dir: Path, session_id: str) -> Path:
    """A session JSONL where Claude Code keeps it for the account at ``config_dir``."""
    projects = config_dir / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    return _seed_session_jsonl(projects, session_id)


class TestClaudeSessionsLiveInTheAccountsDir:
    """A session lives under its own account's ``CLAUDE_CONFIG_DIR``, so the claude
    backend looks there and nowhere else."""

    @pytest.fixture
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        return home

    def _plan(self, task: Task, config_dir: str) -> ResumeStrategy:
        plan = plan_next_spawn(
            task,
            TaskState(task_id=task.id, session_id="sess-1"),
            settings=_settings(),
            session_exists=lambda session_id: ClaudeBackend().session_exists(
                session_id, config_dir, None
            ),
        )
        return plan.strategy

    def test_session_in_the_account_dir_resumes(
        self, task: Task, tmp_path: Path, home: Path
    ) -> None:
        account = tmp_path / ".claude_personal"
        _seed_account_session(account, "sess-1")
        assert self._plan(task, str(account)) is ResumeStrategy.RESUME

    def test_session_only_in_the_default_dir_is_not_the_accounts(
        self, task: Task, tmp_path: Path, home: Path
    ) -> None:
        # claude run with the account's CLAUDE_CONFIG_DIR cannot see it.
        _seed_account_session(home / ".claude", "sess-1")
        account = tmp_path / ".claude_personal"
        account.mkdir()
        assert self._plan(task, str(account)) is ResumeStrategy.FRESH

    def test_an_empty_config_dir_is_claudes_default(self, task: Task, home: Path) -> None:
        _seed_account_session(home / ".claude", "sess-1")
        assert self._plan(task, "") is ResumeStrategy.RESUME

    def test_a_tilde_config_dir_is_expanded(self, task: Task, home: Path) -> None:
        _seed_account_session(home / ".claude_personal", "sess-1")
        assert self._plan(task, "~/.claude_personal") is ResumeStrategy.RESUME

    def test_a_config_dir_that_cannot_be_expanded_plans_fresh(self, task: Task, home: Path) -> None:
        # The dispatch refuses the same directory with its own reason.
        assert self._plan(task, "~no-such-user-zz9/.claude") is ResumeStrategy.FRESH
