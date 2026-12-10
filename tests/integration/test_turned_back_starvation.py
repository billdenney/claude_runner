"""Tasks the pre-dispatch hook turns back no longer starve a ready task (ADR-0042).

The live queue on 2026-12-07: 35 tasks the hook turned back sorted before
the ready ones, 2 slots were free, a tick came every 60 s and a turned-back
task was tried again after 900 s. A dispatch's slot is taken until the next
tick reaps it, so one pass over the 35 took 18 ticks, longer than the
cooldown: the first of them came round again before the pass reached the
ready tasks, which never got a slot.

These tests drive that queue through the supervisor's own tick
(:func:`orchestrator.tick_dispatch`) and sleep (:func:`daemon.sleep_between_ticks`)
on a fake clock, with a real hook and the fake ``claude``. After each dispatch
step, a tick's or a refill pass's, every dispatch thread is made to end before
the sleep looks for refill requests, so which pass dispatches what is the same
on every run. The sleep looks before its first slice, so without that a pass
could start when only one of a pair of dispatches had asked for it: it waits
for that one, finds one slot free and dispatches one task, which is the
supervisor working as designed but leaves how many tasks a tick dispatches to
how fast the hooks ran.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.schema import Task
from claude_task_runner.queue.store import (
    queue_runtime_dir,
    task_path_for,
    todo_dir,
    write_task_atomic,
)
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.in_flight import DispatchSlot
from claude_task_runner.runner.turn_backs import TurnBackLog
from claude_task_runner.supervisor import daemon as daemon_mod
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor.states import (
    AccountState,
    SupervisorSnapshot,
    SupervisorState,
)

SHIM_PATH = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"
START = datetime(2026, 12, 7, 5, 20, tzinfo=UTC)
POLL_S = 60
BOUNCE = [f"bounce-{i:02d}" for i in range(1, 36)]
"""35 tasks the hook turns back, whose ids sort before the ready task's."""

TURN_BACK_EVERYTHING_BUT_READY = (
    'shell:case "$TASK_ID" in ready) exit 0;; '
    '*) echo "DEFERRED: $TASK_ID awaits a trim" >&2; exit 1;; esac'
)


def _is_held(task_id: str) -> bool:
    """Whether the hold-up hook holds ``task_id``: the first of each pair of
    dispatches (the odd ids; ``ready`` is not held)."""
    return task_id != "ready" and task_id[-1] in "13579"


def hold_odd_ones_hook(hold_dir: Path) -> str:
    """The turn-back-everything hook, except that a held task's hook (see
    :func:`_is_held`) marks that it started and then waits for the file
    ``release`` in ``hold_dir``."""
    return (
        'shell:case "$TASK_ID" in ready) exit 0;; '
        f'*[13579]) : > "{hold_dir}/$TASK_ID.started"; '
        f'until [ -e "{hold_dir}/release" ]; do sleep 0.01; done; '
        'echo "DEFERRED: $TASK_ID awaits a trim" >&2; exit 1;; '
        '*) echo "DEFERRED: $TASK_ID awaits a trim" >&2; exit 1;; esac'
    )


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.at = now

    def now(self) -> datetime:
        return self.at


class _Supervisor:
    """The tick and the sleep of :func:`daemon.start_daemon`, on a fake clock."""

    def __init__(
        self, queue_dir: Path, settings: Settings, *, hold_dir: Path | None = None
    ) -> None:
        self.queue_dir = queue_dir
        self.settings = settings
        self.hold_dir = hold_dir
        self.clock = _Clock(START)
        self.slots: dict[str, DispatchSlot] = {}
        self.turn_backs = TurnBackLog(window=10_000)
        self.state_path = persist_mod.supervisor_state_path(queue_dir)
        self.snapshot = SupervisorSnapshot(
            state=SupervisorState.DISPATCHING,
            since=START,
            accounts={
                "default": AccountState(state=SupervisorState.DISPATCHING, since=START),
            },
        )
        self.dispatched_by_tick: list[list[str]] = []

    def _join_all(self) -> None:
        for slot in list(self.slots.values()):
            slot.thread.join(timeout=30)
            assert not slot.thread.is_alive(), "a dispatch thread did not end within 30 s"

    def _hold_up(self, hold_dir: Path) -> None:
        """The supervisor's thread is held up, as a loaded machine does by
        chance, at the point where the first of each pair of hooks has ended
        and the second has not: every hook that is not held ends, and every
        held one has started and waits. Nothing is timed; the asserts say
        that this state was reached."""
        waiting = []
        for task_id, slot in self.slots.items():
            if _is_held(task_id) and slot.thread.is_alive():
                waiting.append(task_id)
            else:
                slot.thread.join(timeout=30)
                assert not slot.thread.is_alive(), f"{task_id} did not end within 30 s"
        for task_id in waiting:
            marker = hold_dir / f"{task_id}.started"
            for _ in range(3000):
                if marker.exists():
                    break
                self.slots[task_id].thread.join(timeout=0.01)
            assert marker.exists(), f"the hook of {task_id} did not start"
            assert self.slots[task_id].thread.is_alive(), f"the hook of {task_id} ended unheld"
        (hold_dir / "release").touch()

    def _dispatch_step_done(self) -> None:
        """After a dispatch step: with ``hold_dir``, the supervisor's thread
        is held up first (:meth:`_hold_up`); then every dispatch thread ends,
        so that each one has asked for its refill pass before the sleep
        looks."""
        if self.hold_dir is not None:
            self._hold_up(self.hold_dir)
        self._join_all()
        if self.hold_dir is not None:
            (self.hold_dir / "release").unlink()

    def _slice(self, seconds: float) -> None:
        """One slice of the sleep: every dispatch thread ends, then the clock moves."""
        self._join_all()
        self.clock.at += timedelta(seconds=seconds)

    def tick(self) -> list[str]:
        """One tick: its dispatch step, then the sleep with its refill passes.
        Returns the tasks dispatched during it, in order."""
        before = len(self.turn_backs.recent())
        self.before_each_selection()
        daemon_mod.answer_refill_requests(self.turn_backs, self.slots)
        self.snapshot = orch_mod.tick_dispatch(
            queue_dir=self.queue_dir,
            settings=self.settings,
            clock=self.clock,
            snapshot=self.snapshot,
            in_flight_slots=self.slots,
            claude_executable=self.settings.claude.executable,
            turn_backs=self.turn_backs,
        )
        self._dispatch_step_done()
        self.snapshot = daemon_mod.sleep_between_ticks(
            wakeup_at=None,
            settings=self.settings,
            clock=self.clock,
            snapshot=self.snapshot,
            wake_flag={"pending": False},
            stopping=lambda: False,
            turn_backs=self.turn_backs,
            run_pass=self._refill_pass,
            slice_sleep=self._slice,
        )
        self._join_all()
        dispatched = [d.task_id for d in self.turn_backs.recent()[before:]]
        self.dispatched_by_tick.append(dispatched)
        return dispatched

    def before_each_selection(self) -> None:
        """What changes in the queue before each selection; nothing here."""

    def _refill_pass(self, snapshot: SupervisorSnapshot) -> SupervisorSnapshot:
        self.before_each_selection()
        snapshot = daemon_mod.run_refill_pass(
            snapshot,
            queue_dir=self.queue_dir,
            settings=self.settings,
            clock=self.clock,
            in_flight_slots=self.slots,
            turn_backs=self.turn_backs,
            state_path=self.state_path,
        )
        self._dispatch_step_done()
        return snapshot

    def tick_until(self, task_id: str, limit: int) -> int:
        """Tick until ``task_id`` is dispatched; the tick it was, or 0."""
        for n in range(1, limit + 1):
            if task_id in self.tick():
                return n
        return 0


@pytest.fixture
def queue_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith("SHIM_"):
            monkeypatch.delenv(key)
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _settings(queue_dir: Path, tmp_path: Path, hook: str, refills: int) -> Settings:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "runner-account.toml").write_text("[concurrency]\nmax_concurrency = 2\n")
    toml = queue_dir / "claude_runner.toml"
    toml.write_text(
        f'[claude]\nexecutable = "{SHIM_PATH}"\n\n'
        f'[[accounts]]\nname = "default"\nconfig_dir = "{config_dir}"\n\n'
        f"[usage]\npoll_interval_s = {POLL_S}\n\n"
        f"[hooks]\npre_dispatch_command = '{hook}'\npre_dispatch_timeout_s = 30\n\n"
        f"[dispatch]\nrefill_passes_per_tick = {refills}\n",
        encoding="utf-8",
    )
    return load_settings(toml)


def _add(queue_dir: Path, *task_ids: str) -> None:
    for task_id in task_ids:
        task = Task(id=task_id, title=task_id, prompt="p", working_dir=None)
        write_task_atomic(task, task_path_for(queue_dir, task_id))


class TestStarvation:
    def test_the_ready_task_dispatches_at_the_third_tick(
        self, queue_dir: Path, tmp_path: Path
    ) -> None:
        """Default settings: each tick and its five refill passes start two
        dispatches each, 12 a tick, so the ready task, 36th in line, goes in
        the last pass of the third tick."""
        settings = _settings(queue_dir, tmp_path, TURN_BACK_EVERYTHING_BUT_READY, refills=5)
        _add(queue_dir, *BOUNCE, "ready")
        supervisor = _Supervisor(queue_dir, settings)

        assert supervisor.tick_until("ready", limit=40) == 3
        assert supervisor.dispatched_by_tick == [
            BOUNCE[0:12],
            BOUNCE[12:24],
            [*BOUNCE[24:35], "ready"],
        ]
        assert [d.turned_back for d in supervisor.turn_backs.recent()] == [True] * 35 + [False]

    def test_a_supervisor_held_up_between_the_ends_of_a_pair_changes_nothing(
        self, queue_dir: Path, tmp_path: Path
    ) -> None:
        """What a loaded machine does by chance, done on purpose: after each
        dispatch step the supervisor's thread stands still at the point where
        the first hook of the pair has ended and asked for a refill pass, and
        the second is held. Then the second is let go. The passes, and what
        each dispatches, are what they are when both end together."""
        hold_dir = tmp_path / "hold"
        hold_dir.mkdir()
        settings = _settings(queue_dir, tmp_path, hold_odd_ones_hook(hold_dir), refills=5)
        _add(queue_dir, *BOUNCE, "ready")
        supervisor = _Supervisor(queue_dir, settings, hold_dir=hold_dir)

        assert supervisor.tick_until("ready", limit=40) == 3
        assert supervisor.dispatched_by_tick == [
            BOUNCE[0:12],
            BOUNCE[12:24],
            [*BOUNCE[24:35], "ready"],
        ]
        assert sorted(p.name for p in hold_dir.glob("*.started")) == sorted(
            f"{task_id}.started" for task_id in BOUNCE if _is_held(task_id)
        )

    def test_without_refills_the_order_alone_dispatches_it_at_tick_18(
        self, queue_dir: Path, tmp_path: Path
    ) -> None:
        """Two dispatches a tick. At tick 16 the first two turned-back tasks
        are past their 900 s cooldown, but they now sort after every task
        the hook has not turned back, so the pass goes on to the end:
        bounce-35 and the ready task at tick 18. With the order by id alone,
        tick 16 went back to bounce-01."""
        settings = _settings(queue_dir, tmp_path, TURN_BACK_EVERYTHING_BUT_READY, refills=0)
        _add(queue_dir, *BOUNCE, "ready")
        supervisor = _Supervisor(queue_dir, settings)

        assert supervisor.tick_until("ready", limit=40) == 18
        assert supervisor.dispatched_by_tick[15] == ["bounce-31", "bounce-32"]
        assert supervisor.dispatched_by_tick[17] == ["bounce-35", "ready"]

    def test_a_queue_that_is_all_turned_back_drains_and_goes_quiet(
        self, queue_dir: Path, tmp_path: Path
    ) -> None:
        """Every task turned back: three ticks try all 35, then no task is
        eligible and no refill pass starts anything until the cooldowns pass."""
        settings = _settings(queue_dir, tmp_path, TURN_BACK_EVERYTHING_BUT_READY, refills=5)
        _add(queue_dir, *BOUNCE)
        supervisor = _Supervisor(queue_dir, settings)

        assert [len(supervisor.tick()) for _ in range(6)] == [12, 12, 11, 0, 0, 0]


class _Flapping(_Supervisor):
    """Something rewrites ``flapper`` before every selection."""

    def __init__(self, queue_dir: Path, settings: Settings, flapper: Path) -> None:
        super().__init__(queue_dir, settings)
        self.flapper = flapper
        self.writes = 0

    def before_each_selection(self) -> None:
        self.writes += 1
        self.flapper.write_text(f"write {self.writes}\n", encoding="utf-8")


class TestSpinGuard:
    def test_a_hold_released_at_every_check_is_capped_per_tick(
        self, queue_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A task on hold for a file that changes before every selection is
        released at every one, so each pass dispatches it again and the hook
        holds it again. The cap on refill passes stops that at the tick and
        its five passes, six dispatches a tick, with one WARNING each."""
        flapper = queue_dir / "flapper"
        hook = f'shell:echo "BLOCKED_ON: {flapper}"; echo "waits on the flapper" >&2; exit 66'
        settings = _settings(queue_dir, tmp_path, hook, refills=5)
        _add(queue_dir, "spinner")
        supervisor = _Flapping(queue_dir, settings, flapper)

        with caplog.at_level(logging.WARNING, logger="claude_task_runner.supervisor.daemon"):
            assert [len(supervisor.tick()) for _ in range(2)] == [6, 6]
        assert [r.getMessage() for r in caplog.records] == [
            "the pre-dispatch hook turned back the dispatches of all 5 refill passes since "
            "the last tick ([dispatch].refill_passes_per_tick); the next tick dispatches again"
        ] * 2
