"""A task's session is resumed from the account it was dispatched through.

The plan used to look for the session JSONL in ``~/.claude/projects`` whatever
account the attempt ran under. Claude Code keeps an account's sessions under its
own ``CLAUDE_CONFIG_DIR``, so a task on an account with a non-default
``config_dir`` always planned FRESH: every sidecar answer or window reset re-ran
the task from its prompt. These tests drive the two entry points that plan and
dispatch, the supervisor's dispatch thread and the synchronous force path, with
the real planner and a stand-in for the spawn, and read the plan each passes on.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from claude_task_runner.clock import RealClock
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import AccountSettings, SessionSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    queue_runtime_dir,
    state_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner.orchestrator import _dispatch_one_safely
from claude_task_runner.runner.session import ResumeStrategy

from .test_force_dispatch_affinity import _make_task, _multi_account_settings, _seed_sessioned_state

SESSION_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _seed_session(config_dir: Path) -> None:
    """The session where Claude Code keeps it for the account at ``config_dir``."""
    project = config_dir / "projects" / "some-project-slug"
    project.mkdir(parents=True)
    (project / f"{SESSION_ID}.jsonl").write_text('{"some": "session log"}\n')


def _thread_settings() -> Any:
    return SimpleNamespace(
        effort_levels=load_defaults()["effort_levels"],
        session=SessionSettings(max_resume_attempts=3),
        task_caps=SimpleNamespace(),
        hooks=SimpleNamespace(),
        failure_classifier=None,
        dispatch=SimpleNamespace(),
        accounts=[
            AccountSettings(name="personal", config_dir=""),
            AccountSettings(name="default", config_dir=""),
        ],
        backends={},
    )


def _plan_of_dispatch_thread(queue_dir: Path, config_dir: str, account: str) -> Any:
    """The plan the supervisor's dispatch thread hands to ``dispatch``."""
    task = Task(id="t", title="t", prompt="p")
    write_state_atomic(
        TaskState(task_id="t", status="failed", session_id=SESSION_ID, session_account=account),
        state_path_for(queue_dir, "t"),
    )
    seen: list[Any] = []

    def fake_dispatch(**kwargs: Any) -> Any:
        seen.append(kwargs["plan"])
        return SimpleNamespace(run_record=SimpleNamespace(stop_reason="end_turn"))

    with patch.object(dispatcher_mod, "dispatch", side_effect=fake_dispatch):
        _dispatch_one_safely(
            task,
            queue_dir,
            _thread_settings(),
            RealClock(),
            "claude",
            config_dir,
            None,
            account,
        )
    (plan,) = seen
    return plan


class TestDispatchThread:
    def test_a_session_in_the_accounts_own_dir_resumes(
        self, queue_dir: Path, tmp_path: Path, home: Path
    ) -> None:
        account_dir = tmp_path / ".claude_personal"
        _seed_session(account_dir)
        plan = _plan_of_dispatch_thread(queue_dir, str(account_dir), "personal")
        assert plan.strategy is ResumeStrategy.RESUME
        assert plan.session_id == SESSION_ID

    def test_a_session_in_another_accounts_dir_does_not_resume(
        self, queue_dir: Path, tmp_path: Path, home: Path
    ) -> None:
        # The default account's session is invisible to claude run with the
        # personal account's CLAUDE_CONFIG_DIR.
        _seed_session(home / ".claude")
        account_dir = tmp_path / ".claude_personal"
        account_dir.mkdir()
        plan = _plan_of_dispatch_thread(queue_dir, str(account_dir), "personal")
        assert plan.strategy is ResumeStrategy.FRESH

    def test_the_default_account_still_resumes_from_home(self, queue_dir: Path, home: Path) -> None:
        _seed_session(home / ".claude")
        plan = _plan_of_dispatch_thread(queue_dir, "", "default")
        assert plan.strategy is ResumeStrategy.RESUME


class TestForceDispatch:
    def _plan(self, queue_dir: Path) -> Any:
        _make_task(queue_dir, "t1")
        _seed_sessioned_state(queue_dir, "t1", session_id=SESSION_ID, session_account="personal")
        settings = _multi_account_settings(queue_dir)
        settings.session = SessionSettings(max_resume_attempts=3)
        seen: list[Any] = []

        def fake_dispatch(**kwargs: Any) -> Any:
            seen.append(kwargs["plan"])
            return SimpleNamespace(new_state=TaskState(task_id="t1", status="completed"))

        with patch.object(fd_mod.dispatcher_mod, "dispatch", side_effect=fake_dispatch):
            fd_mod.dispatch_synchronously(
                task_id="t1", queue_dir=queue_dir, settings=settings, clock=RealClock()
            )
        (plan,) = seen
        return plan

    def test_a_session_in_the_accounts_own_dir_resumes(self, queue_dir: Path, home: Path) -> None:
        _seed_session(queue_dir.parent / ".claude_personal")
        plan = self._plan(queue_dir)
        assert plan.strategy is ResumeStrategy.RESUME
        assert plan.session_id == SESSION_ID

    def test_a_session_only_in_the_default_dir_does_not_resume(
        self, queue_dir: Path, home: Path
    ) -> None:
        _seed_session(home / ".claude")
        assert self._plan(queue_dir).strategy is ResumeStrategy.FRESH
