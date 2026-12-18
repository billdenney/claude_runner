"""A run whose backend finds its guard changed fails, and the account stops (ADR-0045 §8)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, ClassVar

import pytest

from claude_task_runner.backends.agy import AgyBackend
from claude_task_runner.backends.agy.root import ensure_root
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.clock import RealClock
from claude_task_runner.config.schema import HookSettings, TaskCapsSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import queue_runtime_dir
from claude_task_runner.runner.dispatcher import GUARD_TAMPERED_STOP_REASON, dispatch
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.supervisor.account_pause import paused_names

from ._fake_backend import RecordingBackend
from .test_backend_agy import _settings as agy_settings_for

SHIM = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"


class Tampered(RecordingBackend):
    """Reports that the guard its worker ran under changed."""

    reason: ClassVar[str | None] = "the hook root changed"
    seen: ClassVar[list[tuple[str, str | None]]] = []

    def after_run(self, config_dir: str, account: str | None, settings: Any) -> str | None:
        self.seen.append((config_dir, account))
        return self.reason


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "queue"
    qd.mkdir()
    queue_runtime_dir(qd)
    return qd


@pytest.fixture(autouse=True)
def clean_shim_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("SHIM_"):
            monkeypatch.delenv(key)
    Tampered.seen.clear()


def _dispatch(queue_dir: Path, backend: Any, account: str | None = "acct") -> Any:
    task = Task(id="t", title="t", prompt="p", model="claude-opus-5-5")
    return dispatch(
        task=task,
        state=TaskState(task_id=task.id),
        plan=SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, []),
        queue_dir=queue_dir,
        clock=RealClock(),
        settings_caps=TaskCapsSettings(
            max_tokens_per_task=0,
            max_duration_s_per_task=0,
            heartbeat_silence_alert_s=60,
            heartbeat_silence_kill_s=0,
        ),
        settings_hooks=HookSettings(
            pre_dispatch_command="",
            pre_dispatch_timeout_s=10,
            post_dispatch_command="",
            post_dispatch_timeout_s=10,
        ),
        claude_executable=str(SHIM),
        account=account,
        backend=backend,
    )


def test_a_changed_guard_fails_the_run_and_pauses_the_account(queue_dir: Path) -> None:
    outcome = _dispatch(queue_dir, Tampered())
    assert outcome.run_record.stop_reason == GUARD_TAMPERED_STOP_REASON
    assert outcome.run_record.error == "the hook root changed"
    assert outcome.new_state.status == "failed"
    assert paused_names(queue_dir) == {"acct"}
    assert Tampered.seen == [("", "acct")]


def test_a_run_whose_guard_is_as_built_is_not_touched(queue_dir: Path) -> None:
    class Sound(Tampered):
        reason: ClassVar[str | None] = None

    outcome = _dispatch(queue_dir, Sound())
    assert outcome.run_record.stop_reason == "end_turn"
    assert outcome.new_state.status == "completed"
    assert paused_names(queue_dir) == frozenset()


def test_with_no_account_the_run_still_fails_and_nothing_is_paused(queue_dir: Path) -> None:
    outcome = _dispatch(queue_dir, Tampered(), account=None)
    assert outcome.run_record.stop_reason == GUARD_TAMPERED_STOP_REASON
    assert paused_names(queue_dir) == frozenset()


def test_claude_has_nothing_of_the_runners_to_check() -> None:
    assert ClaudeBackend().after_run("", "a", None) is None


class TestAgyHookRoot:
    def test_a_fresh_root_is_as_built(self, tmp_path: Path) -> None:
        settings = agy_settings_for(tmp_path)
        (tmp_path / "home").mkdir(exist_ok=True)
        cfg = AgyBackend._cfg(settings)
        ensure_root(cfg, "ag.3p", str(tmp_path / "home"))
        assert AgyBackend().after_run(str(tmp_path / "home"), "ag.3p", settings) is None

    def test_a_changed_root_is_reported(self, tmp_path: Path) -> None:
        settings = agy_settings_for(tmp_path)
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        root = ensure_root(AgyBackend._cfg(settings), "ag.3p", str(home))
        (root / ".agents").chmod(0o755)
        hooks = root / ".agents" / "hooks.json"
        hooks.chmod(0o644)
        hooks.write_text(json.dumps({}))
        got = AgyBackend().after_run(str(home), "ag.3p", settings)
        assert got is not None and "hooks.json" in got

    def test_a_root_that_was_never_built_is_reported(self, tmp_path: Path) -> None:
        settings = agy_settings_for(tmp_path)
        (tmp_path / "home").mkdir(exist_ok=True)
        got = AgyBackend().after_run(str(tmp_path / "home"), "ag.3p", settings)
        assert got is not None and "has no hook root" in got

    def test_without_settings_the_root_cannot_be_checked_and_that_is_said(self) -> None:
        """A check that cannot run is not a pass: the run is not trusted."""
        got = AgyBackend().after_run("", "a", None)
        assert got == "the hook root cannot be checked: the settings are not available"

    def test_a_setting_changed_while_the_worker_ran_is_not_a_tamper(self, tmp_path: Path) -> None:
        """The check is of the roots that exist, not of what today's settings would build:
        an operator who edits a skill or the guard's configuration mid-run does not get a
        false ``guard_tampered`` and a paused account."""
        settings = agy_settings_for(tmp_path)
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        cfg = AgyBackend._cfg(settings)
        ensure_root(cfg, "ag.3p", str(home))
        (Path(cfg.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("edited\n")
        narrower = settings.model_copy(
            update={
                "backends": {
                    "agy": {**settings.backends["agy"], "guard_allowed_tools": ["run_command"]}
                }
            }
        )
        ensure_root(AgyBackend._cfg(narrower), "ag.3p", str(home))
        assert AgyBackend().after_run(str(home), "ag.3p", narrower) is None

    def test_a_worker_that_changed_the_root_it_ran_under_is_found_after_a_newer_one_exists(
        self, tmp_path: Path
    ) -> None:
        settings = agy_settings_for(tmp_path)
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        cfg = AgyBackend._cfg(settings)
        first = ensure_root(cfg, "ag.3p", str(home))
        (Path(cfg.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("edited\n")
        ensure_root(cfg, "ag.3p", str(home))
        (first / ".agents").chmod(0o755)
        (first / ".agents" / "guard.py").chmod(0o644)
        (first / ".agents" / "guard.py").write_text('print(\'{"decision": "allow"}\')\n')
        got = AgyBackend().after_run(str(home), "ag.3p", settings)
        assert got is not None and "no longer matches its digest" in got


class TestAWorkerThatSurvivedARestart:
    """A worker adopted after a supervisor restart, or one that finished in the gap, ran
    under the same guard as one the supervisor started: the same check applies, or a worker
    that changed its hook root and happened to outlive the supervisor would escape it."""

    @staticmethod
    def _seed(queue_dir: Path) -> tuple[Task, TaskState]:
        from .test_dispatcher_adopt import (
            _STARTED,
            _assistant_line,
            _attempt_log,
            _init_line,
            _result_line,
            _seed_running,
            _write_log,
        )

        task = Task(id="020-adopted", title="t", prompt="p", working_dir=None)
        log = _attempt_log(queue_dir, task.id)
        _write_log(log, [_init_line(), _assistant_line(), _result_line("end_turn")])
        return task, _seed_running(queue_dir, task, log_path=log, started_at=_STARTED)

    def _finalize(self, queue_dir: Path, backend: Any) -> Any:
        from claude_task_runner.clock import FakeClock
        from claude_task_runner.runner.dispatcher import finalize_exited_worker

        from .test_dispatcher_adopt import _RESTART, _SETTINGS

        task, state = self._seed(queue_dir)
        return finalize_exited_worker(
            linux_user=None,
            backend=backend,
            task=task,
            state=state,
            queue_dir=queue_dir,
            settings_dispatch=_SETTINGS.dispatch,
            settings_hooks=_SETTINGS.hooks,
            clock=FakeClock(_RESTART),
            account="acct",
            claude_config_dir="/home/agyuser",
            backend_settings=None,
        )

    def test_a_worker_that_finished_in_the_gap_with_a_changed_guard_fails_and_pauses(
        self, queue_dir: Path
    ) -> None:
        Tampered.seen = []
        outcome = self._finalize(queue_dir, Tampered())
        assert outcome is not None
        run = outcome.run_record
        assert (run.stop_reason, run.error) == (GUARD_TAMPERED_STOP_REASON, "the hook root changed")
        assert outcome.new_state.status == "failed"
        assert paused_names(queue_dir) == frozenset({"acct"})
        assert Tampered.seen == [("/home/agyuser", "acct")]  # the account's own directory

    def test_a_worker_whose_guard_is_as_built_is_finalised_as_before(self, queue_dir: Path) -> None:
        class Clean(Tampered):
            reason: ClassVar[str | None] = None

        outcome = self._finalize(queue_dir, Clean())
        assert outcome is not None
        assert outcome.run_record.stop_reason == "end_turn"
        assert outcome.new_state.status == "completed"
        assert paused_names(queue_dir) == frozenset()

    def test_an_adopted_worker_that_exits_with_a_changed_guard_fails_and_pauses(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.clock import FakeClock
        from claude_task_runner.runner import dispatcher as dispatcher_mod
        from claude_task_runner.runner.dispatcher import adopt_worker

        from .test_dispatcher_adopt import _RESTART, _SETTINGS, _caps

        task, state = self._seed(queue_dir)
        monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda _pid: False)
        outcome = adopt_worker(
            linux_user=None,
            backend=Tampered(),
            task=task,
            state=state,
            queue_dir=queue_dir,
            clock=FakeClock(_RESTART),
            settings_caps=_caps(),
            settings_dispatch=_SETTINGS.dispatch,
            settings_hooks=_SETTINGS.hooks,
            account="acct",
            sleep_fn=lambda _s: None,
            claude_config_dir="/home/agyuser",
            backend_settings=None,
        )
        assert outcome.run_record.stop_reason == GUARD_TAMPERED_STOP_REASON
        assert paused_names(queue_dir) == frozenset({"acct"})


class Repairing(RecordingBackend):
    """Records each call of :meth:`repair_after_run`, and fails it as ``fails`` says:
    ``None`` returns nothing, a list returns those lines, an exception is raised."""

    fails: ClassVar[list[str] | Exception | None] = None
    calls: ClassVar[list[tuple[str, Path, str | None]]] = []
    started: ClassVar[list[Any]] = []

    def repair_after_run(
        self,
        task_id: str,
        queue_dir: Path,
        linux_user: str | None,
        settings: Any,
        started_at: Any,
    ) -> list[str]:
        self.calls.append((task_id, queue_dir, linux_user))
        self.started.append(started_at)
        if isinstance(self.fails, Exception):
            raise self.fails
        return list(self.fails or [])


class TestTheRepairAfterEveryRun:
    """The backend's repair of what the worker left runs on every path that records a
    worker's run, and whatever happens to it the run is recorded as it would have been."""

    @pytest.fixture(autouse=True)
    def _reset(self) -> None:
        Repairing.calls = []
        Repairing.started = []
        Repairing.fails = None

    def test_an_owned_worker_s_run_is_repaired(self, queue_dir: Path) -> None:
        outcome = _dispatch(queue_dir, Repairing())
        assert Repairing.calls == [("t", queue_dir, None)]
        assert Repairing.started == [outcome.run_record.started_at]

    def test_a_worker_that_finished_in_the_gap_is_repaired(self, queue_dir: Path) -> None:
        outcome = TestAWorkerThatSurvivedARestart()._finalize(queue_dir, Repairing())
        assert Repairing.calls == [("020-adopted", queue_dir, None)]
        assert Repairing.started == [outcome.run_record.started_at]

    def test_an_adopted_worker_is_repaired(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.clock import FakeClock
        from claude_task_runner.runner import dispatcher as dispatcher_mod
        from claude_task_runner.runner.dispatcher import adopt_worker

        from .test_dispatcher_adopt import _RESTART, _SETTINGS, _caps

        task, state = TestAWorkerThatSurvivedARestart._seed(queue_dir)
        monkeypatch.setattr(dispatcher_mod, "_pid_alive", lambda _pid: False)
        adopt_worker(
            linux_user=None,
            backend=Repairing(),
            task=task,
            state=state,
            queue_dir=queue_dir,
            clock=FakeClock(_RESTART),
            settings_caps=_caps(),
            settings_dispatch=_SETTINGS.dispatch,
            settings_hooks=_SETTINGS.hooks,
            account="acct",
            sleep_fn=lambda _s: None,
            claude_config_dir="/home/agyuser",
            backend_settings=None,
        )
        assert Repairing.calls == [("020-adopted", queue_dir, None)]

    @pytest.mark.parametrize(
        "fails",
        [["/q/reports: find as agyuser exited 1: chmod: Operation not permitted"], OSError("boom")],
        ids=["reported", "raised"],
    )
    def test_a_repair_that_fails_is_a_warning_and_the_run_is_recorded_as_before(
        self, queue_dir: Path, fails: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        Repairing.fails = fails
        with caplog.at_level("WARNING"):
            outcome = _dispatch(queue_dir, Repairing())
        assert outcome.run_record.stop_reason == "end_turn"
        assert outcome.run_record.error is None
        assert outcome.new_state.status == "completed"
        warned = [r for r in caplog.records if "file modes could not be repaired" in r.message]
        assert [r.levelname for r in warned] == ["WARNING"]
        assert ("chmod: Operation not permitted" if isinstance(fails, list) else "boom") in (
            warned[0].getMessage()
        )

    def test_claude_repairs_nothing(self, tmp_path: Path) -> None:
        assert ClaudeBackend().repair_after_run("t", tmp_path, "someone", None, None) == []
