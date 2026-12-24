"""What a task needs from a backend, and the refusal when it cannot (ADR-0045)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from claude_task_runner.backends.base import RefusalCode
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.backends.registry import BackendLoadError
from claude_task_runner.backends.routing import backend_of, capability_refusal
from claude_task_runner.capabilities import (
    DEFAULT_CAPABILITIES,
    Capability,
    UnknownCapability,
    parse_capabilities,
)
from claude_task_runner.clock import RealClock
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import QueueSettings, SessionSettings
from claude_task_runner.queue.schema import Task
from claude_task_runner.queue.store import (
    load_state,
    load_task,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.effort_levels import NO_BACKEND_HOLD_PREFIX, is_hold_reason
from claude_task_runner.runner.orchestrator import _dispatch_one_safely

from ._fake_backend import RecordingBackend


class TestRegistry:
    def test_parse_keeps_order_and_drops_repeats(self) -> None:
        assert parse_capabilities(["git_guard", "skills", "git_guard"]) == [
            Capability.GIT_GUARD,
            Capability.SKILLS,
        ]

    @pytest.mark.parametrize("bad", ["skils", "", "GIT_GUARD", 3, None])
    def test_a_name_outside_the_registry_is_a_typed_error(self, bad: object) -> None:
        with pytest.raises(UnknownCapability) as excinfo:
            parse_capabilities([bad])
        assert excinfo.value.name == bad
        assert "the capabilities are: skills, git_guard" in str(excinfo.value)

    def test_the_default_is_every_capability(self) -> None:
        assert tuple(Capability) == DEFAULT_CAPABILITIES


class TestTaskField:
    def test_a_task_that_says_nothing_needs_everything(self) -> None:
        task = Task(id="t", title="t", prompt="p")
        assert task.needs_capabilities == list(Capability)

    def test_a_task_may_need_fewer_or_none(self) -> None:
        assert Task(
            id="t", title="t", prompt="p", needs_capabilities=["skills"]
        ).needs_capabilities == [Capability.SKILLS]
        assert Task(id="t", title="t", prompt="p", needs_capabilities=[]).needs_capabilities == []

    def test_an_unknown_name_fails_the_task_with_the_registry_in_the_message(self) -> None:
        with pytest.raises(ValidationError, match=r"unknown capability 'skils'.*skills, git_guard"):
            Task(id="t", title="t", prompt="p", needs_capabilities=["skils"])

    @pytest.mark.parametrize("needs", [[], ["skills"], ["git_guard", "skills"]])
    def test_the_field_survives_a_write_and_a_read(self, tmp_path: Path, needs: list[str]) -> None:
        task = Task(id="t", title="t", prompt="p", needs_capabilities=needs)
        path = tmp_path / "t.yaml"
        write_task_atomic(task, path)
        assert load_task(path).needs_capabilities == task.needs_capabilities

    def test_a_yaml_without_the_field_reads_as_everything(self, tmp_path: Path) -> None:
        path = tmp_path / "old.yaml"
        path.write_text("schema_version: 2\nid: old\ntitle: Old\nprompt: p\n")
        assert load_task(path).needs_capabilities == list(Capability)


@pytest.mark.parametrize("capability", list(Capability))
class TestEveryCapability:
    """Iterates the registry, so a capability added later fails until each backend answers it."""

    def test_claude_provides_it(self, capability: Capability) -> None:
        provided = ClaudeBackend().capabilities("", SimpleNamespace())
        assert capability in provided.provided

    def test_a_backend_without_it_refuses_a_task_that_needs_it(
        self, capability: Capability
    ) -> None:
        backend = type(
            "Lacking", (RecordingBackend,), {"provides": frozenset(Capability) - {capability}}
        )()
        task = Task(id="t", title="t", prompt="p", needs_capabilities=[capability])
        refusal = capability_refusal(backend, task, "", SimpleNamespace())
        assert refusal is not None
        assert refusal.code is RefusalCode.CAPABILITY_MISSING
        assert capability.value in refusal.detail
        assert "the test backend lacks it" in refusal.detail
        assert str(refusal).startswith("capability_missing: ")

    def test_a_task_that_does_not_need_it_is_not_refused(self, capability: Capability) -> None:
        backend = type(
            "Lacking", (RecordingBackend,), {"provides": frozenset(Capability) - {capability}}
        )()
        others = [c for c in Capability if c is not capability]
        task = Task(id="t", title="t", prompt="p", needs_capabilities=others)
        assert capability_refusal(backend, task, "", SimpleNamespace()) is None


class TestBackendOf:
    def _settings(self) -> Any:
        return SimpleNamespace(
            accounts=[SimpleNamespace(name="a", config_dir="", backend="claude")], backends={}
        )

    def test_an_account_names_its_backend(self) -> None:
        assert backend_of(self._settings(), "a").name == "claude"

    def test_no_account_is_claude(self) -> None:
        # An attempt that records no account is a claude attempt.
        assert backend_of(self._settings(), None).name == "claude"

    def test_an_account_that_is_not_configured_is_an_error_naming_the_accounts(self) -> None:
        with pytest.raises(BackendLoadError, match=r"no account named 'removed-since'.*are: a"):
            backend_of(self._settings(), "removed-since")

    def test_a_backend_that_is_off_is_an_error(self) -> None:
        settings = SimpleNamespace(
            accounts=[SimpleNamespace(name="a", config_dir="", backend="recording")], backends={}
        )
        with pytest.raises(BackendLoadError, match=r"backend 'recording' is off"):
            backend_of(settings, "a")


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _settings(backend: str) -> Any:
    return SimpleNamespace(
        effort_levels=load_defaults()["effort_levels"],
        session=SessionSettings(max_resume_attempts=3),
        task_caps=SimpleNamespace(),
        agent_of=lambda _account: None,
        pool_of=lambda _account: None,
        hooks=SimpleNamespace(),
        failure_classifier=None,
        dispatch=SimpleNamespace(worker_preamble=False, worker_preamble_text=None),
        accounts=[SimpleNamespace(name="acct", config_dir="", backend=backend, pool=None)],
        backends={"recording": {"enabled": True}},
        # The test backend's provider is "nobody"; a rule allowing it isolates the
        # capability check from the data-rule check that runs before it.
        data_rules={"open": SimpleNamespace(providers=["nobody"])},
        queue=QueueSettings(default_data_rule="open"),
        model_tiers={},
    )


class TestDispatchRefusal:
    """The dispatch thread refuses a task its account's backend cannot serve, and parks it."""

    def _run(self, queue_dir: Path, task: Task, backend: RecordingBackend) -> list[Any]:
        write_task_atomic(task, task_path_for(queue_dir, task.id))
        calls: list[Any] = []
        with (
            patch.object(orch_mod, "backend_of", return_value=backend),
            patch.object(dispatcher_mod, "dispatch", side_effect=lambda **kw: calls.append(kw)),
        ):
            _dispatch_one_safely(
                task, queue_dir, _settings("recording"), RealClock(), "claude", "", None, "acct"
            )
        return calls

    def test_a_missing_capability_parks_the_task_and_spawns_nothing(self, queue_dir: Path) -> None:
        lacking = type(
            "NoGuard", (RecordingBackend,), {"provides": frozenset({Capability.SKILLS})}
        )()
        task = Task(id="t1", title="t", prompt="p")
        assert self._run(queue_dir, task, lacking) == []
        state = load_state(state_path_for(queue_dir, "t1"))
        assert state.status == "deferred"
        assert state.deferred_reason is not None
        assert state.deferred_reason.startswith(NO_BACKEND_HOLD_PREFIX + "capability_missing: ")
        assert "git_guard" in state.deferred_reason
        assert is_hold_reason(state.deferred_reason)

    def test_a_task_that_needs_only_what_it_gives_is_dispatched_through_the_backend(
        self, queue_dir: Path
    ) -> None:
        lacking = type(
            "NoGuard", (RecordingBackend,), {"provides": frozenset({Capability.SKILLS})}
        )()
        task = Task(id="t2", title="t", prompt="p", needs_capabilities=["skills"])
        (call,) = self._run(queue_dir, task, lacking)
        assert call["backend"] is lacking
        assert call["claude_executable"] == "recording-cli"
