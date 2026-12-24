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

from ._routing_settings import ROUTING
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
        **ROUTING,
        session=SessionSettings(max_resume_attempts=3),
        task_caps=SimpleNamespace(),
        agent_of=lambda _account: None,
        pool_of=lambda _account: None,
        hooks=SimpleNamespace(),
        failure_classifier=None,
        dispatch=SimpleNamespace(worker_preamble=False, worker_preamble_text=None),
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


class TestAPlaceThatCannotBeSearchedIsNotNoSession:
    """The attempt is not dispatched: planning FRESH would throw the session away."""

    @staticmethod
    def _lookup_fails(*args: Any, **kwargs: Any) -> Any:
        from claude_task_runner.runner.session import SessionLookupError

        raise SessionLookupError("could not ask 'bob' whether session s is under /x")

    def test_the_dispatch_thread_logs_it_and_starts_nothing(
        self, queue_dir: Path, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        task = Task(id="t", title="t", prompt="p")
        write_state_atomic(
            TaskState(task_id="t", status="failed", session_id=SESSION_ID),
            state_path_for(queue_dir, "t"),
        )

        def never(**kwargs: Any) -> Any:
            raise AssertionError("a worker was started")

        with (
            patch("claude_task_runner.runner.orchestrator.plan_next_spawn", self._lookup_fails),
            patch.object(dispatcher_mod, "dispatch", side_effect=never),
            caplog.at_level("ERROR", logger="claude_task_runner.runner.orchestrator"),
        ):
            _dispatch_one_safely(
                task, queue_dir, _thread_settings(), RealClock(), "claude", "", "bob", "default"
            )
        assert any(
            "task t is not dispatched: could not ask 'bob'" in r.getMessage()
            for r in caplog.records
        )
        assert not any(r.exc_info for r in caplog.records)  # an answer, not a traceback

    def test_force_dispatch_refuses_naming_it(self, queue_dir: Path, home: Path) -> None:
        _make_task(queue_dir, "t1")
        _seed_sessioned_state(queue_dir, "t1", session_id=SESSION_ID, session_account="personal")
        settings = _multi_account_settings(queue_dir)
        settings.session = SessionSettings(max_resume_attempts=3)
        with (
            patch.object(fd_mod, "plan_next_spawn", self._lookup_fails),
            pytest.raises(fd_mod.ForceDispatchError, match=r"task t1: could not ask 'bob'"),
        ):
            fd_mod.dispatch_synchronously(
                task_id="t1", queue_dir=queue_dir, settings=settings, clock=RealClock()
            )


class TestBothEntryPointsGiveDispatchTheSameDispatchSettings:
    """ADR-0033's auto-gating and the ``--add-dir`` auto-detection read ``settings.dispatch``:
    a dispatch without it (the synchronous force path had none) does neither."""

    def test_the_dispatch_thread_passes_them(self, queue_dir: Path, home: Path) -> None:
        task = Task(id="t", title="t", prompt="p")
        write_state_atomic(TaskState(task_id="t", status="failed"), state_path_for(queue_dir, "t"))
        settings = _thread_settings()
        settings.dispatch = SimpleNamespace(
            marker="the queue's [dispatch]", worker_preamble=False, worker_preamble_text=None
        )
        seen: list[Any] = []

        def fake_dispatch(**kwargs: Any) -> Any:
            seen.append(kwargs.get("settings_dispatch", "absent"))
            return SimpleNamespace(run_record=SimpleNamespace(stop_reason="end_turn"))

        with patch.object(dispatcher_mod, "dispatch", side_effect=fake_dispatch):
            _dispatch_one_safely(
                task, queue_dir, settings, RealClock(), "claude", "", None, "default"
            )
        assert seen == [settings.dispatch]

    def test_force_dispatch_passes_the_same(self, queue_dir: Path, home: Path) -> None:
        _make_task(queue_dir, "t1")
        _seed_sessioned_state(queue_dir, "t1", session_id=SESSION_ID, session_account="personal")
        settings = _multi_account_settings(queue_dir)
        settings.session = SessionSettings(max_resume_attempts=3)
        seen: list[Any] = []

        def fake_dispatch(**kwargs: Any) -> Any:
            seen.append(kwargs.get("settings_dispatch", "absent"))
            return SimpleNamespace(new_state=TaskState(task_id="t1", status="completed"))

        with patch.object(fd_mod.dispatcher_mod, "dispatch", side_effect=fake_dispatch):
            fd_mod.dispatch_synchronously(
                task_id="t1", queue_dir=queue_dir, settings=settings, clock=RealClock()
            )
        assert seen == [settings.dispatch]
        assert seen[0] != "absent" and seen[0] is not None
