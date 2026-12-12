"""Tests for runner.session — resume_or_fresh planning."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_task_runner.config.schema import SessionSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner.session import (
    CONTINUATION_PROMPT,
    ResumeStrategy,
    plan_next_spawn,
    session_jsonl_exists,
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


class TestPlanNextSpawn:
    def test_no_session_id_fresh(self, task: Task, projects_dir: Path) -> None:
        state = TaskState(task_id=task.id)
        plan = plan_next_spawn(
            task,
            state,
            settings=_settings(),
            claude_projects_dir=projects_dir,
        )
        assert plan.strategy is ResumeStrategy.FRESH
        assert plan.prompt == task.prompt
        assert plan.session_id is None

    def test_session_present_resume(self, task: Task, projects_dir: Path) -> None:
        _seed_session_jsonl(projects_dir, "sess-abc")
        state = TaskState(task_id=task.id, session_id="sess-abc")
        plan = plan_next_spawn(
            task,
            state,
            settings=_settings(),
            claude_projects_dir=projects_dir,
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
            claude_projects_dir=projects_dir,
        )
        assert plan.strategy is ResumeStrategy.FRESH

    def test_session_jsonl_missing_falls_back_to_fresh(
        self, task: Task, projects_dir: Path
    ) -> None:
        # Session ID set but no jsonl on disk.
        state = TaskState(task_id=task.id, session_id="missing-session")
        plan = plan_next_spawn(
            task,
            state,
            settings=_settings(),
            claude_projects_dir=projects_dir,
        )
        assert plan.strategy is ResumeStrategy.FRESH

    def test_extra_args_passed_through(self, task: Task, projects_dir: Path) -> None:
        state = TaskState(task_id=task.id)
        plan = plan_next_spawn(
            task,
            state,
            settings=_settings(),
            claude_projects_dir=projects_dir,
            extra_args=["--debug"],
        )
        assert plan.extra_args == ["--debug"]


def _seed_account_session(config_dir: Path, session_id: str) -> Path:
    """A session JSONL where Claude Code keeps it for the account at ``config_dir``."""
    projects = config_dir / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    return _seed_session_jsonl(projects, session_id)


class TestPlanNextSpawnAccountDir:
    """A session lives under its own account's ``CLAUDE_CONFIG_DIR``, so the plan
    looks there and nowhere else."""

    @pytest.fixture
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        return home

    def test_session_in_the_account_dir_resumes(
        self, task: Task, tmp_path: Path, home: Path
    ) -> None:
        account = tmp_path / ".claude_personal"
        _seed_account_session(account, "sess-1")
        plan = plan_next_spawn(
            task,
            TaskState(task_id=task.id, session_id="sess-1"),
            settings=_settings(),
            config_dir=str(account),
        )
        assert plan.strategy is ResumeStrategy.RESUME
        assert plan.session_id == "sess-1"

    def test_session_only_in_the_default_dir_is_not_the_accounts(
        self, task: Task, tmp_path: Path, home: Path
    ) -> None:
        # claude run with the account's CLAUDE_CONFIG_DIR cannot see it.
        _seed_account_session(home / ".claude", "sess-1")
        account = tmp_path / ".claude_personal"
        account.mkdir()
        plan = plan_next_spawn(
            task,
            TaskState(task_id=task.id, session_id="sess-1"),
            settings=_settings(),
            config_dir=str(account),
        )
        assert plan.strategy is ResumeStrategy.FRESH

    def test_an_empty_config_dir_is_claudes_default(self, task: Task, home: Path) -> None:
        _seed_account_session(home / ".claude", "sess-1")
        plan = plan_next_spawn(
            task,
            TaskState(task_id=task.id, session_id="sess-1"),
            settings=_settings(),
            config_dir="",
        )
        assert plan.strategy is ResumeStrategy.RESUME

    def test_a_tilde_config_dir_is_expanded(self, task: Task, home: Path) -> None:
        _seed_account_session(home / ".claude_personal", "sess-1")
        plan = plan_next_spawn(
            task,
            TaskState(task_id=task.id, session_id="sess-1"),
            settings=_settings(),
            config_dir="~/.claude_personal",
        )
        assert plan.strategy is ResumeStrategy.RESUME

    def test_a_config_dir_that_cannot_be_expanded_plans_fresh(self, task: Task, home: Path) -> None:
        # The dispatch refuses the same directory with its own reason.
        plan = plan_next_spawn(
            task,
            TaskState(task_id=task.id, session_id="sess-1"),
            settings=_settings(),
            config_dir="~no-such-user-zz9/.claude",
        )
        assert plan.strategy is ResumeStrategy.FRESH

    def test_an_account_run_as_another_user_resumes_from_that_users_home(
        self, task: Task, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dispatch runs it through ``sudo -n -u`` with no CLAUDE_CONFIG_DIR, so claude
        keeps its sessions in that user's ``~/.claude``, not the supervisor's."""
        import pwd
        from types import SimpleNamespace

        from claude_task_runner.config import linux_user as linux_user_mod

        bobs = tmp_path / "bobs-home"
        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
        monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(bobs)))
        state = TaskState(task_id=task.id, session_id="sess-1")
        _seed_account_session(home / ".claude", "sess-1")  # the supervisor's, not bob's
        mine = plan_next_spawn(task, state, settings=_settings(), config_dir="", linux_user="bob")
        assert mine.strategy is ResumeStrategy.FRESH
        _seed_account_session(bobs / ".claude", "sess-1")
        theirs = plan_next_spawn(task, state, settings=_settings(), config_dir="", linux_user="bob")
        assert theirs.strategy is ResumeStrategy.RESUME

    @pytest.mark.parametrize("both", [False, True])
    def test_the_account_must_be_named(self, task: Task, tmp_path: Path, both: bool) -> None:
        extra: dict[str, object] = (
            {"claude_projects_dir": tmp_path, "config_dir": ""} if both else {}
        )
        with pytest.raises(ValueError, match="exactly one of config_dir and claude_projects_dir"):
            plan_next_spawn(
                task,
                TaskState(task_id=task.id),
                settings=_settings(),
                **extra,  # type: ignore[arg-type]
            )
