"""The supervisor's refill passes between ticks (ADR-0042).

A dispatch the pre-dispatch hook turns back frees its slot within seconds.
The sleep after a tick wakes for it and runs a refill pass, then sleeps on
until the time it was first due, so the next tick keeps its time. Passes are
capped per tick (``[dispatch].refill_passes_per_tick``), wait for a stop,
drain or other wake, and a pass that raises ends them until the next tick.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.store import queue_runtime_dir, todo_dir
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.in_flight import DispatchSlot
from claude_task_runner.runner.turn_backs import TurnBackLog
from claude_task_runner.supervisor import daemon as daemon_mod
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor.daemon import (
    answer_refill_requests,
    run_refill_pass,
    sleep_between_ticks,
    start_daemon,
)
from claude_task_runner.supervisor.states import (
    RecentDispatch,
    SupervisorSnapshot,
    SupervisorState,
)
from claude_task_runner.usage.models import UsageReading, WindowReading
from claude_task_runner.usage.source import FakeUsageSource

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
DAEMON_LOGGER = "claude_task_runner.supervisor.daemon"


def _settings(refills: int = 5, poll_s: float = 60.0) -> Settings:
    base = load_settings(None)
    return base.model_copy(
        update={
            "usage": base.usage.model_copy(update={"poll_interval_s": poll_s}),
            "dispatch": base.dispatch.model_copy(update={"refill_passes_per_tick": refills}),
        }
    )


def _snapshot(marker: str = "tick") -> SupervisorSnapshot:
    return SupervisorSnapshot(
        state=SupervisorState.DISPATCHING, since=NOW, last_drift_message=marker
    )


class _World:
    """A fake clock, the slices slept, and the passes run."""

    def __init__(self, turn_backs: TurnBackLog, *, turn_back_per_pass: bool = False) -> None:
        self.clock = FakeClock(NOW)
        self.turn_backs = turn_backs
        self.slices: list[float] = []
        self.passes: list[datetime] = []
        self.turn_back_per_pass = turn_back_per_pass
        self.on_first_slice: list[str] = []

    def slice_sleep(self, seconds: float) -> None:
        if not self.slices:
            for task_id in self.on_first_slice:
                self.turn_backs.note_turned_back(task_id)
        self.slices.append(seconds)
        self.clock.advance(seconds)

    def run_pass(self, snapshot: SupervisorSnapshot) -> SupervisorSnapshot:
        answer_refill_requests(self.turn_backs, {})
        self.passes.append(self.clock.now())
        if self.turn_back_per_pass:
            self.turn_backs.note_turned_back("again")
        return _snapshot(f"pass {len(self.passes)}")

    def sleep(
        self,
        settings: Settings,
        *,
        wakeup_at: datetime | None = None,
        wake: bool = False,
        stopping: bool = False,
    ) -> SupervisorSnapshot:
        return sleep_between_ticks(
            wakeup_at=wakeup_at,
            settings=settings,
            clock=self.clock,
            snapshot=_snapshot(),
            wake_flag={"pending": wake},
            stopping=lambda: stopping,
            turn_backs=self.turn_backs,
            run_pass=self.run_pass,
            slice_sleep=self.slice_sleep,
        )


class TestSleepBetweenTicks:
    def test_no_turn_back_sleeps_the_interval_with_no_pass(self) -> None:
        world = _World(TurnBackLog())
        assert world.sleep(_settings()) == _snapshot()
        assert world.passes == []
        assert world.clock.now() == NOW + timedelta(seconds=60)
        assert len(world.slices) == 120

    def test_a_turn_back_runs_one_pass_and_the_tick_keeps_its_time(self) -> None:
        world = _World(TurnBackLog())
        world.on_first_slice = ["a", "b"]
        assert world.sleep(_settings()) == _snapshot("pass 1")
        assert world.passes == [NOW + timedelta(seconds=0.5)]
        assert world.clock.now() == NOW + timedelta(seconds=60)
        assert not world.turn_backs.refill_requested()

    def test_a_request_made_during_the_tick_runs_a_pass_at_once(self) -> None:
        log = TurnBackLog()
        log.note_turned_back("a")
        world = _World(log)
        world.sleep(_settings())
        assert world.passes == [NOW]

    def test_passes_are_capped_with_one_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        log = TurnBackLog()
        log.note_turned_back("a")
        world = _World(log, turn_back_per_pass=True)
        with caplog.at_level(logging.WARNING, logger=DAEMON_LOGGER):
            assert world.sleep(_settings(refills=3)) == _snapshot("pass 3")
        assert world.passes == [NOW, NOW, NOW]
        assert world.clock.now() == NOW + timedelta(seconds=60)
        assert [r.getMessage() for r in caplog.records] == [
            "the pre-dispatch hook turned back the dispatches of all 3 refill passes since "
            "the last tick ([dispatch].refill_passes_per_tick); the next tick dispatches again"
        ]
        # The request left when the passes ran out is the next tick's.
        assert log.refill_requested()

    def test_zero_passes_turns_refills_off_without_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        log = TurnBackLog()
        log.note_turned_back("a")
        world = _World(log)
        with caplog.at_level(logging.WARNING, logger=DAEMON_LOGGER):
            assert world.sleep(_settings(refills=0)) == _snapshot()
        assert world.passes == []
        assert world.clock.now() == NOW + timedelta(seconds=60)
        assert caplog.records == []

    @pytest.mark.parametrize("how", ["wake", "stopping"])
    def test_a_stop_or_drain_runs_no_pass(self, how: str) -> None:
        log = TurnBackLog()
        log.note_turned_back("a")
        world = _World(log)
        world.sleep(_settings(), wake=how == "wake", stopping=how == "stopping")
        assert world.passes == []
        if how == "wake":
            assert world.slices == []

    def test_a_due_tick_runs_no_pass(self) -> None:
        log = TurnBackLog()
        log.note_turned_back("a")
        world = _World(log)
        world.sleep(_settings(), wakeup_at=NOW - timedelta(seconds=1))
        assert (world.passes, world.slices) == ([], [])

    def test_a_pass_that_raises_ends_the_passes(self, caplog: pytest.LogCaptureFixture) -> None:
        log = TurnBackLog()
        log.note_turned_back("a")
        world = _World(log)

        def boom(_snapshot: SupervisorSnapshot) -> SupervisorSnapshot:
            log.note_turned_back("b")
            raise RuntimeError("selector broke")

        with caplog.at_level(logging.ERROR, logger=DAEMON_LOGGER):
            result = sleep_between_ticks(
                wakeup_at=None,
                settings=_settings(),
                clock=world.clock,
                snapshot=_snapshot(),
                wake_flag={"pending": False},
                stopping=lambda: False,
                turn_backs=log,
                run_pass=boom,
                slice_sleep=world.slice_sleep,
            )
        assert result == _snapshot()
        assert world.clock.now() == NOW + timedelta(seconds=60)
        assert [r.getMessage() for r in caplog.records] == [
            "refill pass failed; the next tick dispatches as usual"
        ]


class TestRefillPass:
    def test_waits_for_the_turned_back_threads_then_dispatches_and_saves(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qd = tmp_path / "q"
        qd.mkdir()
        queue_runtime_dir(qd)
        log = TurnBackLog()
        log.note_dispatch("a", NOW)
        finish = threading.Event()
        thread = threading.Thread(target=finish.wait, args=(5,))
        thread.start()
        slots = {"a": DispatchSlot(task_id="a", account="default", started_at=NOW, thread=thread)}
        log.note_turned_back("a")
        # The thread ends only after the pass has begun, so only the pass's own join can
        # have it ended by the time the dispatch step runs.
        releaser = threading.Timer(0.2, finish.set)
        releaser.start()
        seen: dict[str, Any] = {}

        def fake_tick(**kw: Any) -> SupervisorSnapshot:
            seen.update(kw)
            seen["alive"] = thread.is_alive()
            kw["turn_backs"].note_dispatch("b", NOW)
            return kw["snapshot"]

        monkeypatch.setattr(orch_mod, "tick_dispatch", fake_tick)
        state_path = persist_mod.supervisor_state_path(qd)
        try:
            out = run_refill_pass(
                _snapshot(),
                queue_dir=qd,
                settings=_settings(),
                clock=FakeClock(NOW),
                in_flight_slots=slots,
                turn_backs=log,
                state_path=state_path,
            )
        finally:
            releaser.cancel()
            finish.set()
            thread.join()
        assert seen["alive"] is False
        assert seen["in_flight_slots"] is slots
        assert seen["turn_backs"] is log
        expected = [
            RecentDispatch(task_id="a", at=NOW, turned_back=True),
            RecentDispatch(task_id="b", at=NOW),
        ]
        assert out.recent_dispatches == expected
        saved = persist_mod.load(state_path)
        assert saved is not None
        assert saved.recent_dispatches == expected
        assert not log.refill_requested()

    def test_answer_waits_for_each_requesting_thread_to_end(self) -> None:
        log = TurnBackLog()
        finish = threading.Event()
        thread = threading.Thread(target=finish.wait, args=(5,))
        thread.start()
        slots = {"a": DispatchSlot(task_id="a", account="default", started_at=NOW, thread=thread)}
        log.note_turned_back("a")
        releaser = threading.Timer(0.1, finish.set)
        releaser.start()
        try:
            answer_refill_requests(log, slots)
            ended = not thread.is_alive()
        finally:
            releaser.cancel()
            finish.set()
            thread.join()
        assert ended
        assert not log.refill_requested()

    def test_answer_does_not_wait_for_a_thread_that_was_not_asked_about(self) -> None:
        log = TurnBackLog()
        finish = threading.Event()
        thread = threading.Thread(target=finish.wait, args=(5,))
        thread.start()
        slots = {"b": DispatchSlot(task_id="b", account="default", started_at=NOW, thread=thread)}
        log.note_turned_back("a")
        try:
            answer_refill_requests(log, slots)
            still_running = thread.is_alive()
        finally:
            finish.set()
            thread.join()
        assert still_running
        assert not log.refill_requested()

    def test_answer_gives_up_on_a_thread_stuck_past_the_join_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(daemon_mod, "REFILL_JOIN_TIMEOUT_S", 0.05)
        log = TurnBackLog()
        finish = threading.Event()
        thread = threading.Thread(target=finish.wait, args=(5,))
        thread.start()
        slots = {"a": DispatchSlot(task_id="a", account="default", started_at=NOW, thread=thread)}
        log.note_turned_back("a")
        started = time.monotonic()
        try:
            answer_refill_requests(log, slots)
            waited = time.monotonic() - started
            still_running = thread.is_alive()
        finally:
            finish.set()
            thread.join()
        assert still_running
        assert 0.04 <= waited < 2.0

    def test_answer_skips_a_task_with_no_slot(self) -> None:
        log = TurnBackLog()
        log.note_turned_back("gone")
        answer_refill_requests(log, {})
        assert not log.refill_requested()


def _reading(captured_at: datetime) -> UsageReading:
    return UsageReading(
        captured_at=captured_at,
        five_hour=WindowReading(
            utilization_pct=10, resets_at_raw="x", resets_at=captured_at + timedelta(hours=5)
        ),
        seven_day=WindowReading(
            utilization_pct=10, resets_at_raw="x", resets_at=captured_at + timedelta(days=7)
        ),
    )


def test_the_daemon_saves_its_recent_dispatches_and_reloads_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each tick's snapshot carries the turn-back log's dispatches, and a
    restarted supervisor starts its log from them."""
    monkeypatch.setattr(
        "claude_task_runner.supervisor.pidfile.global_lock_path",
        lambda: tmp_path / "test_global.lock",
    )
    monkeypatch.setattr(daemon_mod, "sleep_for_next_poll", lambda **kw: None)
    logs: list[TurnBackLog] = []

    def fake_tick(**kw: Any) -> SupervisorSnapshot:
        log = kw["turn_backs"]
        if log not in logs:
            logs.append(log)
        log.note_dispatch(f"t{len(log.recent())}", NOW)
        return kw["snapshot"]

    monkeypatch.setattr(orch_mod, "tick_dispatch", fake_tick)
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    for _ in range(2):
        start_daemon(
            queue_dir=qd,
            settings=load_settings(None),
            source=FakeUsageSource([_reading(NOW)] * 3),
            pending_count_fn=lambda: 0,
            in_flight_count_fn=lambda: 0,
            clock=FakeClock(NOW),
            install_signal_handlers=False,
            max_ticks=2,
        )
    saved = persist_mod.load(persist_mod.supervisor_state_path(qd))
    assert saved is not None
    assert [d.task_id for d in saved.recent_dispatches] == ["t0", "t1", "t2", "t3"]
    assert len(logs) == 2
