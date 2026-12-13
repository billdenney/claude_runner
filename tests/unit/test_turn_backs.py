"""runner.turn_backs.TurnBackLog: recent dispatches and refill requests."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from claude_task_runner.runner.turn_backs import RECENT_DISPATCH_WINDOW, TurnBackLog
from claude_task_runner.supervisor.states import RecentDispatch

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _at(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


def test_the_window_is_fifty() -> None:
    assert RECENT_DISPATCH_WINDOW == 50


def test_a_turn_back_marks_the_latest_dispatch_of_its_task_and_asks_for_a_refill() -> None:
    log = TurnBackLog()
    log.note_dispatch("a", _at(0))
    log.note_dispatch("b", _at(1))
    log.note_dispatch("a", _at(2))
    assert not log.refill_requested()

    log.note_turned_back("a")

    assert log.recent() == [
        RecentDispatch(task_id="a", at=_at(0)),
        RecentDispatch(task_id="b", at=_at(1)),
        RecentDispatch(task_id="a", at=_at(2), turned_back=True),
    ]
    assert log.refill_requested()
    assert log.take_refill() == ["a"]
    assert not log.refill_requested()
    assert log.take_refill() == []


def test_each_turn_back_is_handed_over_in_order() -> None:
    log = TurnBackLog()
    for task_id in ("a", "b", "c"):
        log.note_dispatch(task_id, NOW)
    log.note_turned_back("c")
    log.note_turned_back("a")
    assert log.take_refill() == ["c", "a"]
    assert [d.turned_back for d in log.recent()] == [True, False, True]


def test_an_unrecorded_task_still_asks_for_a_refill() -> None:
    log = TurnBackLog()
    log.note_dispatch("a", NOW)
    log.note_turned_back("ghost")
    assert log.recent() == [RecentDispatch(task_id="a", at=NOW)]
    assert log.take_refill() == ["ghost"]


def test_the_window_keeps_the_newest() -> None:
    log = TurnBackLog(window=3)
    for i in range(5):
        log.note_dispatch(f"t{i}", _at(i))
    assert [d.task_id for d in log.recent()] == ["t2", "t3", "t4"]


def test_seeded_from_the_last_snapshot() -> None:
    seed = [RecentDispatch(task_id=f"t{i}", at=_at(i), turned_back=i % 2 == 0) for i in range(4)]
    log = TurnBackLog(seed, window=3)
    assert log.recent() == seed[1:]
    assert not log.refill_requested()


def test_a_dispatch_noted_while_a_report_is_being_recorded_waits_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tick notes a dispatch at the moment a dispatch thread's report is half recorded.

    ``note_turned_back`` finds the entry's index, copies the entry marked, and writes the copy
    back at that index. A dispatch noted in between would shift the window and the copy would
    land on its neighbour, losing an entry. The test makes the tick's call happen exactly there,
    from another thread: under the lock it waits for the report and lands after it."""
    log = TurnBackLog(window=2)
    log.note_dispatch("a", NOW)
    log.note_dispatch("b", NOW)
    noted: list[threading.Thread] = []
    real_model_copy = RecentDispatch.model_copy

    def copy_while_the_tick_notes(self: RecentDispatch, **kwargs: Any) -> RecentDispatch:
        tick = threading.Thread(target=log.note_dispatch, args=("c", NOW))
        tick.start()
        tick.join(timeout=0.5)  # under the lock it cannot finish until this report has
        noted.append(tick)
        return real_model_copy(self, **kwargs)

    monkeypatch.setattr(RecentDispatch, "model_copy", copy_while_the_tick_notes)
    log.note_turned_back("b")
    noted[0].join(timeout=5)
    assert not noted[0].is_alive()
    assert log.recent() == [
        RecentDispatch(task_id="b", at=NOW, turned_back=True),
        RecentDispatch(task_id="c", at=NOW),
    ]
    assert log.take_refill() == ["b"]


def test_threads_can_report_while_the_tick_notes() -> None:
    log = TurnBackLog(window=1000)
    for i in range(200):
        log.note_dispatch(f"t{i}", NOW)
    threads = [threading.Thread(target=log.note_turned_back, args=(f"t{i}",)) for i in range(200)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(log.take_refill()) == sorted(f"t{i}" for i in range(200))
    assert all(d.turned_back for d in log.recent())
