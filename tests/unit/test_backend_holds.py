"""A task no account may take stays parked until one can (ADR-0045).

The selector parks a task with a ``deferred_reason`` and un-parks it when its hold has
cleared. A hold from the backend, for a capability or an unusable backend, must be judged
the way dispatch judges it: if the selector asked only the ``[effort_levels]`` question it
would un-park the task every tick and the dispatch backstop would park it again, for ever.
These tests run the selector over several ticks.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from claude_task_runner.backends import registry
from claude_task_runner.backends.base import RefusalCode
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.backends.registry import GROUP, BackendLoadError
from claude_task_runner.backends.routing import (
    account_filters,
    combine,
    hold_reason,
    model_refusal,
)
from claude_task_runner.capabilities import Capability
from claude_task_runner.clock import RealClock
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import ResolvedAccount, SessionSettings, Settings
from claude_task_runner.queue.schema import Task
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.effort_levels import (
    HOLD_REASON_PREFIX,
    NO_BACKEND_HOLD_PREFIX,
    is_hold_reason,
)
from claude_task_runner.runner.orchestrator import _dispatch_one_safely

from ._fake_backend import RecordingBackend, fake_entry_point

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
ORCHESTRATOR_LOGGER = "claude_task_runner.runner.orchestrator"


class PluginBackend(RecordingBackend):
    """A plugin whose capabilities the test changes between ticks."""

    name: ClassVar[str] = "plugin"
    provides: ClassVar[frozenset[Capability]] = frozenset({Capability.SKILLS})


@pytest.fixture(autouse=True)
def plugin_registered(monkeypatch: pytest.MonkeyPatch) -> Any:
    registry.reset()
    PluginBackend.provides = frozenset({Capability.SKILLS})
    entries = [
        fake_entry_point("claude", ClaudeBackend, dist="claude-task-runner"),
        fake_entry_point("plugin", PluginBackend, dist="plugin-dist"),
    ]
    monkeypatch.setattr(
        registry,
        "metadata",
        SimpleNamespace(entry_points=lambda *, group: list(entries) if group == GROUP else []),
    )
    yield
    registry.reset()


def _settings(*, accounts: list[dict[str, Any]] | None = None) -> Settings:
    data = load_defaults()
    data["accounts"] = accounts or [{"name": "p", "config_dir": "", "backend": "plugin"}]
    data["backends"] = {"plugin": {"enabled": True}}
    return Settings.model_validate(data)


def _settings_with_plugin_off() -> Settings:
    """What validation refuses at load, built the way a test or a bug could: the
    runtime check is the backstop."""
    return _settings().model_copy(update={"backends": {}})


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _task(queue_dir: Path, **fields: Any) -> Task:
    task = Task(id="t1", title="t", prompt="p", **fields)
    write_task_atomic(task, task_path_for(queue_dir, task.id))
    return task


def _tick(queue_dir: Path, settings: Settings) -> list[str]:
    """One selector pass; the ids it admits."""
    admitted = orch_mod._eligible_candidates(
        queue_dir,
        [],
        set(),
        effort_levels=settings.effort_levels,
        servable=orch_mod._servable_by(settings),
        now=NOW,
    )
    return [t.id for t in admitted]


class TestAHoldFromTheBackendStaysUntilSomeAccountCanTakeTheTask:
    def test_it_stays_parked_across_ticks_and_goes_when_the_backend_can_serve(
        self, queue_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _task(queue_dir)  # needs skills and git_guard; the plugin gives skills only
        settings = _settings()
        with caplog.at_level(logging.INFO, logger=ORCHESTRATOR_LOGGER):
            assert _tick(queue_dir, settings) == []
            first = load_state(state_path_for(queue_dir, "t1"))
            assert first.status == "deferred"
            assert first.deferred_reason is not None
            assert first.deferred_reason.startswith(NO_BACKEND_HOLD_PREFIX)
            assert "git_guard" in first.deferred_reason
            for _ in range(3):
                assert _tick(queue_dir, settings) == []
            assert load_state(state_path_for(queue_dir, "t1")) == first

            # Parked once, never un-parked in between.
            messages = [r.getMessage() for r in caplog.records if r.name == ORCHESTRATOR_LOGGER]
            assert sum("parking task t1" in m for m in messages) == 1
            assert not [m for m in messages if "un-parked" in m]

            # The configuration changes so that some account can serve it.
            PluginBackend.provides = frozenset(Capability)
            assert _tick(queue_dir, settings) == ["t1"]
        released = load_state(state_path_for(queue_dir, "t1"))
        assert (released.status, released.deferred_reason) == ("pending", None)
        assert any("un-parked" in r.getMessage() for r in caplog.records)

    def test_a_task_that_needs_less_is_admitted_at_once(self, queue_dir: Path) -> None:
        _task(queue_dir, needs_capabilities=["skills"])
        assert _tick(queue_dir, _settings()) == ["t1"]

    def test_one_account_that_can_is_enough(self, queue_dir: Path) -> None:
        _task(queue_dir)
        settings = _settings(
            accounts=[
                {"name": "p", "config_dir": "", "backend": "plugin"},
                {"name": "native", "config_dir": "", "backend": "claude"},
            ]
        )
        assert _tick(queue_dir, settings) == ["t1"]

    def test_the_pair_hold_keeps_the_text_it_always_had(self, queue_dir: Path) -> None:
        _task(queue_dir, model="no-such-model-zz")
        assert _tick(queue_dir, _settings()) == []
        reason = load_state(state_path_for(queue_dir, "t1")).deferred_reason
        assert reason is not None and reason.startswith(HOLD_REASON_PREFIX)
        assert reason == hold_reason(
            Task(id="t1", title="t", prompt="p", model="no-such-model-zz"), _settings()
        )

    def test_routing_never_picks_an_account_that_may_not_take_the_task(self) -> None:
        # With the plugin lacking git_guard, only the native account may take it, so the
        # dispatch backstop cannot refuse what the selector admitted.
        settings = _settings(
            accounts=[
                {"name": "p", "config_dir": "", "backend": "plugin"},
                {"name": "native", "config_dir": "", "backend": "claude"},
            ]
        )
        serves, rank = account_filters(Task(id="t1", title="t", prompt="p"), settings)
        assert serves is not None and rank is not None
        assert serves(ResolvedAccount(name="native", config_dir="")) is None
        refusal = serves(ResolvedAccount(name="p", config_dir=""))
        assert refusal is not None and refusal.code is RefusalCode.CAPABILITY_MISSING

    def test_a_queue_of_claude_accounts_gets_no_filter_and_no_servable_check(self) -> None:
        settings = _settings(accounts=[{"name": "a", "config_dir": "", "backend": "claude"}])
        assert account_filters(Task(id="t1", title="t", prompt="p"), settings) == (None, None)
        assert orch_mod._servable_by(settings) is None


class TestABackendThatCannotBeUsed:
    """Off, or not loadable: a typed refusal on every path, never an exception."""

    def test_the_selector_holds_the_task_and_releases_it_when_the_backend_is_on(
        self, queue_dir: Path
    ) -> None:
        PluginBackend.provides = frozenset(Capability)
        _task(queue_dir)
        off = _settings_with_plugin_off()
        assert _tick(queue_dir, off) == []
        reason = load_state(state_path_for(queue_dir, "t1")).deferred_reason
        assert reason is not None
        assert reason.startswith(NO_BACKEND_HOLD_PREFIX + "backend 'plugin' is off")
        assert _tick(queue_dir, off) == []
        assert _tick(queue_dir, _settings()) == ["t1"]

    def test_the_dispatch_thread_parks_it_with_a_typed_reason(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = _task(queue_dir)
        off = _settings_with_plugin_off()
        settings = SimpleNamespace(
            effort_levels=off.effort_levels,
            session=SessionSettings(max_resume_attempts=3),
            task_caps=SimpleNamespace(),
            hooks=SimpleNamespace(),
            failure_classifier=None,
            dispatch=SimpleNamespace(),
            accounts=off.accounts,
            backends=off.backends,
        )
        calls: list[Any] = []
        monkeypatch.setattr(dispatcher_mod, "dispatch", lambda **kw: calls.append(kw))
        _dispatch_one_safely(task, queue_dir, settings, RealClock(), "claude", "", None, "p")  # type: ignore[arg-type]
        assert calls == []
        state = load_state(state_path_for(queue_dir, "t1"))
        assert state.status == "deferred"
        assert state.deferred_reason == (
            NO_BACKEND_HOLD_PREFIX
            + "backend 'plugin' is off: set enabled = true in [backends.plugin]"
        )
        assert is_hold_reason(state.deferred_reason)

    def test_the_effort_check_gives_a_typed_refusal(self) -> None:
        off = _settings_with_plugin_off()
        refusal = model_refusal("claude-opus-5-5", "high", off)
        assert refusal is not None
        assert refusal.code is RefusalCode.BACKEND_UNAVAILABLE
        assert "backend 'plugin' is off" in refusal.detail

    def test_an_account_that_is_not_configured_is_an_error_not_claude(self) -> None:
        from claude_task_runner.backends.routing import backend_of

        with pytest.raises(BackendLoadError, match=r"no account named 'ghost'"):
            backend_of(_settings(), "ghost")


class TestSeveralRefusals:
    def test_agreeing_refusals_keep_their_code(self) -> None:
        from claude_task_runner.backends.base import Refusal

        got = combine(
            [
                ("a", Refusal(RefusalCode.CAPABILITY_MISSING, "x")),
                ("b", Refusal(RefusalCode.CAPABILITY_MISSING, "y")),
            ]
        )
        assert (got.code, got.detail) == (RefusalCode.CAPABILITY_MISSING, "a: x; b: y")

    def test_different_refusals_do_not_claim_the_first_ones_code(self) -> None:
        from claude_task_runner.backends.base import Refusal

        got = combine(
            [
                ("a", Refusal(RefusalCode.MODEL_UNSUPPORTED, "x")),
                ("b", Refusal(RefusalCode.BACKEND_UNAVAILABLE, "y")),
            ]
        )
        assert got.code is RefusalCode.NO_ACCOUNT_SERVES
        assert got.detail == "a: x; b: y"

    def test_one_refusal_is_returned_as_it_is(self) -> None:
        from claude_task_runner.backends.base import Refusal

        only = Refusal(RefusalCode.EFFORT_UNSUPPORTED, "z")
        assert combine([("a", only)]) is only
