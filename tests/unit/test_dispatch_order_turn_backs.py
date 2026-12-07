"""The dispatch order puts tasks the hook turned back last (ADR-0042).

Order: priority rank; then every task the pre-dispatch hook has not turned
back since a worker last started for it before every task it has; the
turned-back ones least recently turned back first; then the task id. The
supervisor's tick, ``planned_dispatch_order`` and ``queue list
--order-by-dispatch`` must agree, since the operator reads the last two to
check the first.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    queue_runtime_dir,
    state_path_for,
    todo_dir,
)
from claude_task_runner.runner.in_flight import DispatchSlot
from claude_task_runner.runner.orchestrator import (
    dispatch_sort_key,
    planned_dispatch_order,
    tick_dispatch,
)
from claude_task_runner.supervisor.states import SupervisorState

from ._concurrency_fixtures import invoke_cli
from ._mixed_queue import add_state, add_task
from .test_priority_sort import _make_settings, _make_snapshot, _resolved

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
NOT_TURNED_BACK = datetime.min.replace(tzinfo=UTC)


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _task(task_id: str, priority: str = "normal") -> Task:
    return Task.model_validate(
        {"id": task_id, "title": task_id, "prompt": "p", "priority": priority}
    )


def _turned_back(task_id: str, at: datetime | None) -> TaskState:
    return TaskState(task_id=task_id, status="deferred", last_turned_back_at=at)


class TestSortKey:
    def test_never_turned_back(self) -> None:
        assert dispatch_sort_key(_task("a")) == (1, 0, NOT_TURNED_BACK, "a")
        assert dispatch_sort_key(_task("a"), TaskState(task_id="a")) == (1, 0, NOT_TURNED_BACK, "a")

    def test_turned_back(self) -> None:
        state = _turned_back("a", NOW)
        assert dispatch_sort_key(_task("a", "high"), state) == (0, 1, NOW, "a")

    def test_a_time_with_no_offset_is_read_as_utc(self) -> None:
        state = _turned_back("a", datetime(2026, 12, 7, 12, 0))
        assert dispatch_sort_key(_task("a"), state) == (1, 1, NOW, "a")

    def test_the_order(self) -> None:
        tasks_states = [
            (_task("n-old-turned"), _turned_back("n-old-turned", NOW - timedelta(hours=2))),
            (_task("n-new-turned"), _turned_back("n-new-turned", NOW)),
            (_task("n-never-b"), None),
            (_task("h-turned", "high"), _turned_back("h-turned", NOW)),
            (_task("n-never-a"), TaskState(task_id="n-never-a", status="failed")),
            (_task("l-never", "low"), None),
            (_task("n-tie-b"), _turned_back("n-tie-b", NOW - timedelta(hours=1))),
            (_task("n-tie-a"), _turned_back("n-tie-a", NOW - timedelta(hours=1))),
        ]
        ordered = sorted(tasks_states, key=lambda ts: dispatch_sort_key(*ts))
        assert [t.id for t, _ in ordered] == [
            "h-turned",
            "n-never-a",
            "n-never-b",
            "n-old-turned",
            "n-tie-a",
            "n-tie-b",
            "n-new-turned",
            "l-never",
        ]


def _queue_with_turn_backs(qd: Path) -> None:
    """Four eligible tasks: two the hook turned back (their cooldowns
    passed), two it never did, whose ids sort after them."""
    for task_id, turned in (
        ("a-turned-recently", NOW - timedelta(minutes=20)),
        ("b-turned-long-ago", NOW - timedelta(hours=5)),
    ):
        add_task(qd, task_id)
        add_state(
            qd,
            task_id,
            "deferred",
            deferred_reason="pre-dispatch hook deferred (exit 1): waiting",
            next_eligible_at=NOW - timedelta(minutes=1),
            last_turned_back_at=turned,
            consecutive_hook_deferrals=1,
        )
    add_task(qd, "y-never")
    add_task(qd, "z-never")


def _tick_order(qd: Path, cap: int) -> list[str]:
    """The order one tick starts dispatch threads in, the dispatcher stubbed."""
    order: list[str] = []
    real_start = threading.Thread.start

    def record(self: threading.Thread) -> None:
        if self.name.startswith("dispatch-"):
            order.append(self.name.removeprefix("dispatch-"))
        real_start(self)

    in_flight: dict[str, DispatchSlot] = {}
    with (
        patch("claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", return_value=None),
        patch.object(threading.Thread, "start", record),
    ):
        tick_dispatch(
            queue_dir=qd,
            settings=_make_settings(initial=cap, max_c=cap),
            clock=_Clock(),
            snapshot=_make_snapshot(SupervisorState.DISPATCHING),
            in_flight_slots=in_flight,
            accounts=_resolved(cap=cap),
        )
        for slot in in_flight.values():
            slot.thread.join(timeout=2)
    return order


class _Clock:
    def now(self) -> datetime:
        return NOW


EXPECTED = ["y-never", "z-never", "b-turned-long-ago", "a-turned-recently"]


class TestEveryViewAgrees:
    def test_the_tick_dispatches_never_turned_back_first(self, queue_dir: Path) -> None:
        _queue_with_turn_backs(queue_dir)
        assert _tick_order(queue_dir, cap=4) == EXPECTED

    def test_with_two_slots_the_turned_back_wait(self, queue_dir: Path) -> None:
        _queue_with_turn_backs(queue_dir)
        assert _tick_order(queue_dir, cap=2) == ["y-never", "z-never"]

    def test_planned_order_matches_the_tick(self, queue_dir: Path) -> None:
        _queue_with_turn_backs(queue_dir)
        states: dict[str, TaskState | None] = {}
        planned = [t.id for t in planned_dispatch_order(queue_dir, states)]
        assert planned == EXPECTED == _tick_order(queue_dir, cap=4)
        assert states["y-never"] is None
        assert states["b-turned-long-ago"] is not None

    def test_a_state_that_does_not_load_orders_as_never_turned_back(
        self, queue_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _queue_with_turn_backs(queue_dir)
        state_path_for(queue_dir, "a-turned-recently").write_text("not: [yaml", encoding="utf-8")
        planned = [t.id for t in planned_dispatch_order(queue_dir)]
        assert planned == ["a-turned-recently", "y-never", "z-never", "b-turned-long-ago"]
        assert any(
            "ordering task a-turned-recently as never turned back" in r.getMessage()
            for r in caplog.records
        )

    def test_queue_list_shows_the_order_and_its_key(self, queue_dir: Path) -> None:
        _queue_with_turn_backs(queue_dir)
        result = invoke_cli(
            ["queue", "list", "--queue", str(queue_dir), "--json", "--order-by-dispatch"]
        )
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["tasks"]
        assert [(r["id"], r["dispatch_rank"], r["sort_key"]) for r in rows] == [
            ("y-never", 1, [1, 0, None, "y-never"]),
            ("z-never", 2, [1, 0, None, "z-never"]),
            ("b-turned-long-ago", 3, [1, 1, "2026-12-07T07:00:00+00:00", "b-turned-long-ago"]),
            ("a-turned-recently", 4, [1, 1, "2026-12-07T11:40:00+00:00", "a-turned-recently"]),
        ]
