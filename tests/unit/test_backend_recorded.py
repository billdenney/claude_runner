"""What the runner writes about a backend, and what it reads it back with (ADR-0045)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from claude_task_runner.backends import registry
from claude_task_runner.backends.base import ModelResolution
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.backends.registry import GROUP
from claude_task_runner.backends.routing import backend_of_state
from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_settings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    load_task,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.supervisor import adoption as adoption_mod

from ._fake_backend import RecordingBackend, fake_entry_point
from .test_dispatch_unstartable import (
    NOW,
    _dispatch,
    _FakePopen,
    _which,
    fake_popen_started,  # noqa: F401 - a fixture, used through ``pytestmark``
)

pytestmark = pytest.mark.usefixtures("fake_popen_started")


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture
def recording_registered(monkeypatch: pytest.MonkeyPatch) -> Any:
    entries = [
        fake_entry_point("claude", ClaudeBackend, dist="claude-task-runner"),
        fake_entry_point("recording", RecordingBackend, dist="rec-dist"),
    ]
    monkeypatch.setattr(
        registry,
        "metadata",
        SimpleNamespace(entry_points=lambda *, group: list(entries) if group == GROUP else []),
    )
    yield


class TestWhatIsWritten:
    """A file that says nothing the defaults do not say reads on a runner that predates the
    key: its strict schema refuses a key it does not know."""

    def test_a_task_with_the_default_needs_has_no_needs_key(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "t")
        write_task_atomic(Task(id="t", title="t", prompt="p"), path)
        assert "needs_capabilities" not in yaml.safe_load(path.read_text())
        assert load_task(path).needs_capabilities == ["skills", "git_guard"]

    @pytest.mark.parametrize("needs", [[], ["skills"], ["git_guard"]])
    def test_a_task_that_needs_anything_else_says_so(
        self, queue_dir: Path, needs: list[str]
    ) -> None:
        path = task_path_for(queue_dir, "t")
        write_task_atomic(Task(id="t", title="t", prompt="p", needs_capabilities=needs), path)
        assert yaml.safe_load(path.read_text())["needs_capabilities"] == needs
        assert load_task(path).needs_capabilities == needs

    def test_a_state_without_a_recorded_backend_has_no_backend_key(self, queue_dir: Path) -> None:
        path = state_path_for(queue_dir, "t")
        write_state_atomic(TaskState(task_id="t"), path)
        assert "backend" not in yaml.safe_load(path.read_text())
        assert load_state(path).backend is None

    def test_a_state_that_names_a_backend_keeps_it(self, queue_dir: Path) -> None:
        path = state_path_for(queue_dir, "t")
        write_state_atomic(TaskState(task_id="t", backend="recording"), path)
        assert yaml.safe_load(path.read_text())["backend"] == "recording"
        assert load_state(path).backend == "recording"


@pytest.mark.usefixtures("home", "recording_registered")
class TestDispatchRecordsTheBackend:
    def test_a_claude_worker_leaves_no_trace(self, queue_dir: Path) -> None:
        with _which("claude"), pytest.MonkeyPatch.context() as m:
            m.setattr("subprocess.Popen", _FakePopen)
            outcome = _dispatch(queue_dir, Task(id="t1", title="t", prompt="p"))
        assert outcome.new_state.backend is None
        assert "backend" not in yaml.safe_load(state_path_for(queue_dir, "t1").read_text())

    def test_another_backend_is_recorded_while_its_worker_runs(self, queue_dir: Path) -> None:
        with _which("recording-cli"), pytest.MonkeyPatch.context() as m:
            m.setattr("subprocess.Popen", _FakePopen)
            outcome = _dispatch(
                queue_dir,
                Task(id="t1", title="t", prompt="p"),
                backend=RecordingBackend(),
                executable="recording-cli",
            )
        assert outcome.new_state.backend == "recording"
        assert load_state(state_path_for(queue_dir, "t1")).backend == "recording"
        assert _FakePopen.started[0]["argv"][0] == "recording-cli"


class TestTheWorkerIsStartedWithWhatTheBackendServed:
    """``ModelResolution`` is what the backend is started with, and the log says so when it
    is not the task's own pair: a mapped effort is never silently dropped."""

    def test_the_argv_carries_the_resolved_pair_and_the_log_names_both(
        self, queue_dir: Path, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        task = Task(id="t1", title="t", prompt="p", model="claude-opus-5-5", effort="xhigh")
        with (
            _which("claude"),
            pytest.MonkeyPatch.context() as m,
            caplog.at_level(logging.INFO, logger="claude_task_runner.runner.dispatcher"),
        ):
            m.setattr("subprocess.Popen", _FakePopen)
            _dispatch(queue_dir, task, resolution=ModelResolution("claude-opus-5-5-x", "high"))
        argv = _FakePopen.started[0]["argv"]
        assert argv[argv.index("--model") + 1] == "claude-opus-5-5-x"
        assert argv[argv.index("--effort") + 1] == "high"
        assert (
            "task t1: the claude backend serves model 'claude-opus-5-5' at effort 'xhigh' "
            "as model 'claude-opus-5-5-x' at effort 'high'"
        ) in [r.getMessage() for r in caplog.records]

    def test_no_resolution_is_the_tasks_own_pair_and_says_nothing(
        self, queue_dir: Path, home: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        task = Task(id="t1", title="t", prompt="p", model="claude-opus-5-5", effort="high")
        with (
            _which("claude"),
            pytest.MonkeyPatch.context() as m,
            caplog.at_level(logging.INFO, logger="claude_task_runner.runner.dispatcher"),
        ):
            m.setattr("subprocess.Popen", _FakePopen)
            _dispatch(queue_dir, task)
        argv = _FakePopen.started[0]["argv"]
        assert (argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]) == (
            "claude-opus-5-5",
            "high",
        )
        assert not [r for r in caplog.records if "serves model" in r.getMessage()]


@pytest.mark.usefixtures("recording_registered")
class TestAdoptionReadsTheStreamWithTheBackendThatWroteIt:
    """An account removed from the settings while its worker ran must not turn the worker
    into a claude one: the backend is the one recorded when it was started."""

    def test_backend_of_state(self) -> None:
        assert backend_of_state(TaskState(task_id="t")).name == "claude"
        assert backend_of_state(TaskState(task_id="t", backend="recording")).name == "recording"

    def test_an_adopted_worker_gets_the_recorded_backend_whatever_the_settings_say(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Any] = []
        monkeypatch.setattr(
            adoption_mod.dispatcher_mod, "adopt_worker", lambda **kw: seen.append(kw["backend"])
        )
        settings = load_settings(None)  # no account named "removed" in it
        state = TaskState(task_id="t", status="running", pid=1, backend="recording")
        task = Task(id="t", title="t", prompt="p")
        adoption_mod._adopt_one_safely(task, state, queue_dir, FakeClock(NOW), settings, "removed")
        adoption_mod._adopt_one_safely(
            task,
            state.model_copy(update={"backend": None}),
            queue_dir,
            FakeClock(NOW),
            settings,
            "removed",
        )
        assert [b.name for b in seen] == ["recording", "claude"]

    def test_an_exited_worker_is_finalized_with_the_recorded_backend(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Any] = []

        def finalize(**kw: Any) -> None:
            seen.append(kw["backend"])

        monkeypatch.setattr(adoption_mod.dispatcher_mod, "finalize_exited_worker", finalize)
        write_task_atomic(Task(id="t", title="t", prompt="p"), task_path_for(queue_dir, "t"))
        state = TaskState(task_id="t", status="running", pid=1, backend="recording")
        adoption_mod._record_exited(
            queue_dir, state, settings=load_settings(None), clock=FakeClock(NOW), account="removed"
        )
        assert [b.name for b in seen] == ["recording"]


class TestEachBackendInstanceRecordsItsOwnRequests:
    """The request log of the recording backend is the instance's, not the class's: a list on
    the class would be one list for every test of the process."""

    def test_two_instances_do_not_share_a_log(self) -> None:
        first, second = RecordingBackend(), RecordingBackend()
        assert first.requests is not second.requests
        first.requests.append(SimpleNamespace())  # type: ignore[arg-type]
        assert second.requests == []

    def test_the_class_has_no_log_of_its_own(self) -> None:
        assert "requests" not in vars(RecordingBackend)
