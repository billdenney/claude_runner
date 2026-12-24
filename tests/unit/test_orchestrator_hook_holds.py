"""The selector and the holds the pre-dispatch hook asks for (ADR-0042).

An input-held or review-held task is skipped without running the hook or
taking a slot. An input hold is released, and the task admitted in the same
pass, the first tick after a file it named appears, changes or disappears;
a review hold only by ``queue release``. A read-only preview reports the
same without writing.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import AccountSettings
from claude_task_runner.queue.schema import RunRecord, Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import holds as holds_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.holds import input_hold, released, review_hold
from claude_task_runner.runner.orchestrator import _dispatch_one_safely, _eligible_candidates

from ._mixed_queue import add_task, forbid_selector_writes
from ._routing_settings import ROUTING

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
EFFORT_LEVELS = load_defaults()["effort_levels"]


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _hold_input(qd: Path, task_id: str, *paths: Path) -> TaskState:
    hold = input_hold(tuple(str(p) for p in paths), "DEFERRED: awaits", NOW - timedelta(hours=1))
    state = TaskState(
        task_id=task_id,
        status="deferred",
        hold=hold,
        deferred_reason="input hold: waiting",
        deferral_count=1,
        last_turned_back_at=NOW - timedelta(hours=1),
    )
    write_state_atomic(state, state_path_for(qd, task_id))
    return state


def _hold_review(qd: Path, task_id: str) -> TaskState:
    state = TaskState(
        task_id=task_id,
        status="deferred",
        hold=review_hold("already extracted", NOW - timedelta(days=2)),
        deferred_reason="review hold: already extracted",
    )
    write_state_atomic(state, state_path_for(qd, task_id))
    return state


def _select(qd: Path, *, read_only: bool = False) -> tuple[list[str], Counter[str]]:
    skips: Counter[str] = Counter()
    eligible = _eligible_candidates(
        qd, set(), set(), now=NOW, effort_levels=EFFORT_LEVELS, skips=skips, read_only=read_only
    )
    return [t.id for t in eligible], skips


class TestInputHold:
    def test_held_while_the_file_is_absent_with_no_write(self, queue_dir: Path) -> None:
        add_task(queue_dir, "t")
        before = _hold_input(queue_dir, "t", queue_dir / "paper.pdf")
        raw = state_path_for(queue_dir, "t").read_bytes()
        for _ in range(3):
            assert _select(queue_dir) == ([], Counter({"input_hold": 1}))
        assert state_path_for(queue_dir, "t").read_bytes() == raw
        assert load_state(state_path_for(queue_dir, "t")) == before

    @pytest.mark.parametrize("change", ["appear", "change", "disappear"])
    def test_released_and_admitted_on_a_change(
        self, queue_dir: Path, change: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        paper = queue_dir / "paper.pdf"
        if change != "appear":
            paper.write_bytes(b"<html>stub</html>")
            os.utime(paper, ns=(1_700_000_000_000_000_000,) * 2)
        add_task(queue_dir, "t")
        before = _hold_input(queue_dir, "t", paper)
        if change == "appear":
            paper.write_bytes(b"%PDF")
        elif change == "change":
            paper.write_bytes(b"%PDF-1.7 the real paper")
        else:
            paper.unlink()
        what = {"appear": "appeared", "change": "changed", "disappear": "disappeared"}[change]

        with caplog.at_level(logging.INFO, logger="claude_task_runner.runner.orchestrator"):
            assert _select(queue_dir) == (["t"], Counter())

        after = load_state(state_path_for(queue_dir, "t"))
        assert after == before.model_copy(
            update={"status": "pending", "hold": None, "deferred_reason": None}
        )
        assert f"task t: input hold released: {paper} {what}" in [
            r.getMessage() for r in caplog.records
        ]

    def test_a_touch_refreshes_the_hold_once_and_keeps_it(self, queue_dir: Path) -> None:
        paper = queue_dir / "paper.pdf"
        paper.write_bytes(b"<html>stub</html>")
        os.utime(paper, ns=(1_700_000_000_000_000_000,) * 2)
        add_task(queue_dir, "t")
        _hold_input(queue_dir, "t", paper)
        os.utime(paper, ns=(1_700_000_900_000_000_000,) * 2)

        assert _select(queue_dir) == ([], Counter({"input_hold": 1}))
        refreshed = load_state(state_path_for(queue_dir, "t"))
        assert refreshed.status == "deferred"
        assert refreshed.hold is not None
        assert refreshed.hold.inputs[0].mtime_ns == 1_700_000_900_000_000_000
        raw = state_path_for(queue_dir, "t").read_bytes()
        assert _select(queue_dir) == ([], Counter({"input_hold": 1}))
        assert state_path_for(queue_dir, "t").read_bytes() == raw

    def test_a_released_task_still_meets_the_other_gates(self, queue_dir: Path) -> None:
        """Released by the hold, then held by an unmet requires element: the
        readiness park replaces the hold and the reason."""
        paper = queue_dir / "paper.pdf"
        add_task(queue_dir, "t", requires=[{"kind": "file", "path": "other.md"}])
        _hold_input(queue_dir, "t", paper)
        paper.write_bytes(b"%PDF")
        assert _select(queue_dir) == ([], Counter({"readiness_missing_file": 1}))
        state = load_state(state_path_for(queue_dir, "t"))
        assert state.status == "deferred"
        assert state.hold is None
        assert state.deferred_reason == f"readiness hold: missing file: {queue_dir / 'other.md'}"

    def test_a_preview_admits_a_changed_hold_without_writing(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paper = queue_dir / "paper.pdf"
        add_task(queue_dir, "t")
        add_task(queue_dir, "u")
        _hold_input(queue_dir, "t", paper)
        _hold_input(queue_dir, "u", queue_dir / "still-absent.pdf")
        paper.write_bytes(b"%PDF")
        writes = forbid_selector_writes(monkeypatch)
        assert _select(queue_dir, read_only=True) == (["t"], Counter({"input_hold": 1}))
        assert writes == []

    def test_a_hold_on_a_pending_state_is_ignored(self, queue_dir: Path) -> None:
        """Only a deferred task is held; a hand edit that left a hold on a
        pending state does not keep it from dispatching."""
        add_task(queue_dir, "t")
        state = TaskState(
            task_id="t",
            status="pending",
            hold=input_hold((str(queue_dir / "x.pdf"),), "", NOW),
        )
        write_state_atomic(state, state_path_for(queue_dir, "t"))
        assert _select(queue_dir) == (["t"], Counter())


class TestAnotherWriterDuringTheCheck:
    """Checking a hold can take a while: the selector hashes a file whose stat
    moved. A ``queue release`` (or a new hold) written meanwhile must stand;
    the selector writes only while the state on disk still carries the hold
    it checked."""

    def _stub(self, queue_dir: Path) -> Path:
        paper = queue_dir / "paper.pdf"
        paper.write_bytes(b"<html>stub</html>")
        os.utime(paper, ns=(1_700_000_000_000_000_000,) * 2)
        return paper

    def _during_the_hash(
        self, monkeypatch: pytest.MonkeyPatch, queue_dir: Path, write: TaskState
    ) -> None:
        """While the selector hashes the file, ``write`` lands on disk."""
        real = holds_mod._sha256

        def slow_hash(path: str) -> tuple[str | None, str | None]:
            write_state_atomic(write, state_path_for(queue_dir, write.task_id))
            return real(path)

        monkeypatch.setattr(holds_mod, "_sha256", slow_hash)

    def test_a_release_during_a_refresh_stands(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A touch: the bytes are the same, so the selector would write the
        hold back with the new time. The release made meanwhile wins."""
        paper = self._stub(queue_dir)
        add_task(queue_dir, "t")
        held = _hold_input(queue_dir, "t", paper)
        os.utime(paper, ns=(1_700_000_900_000_000_000,) * 2)
        self._during_the_hash(monkeypatch, queue_dir, released(held))

        assert _select(queue_dir) == ([], Counter({"input_hold": 1}))
        assert load_state(state_path_for(queue_dir, "t")) == released(held)
        monkeypatch.undo()
        assert _select(queue_dir) == (["t"], Counter())

    def test_a_release_during_a_release_is_kept_as_written(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paper = self._stub(queue_dir)
        add_task(queue_dir, "t")
        held = _hold_input(queue_dir, "t", paper)
        paper.write_bytes(b"%PDF-1.7 the real paper")
        released_by_hand = released(held).model_copy(update={"deferral_count": 9})
        self._during_the_hash(monkeypatch, queue_dir, released_by_hand)

        assert _select(queue_dir) == (["t"], Counter())
        assert load_state(state_path_for(queue_dir, "t")) == released_by_hand

    def test_a_new_hold_during_a_release_stands(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The file changed, so the selector would release the input hold; a
        review hold written meanwhile is kept, and holds the task."""
        paper = self._stub(queue_dir)
        add_task(queue_dir, "t")
        held = _hold_input(queue_dir, "t", paper)
        paper.write_bytes(b"%PDF-1.7 the real paper")
        reheld = held.model_copy(
            update={"hold": review_hold("dup", NOW), "deferred_reason": "review hold: dup"}
        )
        self._during_the_hash(monkeypatch, queue_dir, reheld)

        assert _select(queue_dir) == ([], Counter({"review_hold": 1}))
        assert load_state(state_path_for(queue_dir, "t")) == reheld

    def test_a_state_removed_during_a_release_admits_the_task(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paper = self._stub(queue_dir)
        add_task(queue_dir, "t")
        _hold_input(queue_dir, "t", paper)
        paper.write_bytes(b"%PDF-1.7 the real paper")
        real = holds_mod._sha256

        def remove_then_hash(path: str) -> tuple[str | None, str | None]:
            state_path_for(queue_dir, "t").unlink()
            return real(path)

        monkeypatch.setattr(holds_mod, "_sha256", remove_then_hash)
        assert _select(queue_dir) == (["t"], Counter())
        assert not state_path_for(queue_dir, "t").exists()


class TestReviewHold:
    def test_never_released_by_the_selector(self, queue_dir: Path) -> None:
        add_task(queue_dir, "t")
        before = _hold_review(queue_dir, "t")
        for _ in range(3):
            assert _select(queue_dir) == ([], Counter({"review_hold": 1}))
        assert load_state(state_path_for(queue_dir, "t")) == before

    def test_the_block_list_is_checked_first(self, queue_dir: Path) -> None:
        add_task(queue_dir, "t")
        _hold_review(queue_dir, "t")
        (queue_dir / "block.jsonl").write_text('{"task": "t", "block_dispatch": true}\n')
        skips: Counter[str] = Counter()
        _eligible_candidates(
            queue_dir,
            set(),
            set(),
            now=NOW,
            block_file="block.jsonl",
            effort_levels=EFFORT_LEVELS,
            skips=skips,
        )
        assert skips == Counter({"block_dispatch": 1})


def test_a_task_with_no_state_is_not_held(queue_dir: Path) -> None:
    add_task(queue_dir, "t")
    assert _select(queue_dir) == (["t"], Counter())


# ---------------------------------------------------------------------------
# The dispatch thread tells the supervisor about a turn-back.
# ---------------------------------------------------------------------------


def _settings() -> Any:
    return SimpleNamespace(
        effort_levels=EFFORT_LEVELS,
        **ROUTING,
        session=SimpleNamespace(max_resume_attempts=0),
        task_caps=SimpleNamespace(),
        agent_of=lambda _account: None,
        pool_of=lambda _account: None,
        hooks=SimpleNamespace(),
        failure_classifier=None,
        dispatch=SimpleNamespace(worker_preamble=False, worker_preamble_text=None),
        accounts=[AccountSettings(name="default", config_dir="")],
        backends={},
    )


def _outcome(stop_reason: str) -> dispatcher_mod.DispatchOutcome:
    run = RunRecord(
        attempt=1, started_at=NOW, finished_at=NOW, stop_reason=stop_reason, duration_s=0
    )
    return dispatcher_mod.DispatchOutcome(
        run_record=run, new_state=TaskState(task_id="t"), summary=dispatcher_mod.StreamSummary()
    )


def _run_thread(queue_dir: Path, stop_reason: str | None) -> list[str]:
    told: list[str] = []
    side: Any = RuntimeError("boom") if stop_reason is None else None
    with (
        patch.object(orch_mod, "plan_next_spawn", return_value=None),
        patch.object(
            dispatcher_mod,
            "dispatch",
            side_effect=side,
            return_value=None if stop_reason is None else _outcome(stop_reason),
        ),
    ):
        _dispatch_one_safely(
            Task(id="t", title="t", prompt="p"),
            queue_dir,
            _settings(),
            object(),  # type: ignore[arg-type]
            "claude",
            "",
            None,
            "default",
            on_turned_back=told.append,
        )
    return told


@pytest.mark.parametrize(
    "stop_reason",
    sorted(dispatcher_mod.TURNED_BACK_STOP_REASONS),
)
def test_a_turned_back_dispatch_says_so(queue_dir: Path, stop_reason: str) -> None:
    assert _run_thread(queue_dir, stop_reason) == ["t"]


@pytest.mark.parametrize(
    "stop_reason",
    ["end_turn", "pre_dispatch_hook_failed", dispatcher_mod.UNSTARTABLE_STOP_REASON],
)
def test_any_other_outcome_says_nothing(queue_dir: Path, stop_reason: str) -> None:
    assert _run_thread(queue_dir, stop_reason) == []


def test_a_dispatch_that_raises_says_nothing(queue_dir: Path) -> None:
    assert _run_thread(queue_dir, None) == []


def test_the_turned_back_stop_reasons() -> None:
    assert {
        "pre_dispatch_deferred",
        "pre_dispatch_input_hold",
        "pre_dispatch_review_hold",
    } == dispatcher_mod.TURNED_BACK_STOP_REASONS
