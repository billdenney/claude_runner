"""Tests for runner/force_dispatch.py and the queue force-dispatch CLI."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.clock import FakeClock, RealClock
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner.in_flight import DispatchSlot

from ._digit_limit import PAST_DIGIT_LIMIT, digit_limit_error
from ._routing_settings import ROUTING


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _make_settings(*, initial: int = 1, max_c: int = 2) -> Any:
    """Minimal Settings-shaped object for the tick_consume path.

    tick_consume only touches ``concurrency.max_concurrency``,
    ``claude.executable``, and ``accounts`` (via resolve_accounts);
    the orchestrator's ``_dispatch_one_safely`` is patched in every
    test so the rest of the settings tree is irrelevant. Using
    SimpleNamespace keeps the test free of the full pydantic Settings
    dependency.
    """
    from claude_task_runner.config.schema import AccountSettings

    return SimpleNamespace(
        concurrency=SimpleNamespace(
            initial_concurrency=initial,
            max_concurrency=max_c,
        ),
        task_caps=SimpleNamespace(),
        agent_of=lambda _account: None,
        pool_of=lambda _account: None,
        session=SimpleNamespace(),
        effort_levels=load_defaults()["effort_levels"],
        **ROUTING,
        hooks=SimpleNamespace(),
        failure_classifier=None,
        backends={},
        claude=SimpleNamespace(executable="claude", config_dir=""),
        dispatch=SimpleNamespace(
            auto_detect_paths_in_prompt=False,
            force_dispatch_max_refiles=3,
            worker_preamble=False,
            worker_preamble_text=None,
        ),
        accounts=[AccountSettings(name="default", config_dir="")],
    )


def _slot(task_id: str, thread: threading.Thread, account: str = "default") -> Any:
    """Build a DispatchSlot for tests that need to seed a pre-existing in-flight entry."""
    from claude_task_runner.runner.in_flight import DispatchSlot

    return DispatchSlot(
        task_id=task_id,
        account=account,
        started_at=datetime(2026, 5, 21, tzinfo=UTC),
        thread=thread,
    )


def _make_task(qd: Path, task_id: str, **overrides: object) -> Task:
    payload: dict[str, object] = {
        "id": task_id,
        "title": f"Task {task_id}",
        "prompt": "do the thing",
    }
    payload.update(overrides)
    task = Task.model_validate(payload)
    write_task_atomic(task, task_path_for(qd, task_id))
    return task


def _seed_state(qd: Path, task_id: str, status: str = "pending") -> TaskState:
    state = TaskState(task_id=task_id, status=status)
    write_state_atomic(state, state_path_for(qd, task_id))
    return state


# ---------------------------------------------------------------------------
# Request file I/O
# ---------------------------------------------------------------------------


class TestRequestIO:
    def test_write_request_creates_directory_and_file(self, queue_dir: Path) -> None:
        path = fd_mod.write_request(queue_dir, "t1")
        assert path.exists()
        assert path.parent.name == "force_dispatch"
        data = json.loads(path.read_text())
        assert data["task_id"] == "t1"
        assert data["allow_over_limit"] is False
        # requested_at is ISO-parseable.
        datetime.fromisoformat(data["requested_at"])

    def test_write_request_overwrites_existing(self, queue_dir: Path) -> None:
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=False)
        path = fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)
        data = json.loads(path.read_text())
        assert data["allow_over_limit"] is True

    def test_list_requests_oldest_first(self, queue_dir: Path) -> None:
        clock = FakeClock(datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC))
        fd_mod.write_request(queue_dir, "first", clock=clock)
        clock.advance(5)
        fd_mod.write_request(queue_dir, "second", clock=clock)
        clock.advance(5)
        fd_mod.write_request(queue_dir, "third", clock=clock)
        reqs = fd_mod.list_requests(queue_dir)
        assert [r.task_id for r in reqs] == ["first", "second", "third"]

    def test_list_requests_empty_when_dir_absent(self, queue_dir: Path) -> None:
        assert fd_mod.list_requests(queue_dir) == []

    def test_list_requests_skips_malformed(self, queue_dir: Path) -> None:
        fd_mod.write_request(queue_dir, "good")
        bad = fd_mod.force_dispatch_dir(queue_dir) / "bad.req"
        bad.write_text("not json {")
        reqs = fd_mod.list_requests(queue_dir)
        assert [r.task_id for r in reqs] == ["good"]

    def test_list_requests_skips_one_with_an_integer_past_the_digit_limit(
        self, queue_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """json raises a bare ValueError for it, not JSONDecodeError."""
        fd_mod.write_request(queue_dir, "good")
        bad = fd_mod.force_dispatch_dir(queue_dir) / "bad.req"
        bad.write_text(f'{{"task_id": "bad", "n": {PAST_DIGIT_LIMIT}}}', encoding="utf-8")
        with caplog.at_level("WARNING", logger="claude_task_runner.runner.force_dispatch"):
            reqs = fd_mod.list_requests(queue_dir)
        assert [r.task_id for r in reqs] == ["good"]
        assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
            f"force-dispatch: cannot parse request {bad}: {digit_limit_error()}"
        ]

    def test_consume_request_is_idempotent(self, queue_dir: Path) -> None:
        fd_mod.write_request(queue_dir, "t1")
        fd_mod.consume_request(queue_dir, "t1")
        assert not fd_mod.request_path(queue_dir, "t1").exists()
        # Second call must not raise.
        fd_mod.consume_request(queue_dir, "t1")


# ---------------------------------------------------------------------------
# tick_consume
# ---------------------------------------------------------------------------


class TestTickConsume:
    def test_no_requests_no_op(self, queue_dir: Path) -> None:
        settings = _make_settings()
        in_flight: dict[str, DispatchSlot] = {}
        n = fd_mod.tick_consume(
            queue_dir=queue_dir,
            settings=settings,
            clock=RealClock(),
            in_flight_slots=in_flight,
        )
        assert n == 0
        assert in_flight == {}

    def test_a_stopping_supervisor_consumes_no_request(self, queue_dir: Path) -> None:
        """The stop came during the tick: the request stays for the next
        supervisor, and no dispatch thread starts."""
        from claude_task_runner.runner.spawn_gate import SpawnGate

        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")
        in_flight: dict[str, DispatchSlot] = {}

        with patch("claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch") as dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(max_c=2),
                clock=RealClock(),
                in_flight_slots=in_flight,
                spawn_gate=SpawnGate(stopping=lambda: True),
            )

        assert (n, in_flight, dispatch.call_count) == (0, {}, 0)
        assert fd_mod.request_path(queue_dir, "t1").exists()

    def test_dispatches_pending_task(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")
        settings = _make_settings(max_c=2)
        in_flight: dict[str, DispatchSlot] = {}

        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ):
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
            assert n == 1
            assert "t1" in in_flight
            for slot in list(in_flight.values()):
                slot.thread.join(timeout=2)

        # Request file has been consumed.
        assert not fd_mod.request_path(queue_dir, "t1").exists()

    def test_drops_request_when_task_missing(self, queue_dir: Path) -> None:
        fd_mod.write_request(queue_dir, "ghost")
        settings = _make_settings()
        in_flight: dict[str, DispatchSlot] = {}
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ) as mock_dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        assert not fd_mod.request_path(queue_dir, "ghost").exists()
        mock_dispatch.assert_not_called()

    def test_drops_request_when_status_not_dispatchable(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "awaiting_sidecar")
        fd_mod.write_request(queue_dir, "t1")
        settings = _make_settings()
        in_flight: dict[str, DispatchSlot] = {}
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ) as mock_dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        assert not fd_mod.request_path(queue_dir, "t1").exists()
        mock_dispatch.assert_not_called()

    def test_consumes_request_when_task_already_in_flight(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")

        # Synthetic in-flight thread that doesn't actually do anything.
        stop = threading.Event()
        ghost = threading.Thread(target=lambda: stop.wait(timeout=5), daemon=True)
        ghost.start()
        in_flight = {"t1": _slot("t1", ghost)}

        settings = _make_settings()
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ) as mock_dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        mock_dispatch.assert_not_called()
        assert not fd_mod.request_path(queue_dir, "t1").exists()
        stop.set()
        ghost.join(timeout=2)

    def test_a_request_whose_start_was_refused_is_filed_again_as_it_was(
        self, queue_dir: Path
    ) -> None:
        """The request is consumed when its thread is spawned; a start refused
        (the state changed meanwhile) must not lose the operator's force."""
        _make_task(queue_dir, "t1")
        asked = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
        fd_mod.write_request(
            queue_dir, "t1", allow_over_limit=True, allow_live_worker=True, requested_at=asked
        )
        in_flight: dict[str, DispatchSlot] = {}
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            side_effect=dispatcher_mod.StartRefused("task t1: its state changed"),
        ):
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
            in_flight["t1"].thread.join(timeout=5)
        assert n == 1
        assert fd_mod.list_requests(queue_dir) == [
            fd_mod.ForceDispatchRequest(
                task_id="t1",
                requested_at=asked,
                allow_over_limit=True,
                allow_live_worker=True,
                refiles=1,
            )
        ]

    def test_the_thread_gets_the_lease_table_and_the_refile(self, queue_dir: Path) -> None:
        """A forced task on an agent-served account runs on its lease (ADR-0048), and a
        refused start files the request again: the thread is handed both."""
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")
        table = object()
        seen: dict[str, Any] = {}

        def capture(*_args: Any, **kwargs: Any) -> None:
            seen.update(kwargs)

        in_flight: dict[str, DispatchSlot] = {}
        with patch("claude_task_runner.runner.orchestrator._dispatch_one_safely", capture):
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots=in_flight,
                lease_table=table,  # type: ignore[arg-type]
            )
            in_flight["t1"].thread.join(timeout=5)
        assert seen["lease_table"] is table
        assert callable(seen["on_start_refused"])

    def test_a_request_is_not_filed_again_after_a_start(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")
        in_flight: dict[str, DispatchSlot] = {}
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            side_effect=dispatcher_mod.DispatchError("the loop failed"),
        ):
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
            in_flight["t1"].thread.join(timeout=5)
        assert fd_mod.list_requests(queue_dir) == []

    def test_a_request_that_cannot_be_filed_again_is_logged(
        self,
        queue_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        req = fd_mod.ForceDispatchRequest(
            task_id="t1", requested_at=datetime(2026, 5, 1, tzinfo=UTC)
        )

        def refuse(*_args: object, **_kwargs: object) -> Path:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(fd_mod, "write_request", refuse)
        with caplog.at_level(logging.ERROR):
            fd_mod._refile(queue_dir, req, threading.Event(), 3)
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
            "force-dispatch t1: its start was refused and its request could not be filed "
            "again ([Errno 13] denied); run queue force-dispatch again"
        ]

    def test_a_refile_leaves_a_newer_operator_request_as_it_is(self, queue_dir: Path) -> None:
        """The operator forced the task again between the consume and the re-file:
        their request, with its own flags, wins."""
        newer = datetime(2026, 5, 2, tzinfo=UTC)
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True, requested_at=newer)
        refused = fd_mod.ForceDispatchRequest(
            task_id="t1", requested_at=datetime(2026, 5, 1, tzinfo=UTC), allow_live_worker=True
        )
        refiled = threading.Event()
        fd_mod._refile(queue_dir, refused, refiled, 3)
        assert fd_mod.list_requests(queue_dir) == [
            fd_mod.ForceDispatchRequest(task_id="t1", requested_at=newer, allow_over_limit=True)
        ]
        assert refiled.is_set()
        assert list(fd_mod.force_dispatch_dir(queue_dir).iterdir()) == [
            fd_mod.request_path(queue_dir, "t1")
        ]

    def test_a_stop_just_after_the_consume_files_the_request_again_uncounted(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stop lands after tick_consume consumed the request and before its
        thread starts the dispatch. The thread files it again before it drops its
        claim, so the stopping supervisor waits for that; and a stop says nothing
        about the task, so the refile does not count, even at the cap."""
        from claude_task_runner.runner.spawn_gate import SpawnGate

        _make_task(queue_dir, "t1")
        at = datetime(2026, 5, 1, tzinfo=UTC)
        fd_mod.write_request(queue_dir, "t1", requested_at=at, refiles=3)
        flag = {"stop": False}
        gate = SpawnGate(stopping=lambda: flag["stop"])
        real_consume = fd_mod.consume_request

        def consume_then_stop(qd: Path, task_id: str) -> None:
            real_consume(qd, task_id)
            flag["stop"] = True

        monkeypatch.setattr(fd_mod, "consume_request", consume_then_stop)
        in_flight: dict[str, DispatchSlot] = {}
        with patch("claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch") as dispatch:
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(max_c=2),
                clock=RealClock(),
                in_flight_slots=in_flight,
                spawn_gate=gate,
            )
            assert gate.close(5.0) == []
            in_flight["t1"].thread.join(timeout=5)

        assert dispatch.call_count == 0
        assert gate.refile_claims() == []
        assert fd_mod.list_requests(queue_dir) == [
            fd_mod.ForceDispatchRequest(task_id="t1", requested_at=at, refiles=3)
        ]

    def test_a_claim_its_thread_never_settles_is_filed_again_by_the_stopping_supervisor(
        self, queue_dir: Path
    ) -> None:
        """A daemon thread may not run at all before the process exits. The claim
        it never settled is filed again from the stopping thread."""
        from claude_task_runner.runner.spawn_gate import SpawnGate

        _make_task(queue_dir, "t1")
        at = datetime(2026, 5, 1, tzinfo=UTC)
        fd_mod.write_request(queue_dir, "t1", requested_at=at)
        flag = {"stop": False}
        gate = SpawnGate(stopping=lambda: flag["stop"])
        let_go = threading.Event()
        in_flight: dict[str, DispatchSlot] = {}

        def never_runs(*_args: Any, **_kwargs: Any) -> None:
            let_go.wait(timeout=30)

        with patch("claude_task_runner.runner.orchestrator._dispatch_one_safely", never_runs):
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(max_c=2),
                clock=RealClock(),
                in_flight_slots=in_flight,
                spawn_gate=gate,
            )
            assert fd_mod.list_requests(queue_dir) == []
            flag["stop"] = True
            assert gate.close(0.1) == []
            assert gate.refile_claims() == ["t1"]
            let_go.set()
            in_flight["t1"].thread.join(timeout=5)

        assert fd_mod.list_requests(queue_dir) == [
            fd_mod.ForceDispatchRequest(task_id="t1", requested_at=at)
        ]

    def test_a_consume_that_fails_releases_the_claim_and_leaves_the_request(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unlink can fail with more than FileNotFoundError. The request is still
        on file and no thread was started, so the claim must not hold the stop up."""
        from claude_task_runner.runner.spawn_gate import SpawnGate

        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")

        def denied(_qd: Path, _task_id: str) -> None:
            raise PermissionError(13, "denied")

        monkeypatch.setattr(fd_mod, "consume_request", denied)
        gate = SpawnGate()
        in_flight: dict[str, DispatchSlot] = {}

        with pytest.raises(PermissionError):
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(max_c=2),
                clock=RealClock(),
                in_flight_slots=in_flight,
                spawn_gate=gate,
            )

        assert in_flight == {}
        assert gate.close(0.0) == []
        assert gate.refile_claims() == []
        assert [r.task_id for r in fd_mod.list_requests(queue_dir)] == ["t1"]

    def test_a_forced_dispatch_parked_at_the_closed_gate_does_not_hold_the_stop_up(
        self, queue_dir: Path
    ) -> None:
        """The forced dispatch is in its pre-dispatch hook when the stop comes, and
        reaches the gate once the stop has closed it. Its daemon thread parks there for
        good; its claim goes to refile_claims at once, so close returns without waiting
        its bound, and the request is filed again uncounted."""
        from claude_task_runner.runner import dispatcher as dispatcher_mod
        from claude_task_runner.runner.spawn_gate import SpawnGate

        _make_task(queue_dir, "t1")
        at = datetime(2026, 5, 1, tzinfo=UTC)
        fd_mod.write_request(queue_dir, "t1", requested_at=at, refiles=3)
        settings = _make_settings(max_c=2)
        settings.supervisor = SimpleNamespace(adopt_workers=True)
        flag = {"stop": False}
        gate = SpawnGate(stopping=lambda: flag["stop"])
        in_hook = threading.Event()
        hook_done = threading.Event()

        def held_in_the_hook(**kwargs: Any) -> None:
            in_hook.set()
            hook_done.wait(timeout=30)
            dispatcher_mod._enter_spawn_gate(kwargs["spawn_gate"], kwargs["task"].id)

        in_flight: dict[str, DispatchSlot] = {}
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch", held_in_the_hook
        ):
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
                spawn_gate=gate,
            )
            assert in_hook.wait(timeout=10)
            flag["stop"] = True
            threading.Timer(0.2, hook_done.set).start()
            began = time.monotonic()
            assert gate.close(10.0) == []
            waited = time.monotonic() - began

        assert waited < 3.0
        assert gate.refile_claims() == ["t1"]
        assert fd_mod.list_requests(queue_dir) == [
            fd_mod.ForceDispatchRequest(task_id="t1", requested_at=at, refiles=3)
        ]
        assert in_flight["t1"].thread.daemon and in_flight["t1"].thread.is_alive()

    def test_a_dispatch_that_is_not_forced_leaves_a_forced_claim_alone(self) -> None:
        """Only the forced dispatch's thread settles its request's claim."""
        from claude_task_runner.runner import orchestrator as orch_mod
        from claude_task_runner.runner.spawn_gate import SpawnGate

        gate = SpawnGate()
        gate.claim("t1", lambda: None)
        with patch.object(orch_mod, "_dispatch_one", lambda *a, **k: None):
            orch_mod._dispatch_one_safely(
                Task(id="t1", title="t", prompt="p"),
                Path("."),
                None,  # type: ignore[arg-type]
                RealClock(),
                "claude",
                "",
                None,
                "default",
                spawn_gate=gate,
            )
            assert gate.close(0.0) == []
            assert gate.refile_claims() == ["t1"]

    def test_a_refile_counts_and_marks_its_slot(self, queue_dir: Path) -> None:
        req = fd_mod.ForceDispatchRequest(
            task_id="t1", requested_at=datetime(2026, 5, 1, tzinfo=UTC), refiles=2
        )
        refiled = threading.Event()
        fd_mod._refile(queue_dir, req, refiled, 3)
        assert fd_mod.list_requests(queue_dir) == [
            fd_mod.ForceDispatchRequest(
                task_id="t1", requested_at=datetime(2026, 5, 1, tzinfo=UTC), refiles=3
            )
        ]
        assert refiled.is_set()

    def test_a_request_refused_past_its_refiles_is_dropped_with_an_error(
        self, queue_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A hook that writes its own task's state refuses every start; without a
        cap the request would run the hook every tick for ever."""
        req = fd_mod.ForceDispatchRequest(
            task_id="t1", requested_at=datetime(2026, 5, 1, tzinfo=UTC), refiles=3
        )
        refiled = threading.Event()
        with caplog.at_level(logging.ERROR):
            fd_mod._refile(queue_dir, req, refiled, 3)
        assert fd_mod.list_requests(queue_dir) == []
        assert not refiled.is_set()
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
            "force-dispatch t1: its start was refused 4 time(s) in a row, as its state "
            "changed under each dispatch (a pre-dispatch hook that writes its own task's "
            "state does that); request dropped, run queue force-dispatch again once that "
            "is fixed"
        ]

    def test_a_request_refiled_by_a_dispatch_that_still_runs_is_kept(self, queue_dir: Path) -> None:
        """The thread re-filed it and has not returned yet: the request is not that
        dispatch's, so it must not be dropped as already in flight."""
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1", refiles=1)
        stop = threading.Event()
        running = threading.Thread(target=lambda: stop.wait(timeout=5), daemon=True)
        running.start()
        slot = _slot("t1", running)
        slot.refiled.set()
        try:
            with patch(
                "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
                return_value=None,
            ) as mock_dispatch:
                n = fd_mod.tick_consume(
                    queue_dir=queue_dir,
                    settings=_make_settings(),
                    clock=RealClock(),
                    in_flight_slots={"t1": slot},
                )
        finally:
            stop.set()
            running.join(timeout=5)
        assert n == 0
        mock_dispatch.assert_not_called()
        assert fd_mod.request_path(queue_dir, "t1").exists()

    def test_a_request_waits_while_the_slot_of_an_ended_dispatch_is_not_yet_freed(
        self, queue_dir: Path
    ) -> None:
        """The thread ended (its start refused and its request filed again), and
        the tick's reap, which runs after this, frees the slot: the request must
        stay for the next tick, not be dropped as already in flight."""
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1")
        ended = threading.Thread(target=lambda: None)
        ended.start()
        ended.join(timeout=5)
        in_flight = {"t1": _slot("t1", ended)}
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ) as mock_dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        mock_dispatch.assert_not_called()
        assert fd_mod.request_path(queue_dir, "t1").exists()

    def test_respects_max_concurrency_by_default(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=False)
        settings = _make_settings(max_c=1)

        stop = threading.Event()
        busy = threading.Thread(target=lambda: stop.wait(timeout=5), daemon=True)
        busy.start()
        in_flight = {"already-busy": _slot("already-busy", busy)}

        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ) as mock_dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        mock_dispatch.assert_not_called()
        # Request file PERSISTS for the next tick.
        assert fd_mod.request_path(queue_dir, "t1").exists()

        stop.set()
        busy.join(timeout=2)

    def test_allow_over_limit_bypasses_max_concurrency(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)
        settings = _make_settings(max_c=1)

        stop = threading.Event()
        busy = threading.Thread(target=lambda: stop.wait(timeout=5), daemon=True)
        busy.start()
        in_flight = {"already-busy": _slot("already-busy", busy)}

        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ):
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
            assert n == 1
            assert "t1" in in_flight
            for tid in ["t1"]:
                in_flight[tid].thread.join(timeout=2)

        stop.set()
        busy.join(timeout=2)
        assert not fd_mod.request_path(queue_dir, "t1").exists()


# ---------------------------------------------------------------------------
# Corrupt-state handling (audit finding: missing-vs-corrupt distinction)
# ---------------------------------------------------------------------------


class TestLoadStateOrNone:
    """``load_state_or_none`` must distinguish a *missing* state file
    (legitimately "no prior state" → ``None``) from a *corrupt* one
    (refuse — surfacing a ``ForceDispatchError`` rather than silently
    treating it as "no prior state", which would re-dispatch a task that
    may already be running or completed)."""

    def test_missing_state_returns_none(self, queue_dir: Path) -> None:
        assert fd_mod.load_state_or_none(queue_dir, "never-dispatched") is None

    def test_valid_state_round_trips(self, queue_dir: Path) -> None:
        _seed_state(queue_dir, "t1", "failed")
        state = fd_mod.load_state_or_none(queue_dir, "t1")
        assert state is not None
        assert state.status == "failed"

    def test_corrupt_state_raises(self, queue_dir: Path) -> None:
        state_path_for(queue_dir, "t1").write_text("not yaml: ][", encoding="utf-8")
        with pytest.raises(fd_mod.ForceDispatchError, match="unreadable/corrupt"):
            fd_mod.load_state_or_none(queue_dir, "t1")


class TestTickConsumeCorruptState:
    def test_corrupt_state_leaves_request_and_does_not_dispatch(self, queue_dir: Path) -> None:
        """A corrupt state YAML must NOT be treated as dispatchable. The
        request file is left in place (for operator repair) and no
        dispatch thread is spawned."""
        _make_task(queue_dir, "t1")
        state_path_for(queue_dir, "t1").write_text("not yaml: ][", encoding="utf-8")
        fd_mod.write_request(queue_dir, "t1")
        settings = _make_settings()
        in_flight: dict[str, DispatchSlot] = {}

        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            return_value=None,
        ) as mock_dispatch:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        mock_dispatch.assert_not_called()
        assert in_flight == {}
        # Request PERSISTS so the operator can repair the state YAML.
        assert fd_mod.request_path(queue_dir, "t1").exists()


# ---------------------------------------------------------------------------
# dispatch_synchronously
# ---------------------------------------------------------------------------


class TestDispatchSynchronously:
    def test_raises_when_task_missing(self, queue_dir: Path) -> None:
        settings = _make_settings()
        with pytest.raises(fd_mod.ForceDispatchError, match="not in todo"):
            fd_mod.dispatch_synchronously(
                task_id="ghost",
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
            )

    def test_raises_when_status_not_dispatchable(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "completed")
        settings = _make_settings()
        with pytest.raises(fd_mod.ForceDispatchError, match="not dispatchable"):
            fd_mod.dispatch_synchronously(
                task_id="t1",
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
            )

    def test_raises_when_state_corrupt(self, queue_dir: Path) -> None:
        """A corrupt state YAML must refuse rather than silently dispatch
        with a fresh state (which could re-run a completed task)."""
        _make_task(queue_dir, "t1")
        state_path_for(queue_dir, "t1").write_text("not yaml: ][", encoding="utf-8")
        settings = _make_settings()
        with pytest.raises(fd_mod.ForceDispatchError, match="unreadable/corrupt"):
            fd_mod.dispatch_synchronously(
                task_id="t1",
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
            )


# ---------------------------------------------------------------------------
# ADR-0024 — session affinity in force-dispatch
# ---------------------------------------------------------------------------


def _make_multi_account_settings(queue_dir: Path, *, max_c: int = 2) -> Any:
    """Two-account settings shape for affinity tests, with each account's
    config_dir created beside ``queue_dir``: one that does not exist is broken."""
    for name in (".claude_personal", ".claude_work"):
        (queue_dir.parent / name).mkdir(exist_ok=True)
    from claude_task_runner.config.schema import AccountSettings

    return SimpleNamespace(
        concurrency=SimpleNamespace(initial_concurrency=1, max_concurrency=max_c),
        task_caps=SimpleNamespace(),
        agent_of=lambda _account: None,
        pool_of=lambda _account: None,
        session=SimpleNamespace(),
        effort_levels=load_defaults()["effort_levels"],
        **ROUTING,
        hooks=SimpleNamespace(),
        failure_classifier=None,
        backends={},
        claude=SimpleNamespace(executable="claude", config_dir=""),
        dispatch=SimpleNamespace(
            auto_detect_paths_in_prompt=False,
            force_dispatch_max_refiles=3,
            worker_preamble=False,
            worker_preamble_text=None,
        ),
        accounts=[
            AccountSettings(name="personal", config_dir=str(queue_dir.parent / ".claude_personal")),
            AccountSettings(name="work", config_dir=str(queue_dir.parent / ".claude_work")),
        ],
    )


def _seed_sessioned_state(
    queue_dir: Path,
    task_id: str,
    *,
    session_id: str,
    session_account: str | None,
    status: str = "failed",
) -> TaskState:
    """State YAML with an active session affined to a specific account."""
    state = TaskState(
        task_id=task_id,
        status=status,
        session_id=session_id,
        session_account=session_account,
    )
    write_state_atomic(state, state_path_for(queue_dir, task_id))
    return state


class TestForceDispatchAffinity:
    """ADR-0024: force-dispatch (including ``--over-limit``) must NOT
    cross-account-resume. The throttle bypass is a policy choice; the
    affinity check is a correctness invariant — resuming under a
    different ``CLAUDE_CONFIG_DIR`` produces ``No conversation found
    with session ID``.
    """

    def test_tick_consume_routes_to_affined_account(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1", account="personal")
        _seed_sessioned_state(queue_dir, "t1", session_id="sess1", session_account="work")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)
        settings = _make_multi_account_settings(queue_dir)
        in_flight: dict[str, DispatchSlot] = {}

        captured: dict[str, str | None] = {}

        def fake_spawn(**kwargs: object) -> None:
            captured["account"] = str(kwargs["account"])
            captured["config_dir"] = str(kwargs["claude_config_dir"])

        with patch.object(fd_mod, "_spawn_dispatch_thread", side_effect=fake_spawn):
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 1
        # Affinity wins over both task.account=personal AND first-configured.
        assert captured["account"] == "work"
        assert captured["config_dir"] == str(queue_dir.parent / ".claude_work")

    def test_tick_consume_drops_request_for_orphaned_affined_account(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1")
        _seed_sessioned_state(queue_dir, "t1", session_id="sess1", session_account="ghost")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)
        settings = _make_multi_account_settings(queue_dir)
        in_flight: dict[str, DispatchSlot] = {}

        with patch.object(fd_mod, "_spawn_dispatch_thread") as spawn:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 0
        spawn.assert_not_called()
        assert not fd_mod.request_path(queue_dir, "t1").exists()

    def test_dispatch_synchronously_raises_when_affined_account_missing(
        self, queue_dir: Path
    ) -> None:
        _make_task(queue_dir, "t1")
        _seed_sessioned_state(
            queue_dir,
            "t1",
            session_id="sess1",
            session_account="ghost",
            status="failed",
        )
        settings = _make_multi_account_settings(queue_dir)
        with pytest.raises(fd_mod.ForceDispatchError, match="restart-fresh"):
            fd_mod.dispatch_synchronously(
                task_id="t1",
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
            )

    def test_tick_consume_falls_back_to_pinning_with_no_session(self, queue_dir: Path) -> None:
        """No session_id → no affinity constraint → honour task.account pin."""
        _make_task(queue_dir, "t1", account="work")
        # Seed state with no session at all.
        write_state_atomic(
            TaskState(task_id="t1", status="failed"),
            state_path_for(queue_dir, "t1"),
        )
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)
        settings = _make_multi_account_settings(queue_dir)
        in_flight: dict[str, DispatchSlot] = {}

        captured: dict[str, str | None] = {}

        def fake_spawn(**kwargs: object) -> None:
            captured["account"] = str(kwargs["account"])

        with patch.object(fd_mod, "_spawn_dispatch_thread", side_effect=fake_spawn):
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots=in_flight,
            )
        assert n == 1
        assert captured["account"] == "work"


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


class TestForceDispatchCLI:
    @pytest.fixture
    def runner_cli(self) -> CliRunner:
        return CliRunner()

    def test_synchronous_path_when_no_supervisor(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """With no supervisor running, the CLI dispatches in-process and
        returns the final state."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        # Patch dispatch_synchronously to avoid spawning real `claude`.
        fake_state = TaskState(
            task_id="t1",
            status="completed",
            attempts=1,
            stop_reason="end_turn",
        )
        with patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
            return_value=fake_state,
        ) as mock_sync:
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--json",
                ],
            )
        assert result.exit_code == 0, result.stdout
        payload = json.loads(result.stdout)
        assert payload == {
            "ok": True,
            "mode": "synchronous",
            "status": "completed",
            "attempts": 1,
            "stop_reason": "end_turn",
            "deferred_reason": None,
        }
        mock_sync.assert_called_once()

    def test_writes_request_when_supervisor_alive(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """With supervisor alive, CLI writes a request file and returns."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        with patch(
            "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
            return_value=True,
        ):
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "0",
                    "--json",
                ],
            )
        assert result.exit_code == 0, result.stdout
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["mode"] == "supervised"
        assert payload["running"] is False  # wait=0 so not polled
        assert fd_mod.request_path(queue_dir, "t1").exists()

    def test_rejects_missing_task(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        from claude_task_runner.cli.queue_cmd import app

        result = runner_cli.invoke(
            app,
            [
                "force-dispatch",
                "ghost",
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "not in todo" in payload["error"]

    def test_rejects_completed_task(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "completed")
        result = runner_cli.invoke(
            app,
            [
                "force-dispatch",
                "t1",
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "not dispatchable" in payload["error"]

    def test_over_limit_flag_sets_allow_over_limit(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        with patch(
            "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
            return_value=True,
        ):
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--over-limit",
                    "--wait-seconds",
                    "0",
                    "--json",
                ],
            )
        assert result.exit_code == 0, result.stdout
        path = fd_mod.request_path(queue_dir, "t1")
        data = json.loads(path.read_text())
        assert data["allow_over_limit"] is True

    def test_human_readable_output_supervised_path(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """No --json: human output names the request file and notes the wait outcome."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        with patch(
            "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
            return_value=True,
        ):
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "0",
                ],
            )
        assert result.exit_code == 0, result.stdout
        assert "request written" in result.stdout

    def test_human_readable_output_synchronous_completed(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """Synchronous-path human output is colourised by completed/failed status."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        fake_state = TaskState(task_id="t1", status="completed", attempts=1, stop_reason="end_turn")
        with patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
            return_value=fake_state,
        ):
            result = runner_cli.invoke(app, ["force-dispatch", "t1", "--queue", str(queue_dir)])
        assert result.exit_code == 0
        assert "t1" in result.stdout
        assert "completed" in result.stdout

    def test_synchronous_path_propagates_dispatch_error(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """A ForceDispatchError from dispatch_synchronously exits non-zero."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        with patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
            side_effect=fd_mod.ForceDispatchError("hook failed"),
        ):
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--json",
                ],
            )
        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload == {"ok": False, "error": "hook failed"}

    def test_poll_until_running_detects_running_status(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """_poll_until_running returns True when state YAML flips to 'running'.

        Simulates the supervisor by pre-writing a 'running' state file
        before the CLI's poll loop fires. Used to cover the picked_up=True
        branch in the supervised path.
        """
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "running")
        with patch(
            "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
            return_value=True,
        ):
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "2",
                    "--json",
                ],
            )
        # State was 'running' so the CLI accepted it as dispatched —
        # but we get an early-reject because 'running' is not in the
        # dispatchable allowlist. That's correct behaviour; the test
        # variant below covers the in-poll path.
        assert result.exit_code == 2  # rejected before write
        payload = json.loads(result.stdout)
        assert "not dispatchable" in payload["error"]

    def test_poll_until_running_observes_status_transition(self, queue_dir: Path) -> None:
        """Direct unit test for _poll_until_running observing a transition."""
        from claude_task_runner.cli.queue_cmd import _poll_until_running

        _make_task(queue_dir, "t1")
        # Pre-seed pending; spawn a thread that flips to 'running' shortly.
        _seed_state(queue_dir, "t1", "pending")

        def flip_to_running() -> None:
            import time as _time

            _time.sleep(0.3)
            state = TaskState(task_id="t1", status="running")
            write_state_atomic(state, state_path_for(queue_dir, "t1"))

        flipper = threading.Thread(target=flip_to_running, daemon=True)
        flipper.start()
        try:
            assert _poll_until_running(queue_dir, "t1", wait_seconds=3.0) is True
        finally:
            flipper.join(timeout=2)

    def test_poll_until_running_times_out_returns_false(self, queue_dir: Path) -> None:
        """_poll_until_running returns False when nothing happens within budget."""
        from claude_task_runner.cli.queue_cmd import _poll_until_running

        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "pending")
        assert _poll_until_running(queue_dir, "t1", wait_seconds=0.1) is False

    def test_poll_until_running_zero_seconds_returns_false(self, queue_dir: Path) -> None:
        """wait_seconds=0 is the supervised-path "fire and forget" mode."""
        from claude_task_runner.cli.queue_cmd import _poll_until_running

        assert _poll_until_running(queue_dir, "t1", wait_seconds=0) is False

    @pytest.mark.parametrize("as_json", [False, True], ids=["human", "json"])
    def test_queue_that_is_not_a_directory_is_rejected(
        self, tmp_path: Path, runner_cli: CliRunner, as_json: bool
    ) -> None:
        """``queue_runtime_dir`` used to create a mistyped ``--queue`` before
        the missing task was even noticed."""
        from claude_task_runner.cli.queue_cmd import app

        missing = tmp_path / "no-such-queue"
        args = ["force-dispatch", "t1", "--queue", str(missing)]
        result = runner_cli.invoke(app, [*args, "--json"] if as_json else args)
        assert result.exit_code == 2
        message = f"--queue is not an existing directory: {missing.resolve()}"
        if as_json:
            assert json.loads(result.stdout) == {"ok": False, "error": message}
        else:
            assert result.stdout == f"{message}\n"
        assert not missing.exists()

    def test_missing_task_human_output(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        """Without --json, missing task prints a red error to stdout."""
        from claude_task_runner.cli.queue_cmd import app

        result = runner_cli.invoke(app, ["force-dispatch", "ghost", "--queue", str(queue_dir)])
        assert result.exit_code == 2
        assert "not in todo" in result.stdout

    def test_corrupt_task_yaml_human_output(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        """Corrupt task YAML produces a human error and non-zero exit."""
        from claude_task_runner.cli.queue_cmd import app

        task_path_for(queue_dir, "broken").write_text("not yaml: ][", encoding="utf-8")
        result = runner_cli.invoke(app, ["force-dispatch", "broken", "--queue", str(queue_dir)])
        assert result.exit_code == 2
        assert "task YAML invalid" in result.stdout

    def test_corrupt_task_yaml_json_output(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        """Corrupt task YAML with --json emits structured error payload."""
        from claude_task_runner.cli.queue_cmd import app

        task_path_for(queue_dir, "broken").write_text("not yaml: ][", encoding="utf-8")
        result = runner_cli.invoke(
            app, ["force-dispatch", "broken", "--queue", str(queue_dir), "--json"]
        )
        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "task YAML invalid" in payload["error"]

    def test_completed_state_human_output(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        """Already-completed task rejects without --json too."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "completed")
        result = runner_cli.invoke(app, ["force-dispatch", "t1", "--queue", str(queue_dir)])
        assert result.exit_code == 2
        assert "not dispatchable" in result.stdout

    @pytest.mark.parametrize("supervisor_alive", [False, True], ids=["synchronous", "supervised"])
    @pytest.mark.parametrize("as_json", [False, True], ids=["human", "json"])
    def test_a_corrupt_state_is_refused_on_both_paths_and_no_request_is_written(
        self,
        queue_dir: Path,
        runner_cli: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        supervisor_alive: bool,
        as_json: bool,
    ) -> None:
        """A state file that cannot be read is not "no state": the task may be completed or
        have a worker. The supervisor refuses the same file, so a request written for it would
        only be dropped later. Both paths refuse it, with one exit code and one message, against
        a real corrupt file (nothing is mocked: the loader and the dispatch are the real ones)."""
        from claude_task_runner.cli import queue_cmd
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        state_path_for(queue_dir, "t1").write_text("not yaml: ][", encoding="utf-8")
        monkeypatch.setattr(queue_cmd, "_supervisor_is_alive", lambda qd: supervisor_alive)
        # No wait: the supervised path polls for the task to start (60 s by default), so a
        # regression that wrote the request would hang here instead of failing the exit code.
        args = ["force-dispatch", "t1", "--queue", str(queue_dir), "--wait-seconds", "0"]
        result = runner_cli.invoke(app, [*args, "--json"] if as_json else args)
        assert result.exit_code == 2, result.output
        if as_json:
            payload = json.loads(result.stdout)
            assert payload["ok"] is False
            message = payload["error"]
        else:
            assert "force-dispatch failed:" in result.stdout
            message = " ".join(result.stdout.split())
        assert "state YAML is unreadable/corrupt" in message
        if as_json:  # the console wraps a long path in the human form
            assert str(state_path_for(queue_dir, "t1")) in message
        # Nothing was written for the supervisor to pick up, and nothing was dispatched.
        requests = fd_mod.force_dispatch_dir(queue_dir)
        assert not requests.exists() or list(requests.iterdir()) == []
        assert not fd_mod.request_path(queue_dir, "t1").exists()

    def test_both_paths_give_the_same_message(
        self, queue_dir: Path, runner_cli: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.cli import queue_cmd
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        state_path_for(queue_dir, "t1").write_text("not yaml: ][", encoding="utf-8")
        errors = []
        for alive in (False, True):
            monkeypatch.setattr(queue_cmd, "_supervisor_is_alive", lambda qd, alive=alive: alive)
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "0",
                    "--json",
                ],
            )
            assert result.exit_code == 2
            errors.append(json.loads(result.stdout)["error"])
        assert errors[0] == errors[1]

    def test_a_missing_state_is_still_dispatchable(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """No state file at all is a task never dispatched, which is what a force is for."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        fake_state = TaskState(task_id="t1", status="completed", attempts=1, stop_reason="end_turn")
        with patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
            return_value=fake_state,
        ):
            result = runner_cli.invoke(
                app, ["force-dispatch", "t1", "--queue", str(queue_dir), "--json"]
            )
        assert result.exit_code == 0
        assert json.loads(result.stdout)["status"] == "completed"

    def test_synchronous_error_human_output(self, queue_dir: Path, runner_cli: CliRunner) -> None:
        """ForceDispatchError surfaces as a red error line in non-JSON mode."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        with patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
            side_effect=fd_mod.ForceDispatchError("hook failed"),
        ):
            result = runner_cli.invoke(app, ["force-dispatch", "t1", "--queue", str(queue_dir)])
        assert result.exit_code == 2
        assert "force-dispatch failed" in result.stdout

    @pytest.mark.parametrize("as_json", [False, True], ids=["human", "json"])
    def test_a_worker_the_dispatch_could_not_stop_is_reported(
        self, queue_dir: Path, runner_cli: CliRunner, as_json: bool
    ) -> None:
        """dispatch() raises DispatchError when its loop failed and it could
        not stop the worker, having parked the task. That is reported as the
        refusals are, exit 2, not as a traceback."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        message = (
            "task t1: dispatch loop raised RuntimeError: boom; worker pid=4242 "
            "could not be stopped and is parked"
        )
        with patch(
            "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
            side_effect=dispatcher_mod.DispatchError(message),
        ):
            result = runner_cli.invoke(
                app, ["force-dispatch", "t1", "--queue", str(queue_dir), *(["--json"] * as_json)]
            )
        assert result.exit_code == 2
        if as_json:
            assert json.loads(result.stdout) == {"ok": False, "error": message}
        else:
            assert " ".join(result.stdout.split()) == f"force-dispatch failed: {message}"

    def test_supervised_picked_up_human_output(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """Supervised path with picked_up=True prints the running confirmation."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        with (
            patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=True),
            patch("claude_task_runner.cli.queue_cmd._poll_until_running", return_value=True),
        ):
            result = runner_cli.invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "1",
                ],
            )
        assert result.exit_code == 0
        assert "entered `running` status" in result.stdout

    def test_supervised_timeout_while_the_request_waits_for_a_slot(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """The request file is still there, so the note may say it persists.

        The supervisor's tick during the wait leaves the request: its only
        slot is taken and ``--over-limit`` was not given.
        """
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")

        def supervisor_tick(qd: Path, task_id: str, wait_seconds: float) -> bool:
            fd_mod.tick_consume(
                queue_dir=qd,
                settings=_make_settings(max_c=1),
                clock=RealClock(),
                in_flight_slots={"other": _slot("other", threading.Thread(target=lambda: None))},
            )
            return False

        with (
            patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=True),
            patch(
                "claude_task_runner.cli.queue_cmd._poll_until_running",
                side_effect=supervisor_tick,
            ),
        ):
            result = runner_cli.invoke(
                app,
                ["force-dispatch", "t1", "--queue", str(queue_dir), "--wait-seconds", "1"],
                # COLUMNS keeps Rich from wrapping the long request path.
                env={"COLUMNS": "1000"},
            )

        request = fd_mod.request_path(queue_dir.resolve(), "t1")
        assert result.exit_code == 0, result.stdout
        assert request.exists()
        assert result.stdout == (
            f"request written: {request}\n"
            "supervisor will pick it up on the next tick (allow_over_limit=False).\n"
            "task t1 still not running after 1.0s — the queue's concurrency ceiling "
            "may be full. The request file persists; the task will dispatch on the "
            "next free slot.\n"
        )

    def test_supervised_timeout_after_the_supervisor_drops_the_request(
        self, queue_dir: Path, runner_cli: CliRunner
    ) -> None:
        """The request file is gone, so the note must not say it persists.

        The task finished after the CLI checked its status, so the
        supervisor's tick drops the request as no longer dispatchable, and
        the task never reaches ``running``.
        """
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")

        def supervisor_tick(qd: Path, task_id: str, wait_seconds: float) -> bool:
            write_state_atomic(
                TaskState(task_id=task_id, status="completed"),
                state_path_for(qd, task_id),
            )
            fd_mod.tick_consume(
                queue_dir=qd,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots={},
            )
            return False

        with (
            patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=True),
            patch(
                "claude_task_runner.cli.queue_cmd._poll_until_running",
                side_effect=supervisor_tick,
            ),
        ):
            result = runner_cli.invoke(
                app,
                ["force-dispatch", "t1", "--queue", str(queue_dir), "--wait-seconds", "1"],
                env={"COLUMNS": "1000"},
            )

        request = fd_mod.request_path(queue_dir.resolve(), "t1")
        assert result.exit_code == 0, result.stdout
        assert not request.exists()
        assert result.stdout == (
            f"request written: {request}\n"
            "supervisor will pick it up on the next tick (allow_over_limit=False).\n"
            "task t1 still not running after 1.0s, and its request file is gone: the "
            "supervisor either dispatched the task (its pre-dispatch hook may still be "
            "running, or may have deferred it) or dropped the request, logging a WARNING "
            "that says why. Check `queue show t1`.\n"
        )

    def test_poll_until_running_observes_terminal_status(self, queue_dir: Path) -> None:
        """A completed/failed/awaiting_sidecar state also returns True — the
        task raced through 'running'. Covers queue_cmd.py:878.
        """
        from claude_task_runner.cli.queue_cmd import _poll_until_running

        _make_task(queue_dir, "t1")
        _seed_state(queue_dir, "t1", "completed")
        assert _poll_until_running(queue_dir, "t1", wait_seconds=1.0) is True

    def test_poll_until_running_handles_corrupt_state(self, queue_dir: Path) -> None:
        """Corrupt state YAML is treated as status=None and the loop continues.
        Covers queue_cmd.py:872-873.
        """
        from claude_task_runner.cli.queue_cmd import _poll_until_running

        _make_task(queue_dir, "t1")
        state_path_for(queue_dir, "t1").write_text("not yaml: ][", encoding="utf-8")
        # Loop returns False (never sees a real running status) within the budget.
        assert _poll_until_running(queue_dir, "t1", wait_seconds=0.6) is False


class TestForceDispatchReadinessGate:
    """Force overrides the THROTTLE, not a missing input (ADR-0030).

    A `requires` element says the file this run reads is not on disk. Forcing
    past one buys a worker that can only discover the gap, file a sidecar and
    exit — the dispatch/re-file loop the gate exists to prevent. So both
    force paths enforce it, and both say which element is missing. The CLI
    checks too, before it writes a request or dispatches, so the operator
    hears it rather than the supervisor dropping the request unseen.
    """

    def test_tick_consume_refuses_task_with_unmet_requirement(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/missing.md"}])
        _seed_state(queue_dir, "t1", "pending")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)

        with patch.object(fd_mod, "_spawn_dispatch_thread") as spawn:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots={},
            )

        assert n == 0
        spawn.assert_not_called()

    def test_tick_consume_consumes_the_refused_request(self, queue_dir: Path) -> None:
        """Dropped, not left to fire later: a "force NOW" that silently
        re-arms itself would surprise the operator, and the ordinary selector
        admits the task the tick after the file appears anyway."""
        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/missing.md"}])
        _seed_state(queue_dir, "t1", "pending")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)

        with patch.object(fd_mod, "_spawn_dispatch_thread"):
            fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots={},
            )

        assert fd_mod.list_requests(queue_dir) == []

    def test_tick_consume_dispatches_once_requirement_is_met(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/present.md"}])
        _seed_state(queue_dir, "t1", "pending")
        target = queue_dir / "inputs" / "present.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("trimmed", encoding="utf-8")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)

        with patch.object(fd_mod, "_spawn_dispatch_thread") as spawn:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots={},
            )

        assert n == 1
        spawn.assert_called_once()

    def test_dispatch_synchronously_raises_naming_the_missing_element(
        self, queue_dir: Path
    ) -> None:
        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/missing.md"}])
        _seed_state(queue_dir, "t1", "pending")

        with pytest.raises(fd_mod.ForceDispatchError, match=r"missing\.md"):
            fd_mod.dispatch_synchronously(
                task_id="t1",
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
            )

    @pytest.mark.parametrize("supervisor_alive", [False, True])
    def test_cli_refuses_before_dispatching_or_writing_a_request(
        self, queue_dir: Path, supervisor_alive: bool
    ) -> None:
        """With a supervisor running the CLI used to write the request and
        report ``ok``, leaving tick_consume to drop it with only a log line."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(
            queue_dir,
            "t1",
            requires=[
                {"kind": "file", "path": "inputs/a.md"},
                {"kind": "file", "path": "inputs/b.md", "note": "trimmed paper"},
            ],
        )
        with (
            patch(
                "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
                return_value=supervisor_alive,
            ),
            patch("claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously") as sync,
        ):
            # --wait-seconds 0: were the request written, the CLI would
            # otherwise poll for the default 60 s before failing the test.
            result = CliRunner().invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "0",
                    "--json",
                ],
            )

        inputs = queue_dir.resolve() / "inputs"
        unmet = [
            f"missing file: {inputs / 'a.md'}",
            f"missing file: {inputs / 'b.md'} (trimmed paper)",
        ]
        assert result.exit_code == 2, result.stdout
        assert json.loads(result.stdout) == {
            "ok": False,
            "error": f"task t1 has 2 unmet readiness requirement(s): {unmet[0]}; {unmet[1]}",
            "unmet": unmet,
        }
        sync.assert_not_called()
        assert fd_mod.list_requests(queue_dir) == []

    @pytest.mark.parametrize("supervisor_alive", [False, True])
    def test_cli_human_output_keeps_a_bracketed_path(
        self, queue_dir: Path, supervisor_alive: bool
    ) -> None:
        """Printed without Rich markup, which would drop the ``[draft]``."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/[draft]/a.md"}])
        with (
            patch(
                "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
                return_value=supervisor_alive,
            ),
            patch("claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously") as sync,
        ):
            result = CliRunner().invoke(
                app, ["force-dispatch", "t1", "--queue", str(queue_dir), "--wait-seconds", "0"]
            )

        missing = queue_dir.resolve() / "inputs" / "[draft]" / "a.md"
        assert result.exit_code == 2
        assert result.stdout == (
            f"task t1 has 1 unmet readiness requirement(s): missing file: {missing}\n"
        )
        sync.assert_not_called()
        assert fd_mod.list_requests(queue_dir) == []

    def test_cli_writes_the_request_once_the_requirement_is_met(self, queue_dir: Path) -> None:
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/present.md"}])
        target = queue_dir / "inputs" / "present.md"
        target.parent.mkdir(parents=True)
        target.write_text("trimmed", encoding="utf-8")
        with (
            patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=True),
            patch("claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously") as sync,
        ):
            result = CliRunner().invoke(
                app,
                [
                    "force-dispatch",
                    "t1",
                    "--queue",
                    str(queue_dir),
                    "--wait-seconds",
                    "0",
                    "--json",
                ],
            )

        request = fd_mod.request_path(queue_dir.resolve(), "t1")
        assert result.exit_code == 0, result.stdout
        assert json.loads(result.stdout) == {
            "ok": True,
            "mode": "supervised",
            "request_path": str(request),
            "running": False,
            "allow_over_limit": False,
            "deferred_reason": None,
        }
        assert request.exists()
        sync.assert_not_called()

    def test_cli_dispatches_synchronously_once_the_requirement_is_met(
        self, queue_dir: Path
    ) -> None:
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1", requires=[{"kind": "file", "path": "inputs/present.md"}])
        target = queue_dir / "inputs" / "present.md"
        target.parent.mkdir(parents=True)
        target.write_text("trimmed", encoding="utf-8")
        done = TaskState(task_id="t1", status="completed", attempts=1, stop_reason="end_turn")
        with (
            patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=False),
            patch(
                "claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously",
                return_value=done,
            ) as sync,
        ):
            result = CliRunner().invoke(
                app, ["force-dispatch", "t1", "--queue", str(queue_dir), "--json"]
            )

        assert result.exit_code == 0, result.stdout
        assert json.loads(result.stdout) == {
            "ok": True,
            "mode": "synchronous",
            "status": "completed",
            "attempts": 1,
            "stop_reason": "end_turn",
            "deferred_reason": None,
        }
        sync.assert_called_once_with(
            task_id="t1",
            queue_dir=queue_dir.resolve(),
            settings=ANY,
            clock=ANY,
            claude_executable="claude",
            allow_live_worker=False,
        )
        assert fd_mod.list_requests(queue_dir) == []


SONNET_MAX_ERROR = (
    "effort 'max' not in accepted set for model 'claude-sonnet-4-6': ['high', 'low', 'medium']"
)


class TestForceDispatchEffortGate:
    """Force overrides the THROTTLE, not the task's configuration (ADR-0010).

    A (model, effort) pair the queue's [effort_levels] rejects is an authoring
    error to fix. Every force path refuses it and says why: the CLI before it
    writes a request, the supervisor's tick_consume when it reads one, and the
    synchronous path before it spawns.
    """

    def test_tick_consume_refuses_and_drops_the_request(
        self, queue_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _make_task(queue_dir, "t1", model="claude-sonnet-4-6", effort="max")
        _seed_state(queue_dir, "t1", "pending")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)

        with (
            patch.object(fd_mod, "_spawn_dispatch_thread") as spawn,
            caplog.at_level(logging.WARNING, logger="claude_task_runner.runner.force_dispatch"),
        ):
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
                in_flight_slots={},
            )

        assert n == 0
        spawn.assert_not_called()
        assert fd_mod.list_requests(queue_dir) == []
        assert [r.getMessage() for r in caplog.records] == [
            f"force-dispatch t1: invalid effort ({SONNET_MAX_ERROR}); dropping request — "
            "force overrides the throttle, not the task's configuration"
        ]

    def test_tick_consume_checks_the_settings_it_is_handed(self, queue_dir: Path) -> None:
        """A pair only the queue's own [effort_levels] accepts is forced."""
        _make_task(queue_dir, "t1", model="claude-custom-1", effort="low")
        _seed_state(queue_dir, "t1", "pending")
        fd_mod.write_request(queue_dir, "t1", allow_over_limit=True)
        settings = _make_settings()
        settings.effort_levels = {"claude-custom-1": ["low"]}

        with patch.object(fd_mod, "_spawn_dispatch_thread") as spawn:
            n = fd_mod.tick_consume(
                queue_dir=queue_dir,
                settings=settings,
                clock=RealClock(),
                in_flight_slots={},
            )

        assert n == 1
        spawn.assert_called_once()

    def test_dispatch_synchronously_raises_naming_the_error(self, queue_dir: Path) -> None:
        _make_task(queue_dir, "t1", model="claude-sonnet-4-6", effort="max")
        _seed_state(queue_dir, "t1", "pending")

        with (
            patch.object(fd_mod.dispatcher_mod, "dispatch") as dispatch,
            pytest.raises(fd_mod.ForceDispatchError) as exc_info,
        ):
            fd_mod.dispatch_synchronously(
                task_id="t1",
                queue_dir=queue_dir,
                settings=_make_settings(),
                clock=RealClock(),
            )

        assert str(exc_info.value) == f"task t1 has an invalid effort: {SONNET_MAX_ERROR}"
        dispatch.assert_not_called()

    @pytest.mark.parametrize("supervisor_alive", [False, True])
    def test_cli_refuses_before_dispatching_or_writing_a_request(
        self, queue_dir: Path, supervisor_alive: bool
    ) -> None:
        """With a supervisor running the CLI would otherwise report ``ok`` and
        leave the supervisor to drop the request out of the operator's sight."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1", model="claude-sonnet-4-6", effort="max")
        with (
            patch(
                "claude_task_runner.cli.queue_cmd._supervisor_is_alive",
                return_value=supervisor_alive,
            ),
            patch("claude_task_runner.cli.queue_cmd.fd_mod.dispatch_synchronously") as sync,
        ):
            result = CliRunner().invoke(
                app, ["force-dispatch", "t1", "--queue", str(queue_dir), "--json"]
            )

        assert result.exit_code == 2, result.stdout
        assert json.loads(result.stdout) == {
            "ok": False,
            "error": f"task t1 has an invalid effort: {SONNET_MAX_ERROR}",
        }
        sync.assert_not_called()
        assert fd_mod.list_requests(queue_dir) == []

    def test_cli_human_output_keeps_the_accepted_set(self, queue_dir: Path) -> None:
        """Printed without Rich markup, so no bracketed text is swallowed."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1", model="claude-sonnet-4-6", effort="max")
        result = CliRunner().invoke(app, ["force-dispatch", "t1", "--queue", str(queue_dir)])

        assert result.exit_code == 2
        assert " ".join(result.stdout.split()) == (
            f"task t1 has an invalid effort: {SONNET_MAX_ERROR}"
        )


class TestAWorkerThatCannotStart:
    """``force-dispatch`` retries a ``deferred`` task at once, and says why a
    worker could not be started instead of a bare ``status=deferred``."""

    @pytest.fixture
    def runner_cli(self) -> CliRunner:
        return CliRunner()

    def _queue_toml(self, queue_dir: Path, tmp_path: Path) -> Path:
        acct = tmp_path / "acct"
        acct.mkdir()
        config = queue_dir / "claude_runner.toml"
        config.write_text(
            '[claude]\nexecutable = "no-such-claude-binary-ctr-test"\n\n'
            f'[[accounts]]\nname = "work"\nconfig_dir = "{acct}"\n',
            encoding="utf-8",
        )
        return config

    @pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
    def test_the_synchronous_path_prints_the_reason(
        self, queue_dir: Path, tmp_path: Path, runner_cli: CliRunner, as_json: bool
    ) -> None:
        """A task already parked for this reason is accepted (``deferred`` is
        dispatchable here), tried again, and parked again."""
        from claude_task_runner.cli.queue_cmd import app

        self._queue_toml(queue_dir, tmp_path)
        _make_task(queue_dir, "t1")
        write_state_atomic(
            TaskState(
                task_id="t1",
                status="deferred",
                deferral_count=1,
                deferred_reason="cannot start the worker: earlier",
                next_eligible_at=datetime.now(UTC) + timedelta(hours=1),
            ),
            state_path_for(queue_dir, "t1"),
        )
        args = ["force-dispatch", "t1", "--queue", str(queue_dir)]
        result = runner_cli.invoke(
            app, [*args, "--json"] if as_json else args, env={"COLUMNS": "1000"}
        )
        reason = "cannot start the worker: claude binary not found: no-such-claude-binary-ctr-test"
        assert result.exit_code == 0, result.output
        if as_json:
            assert json.loads(result.stdout) == {
                "ok": True,
                "mode": "synchronous",
                "status": "deferred",
                "attempts": 0,
                "stop_reason": "worker_start_deferred",
                "deferred_reason": reason,
            }
        else:
            assert result.stdout == (
                "task t1 finished with status=deferred, attempts=0, "
                "stop_reason=worker_start_deferred\n"
                f"deferred: {reason}\n"
            )
        state = load_state(state_path_for(queue_dir, "t1"))
        assert (state.status, state.deferral_count, state.deferred_reason) == (
            "deferred",
            2,
            reason,
        )

    @pytest.mark.parametrize(
        ("when", "says_why"),
        [("after-the-request", True), ("before-the-request", False)],
    )
    def test_the_supervised_path_says_the_worker_could_not_start(
        self, queue_dir: Path, runner_cli: CliRunner, when: str, says_why: bool
    ) -> None:
        """Only a deferral written for this request is reported as its outcome."""
        from claude_task_runner.cli.queue_cmd import app

        _make_task(queue_dir, "t1")
        reason = "cannot start the worker: CLAUDE_CONFIG_DIR does not exist: /mnt/acct"

        def supervisor_tick(qd: Path, task_id: str, wait_seconds: float) -> bool:
            fd_mod.consume_request(qd, task_id)
            finished = datetime.now(UTC) - (
                timedelta(hours=1) if when == "before-the-request" else timedelta(0)
            )
            write_state_atomic(
                TaskState(
                    task_id=task_id,
                    status="deferred",
                    deferred_reason=reason,
                    stop_reason="worker_start_deferred",
                    last_finished_at=finished,
                ),
                state_path_for(qd, task_id),
            )
            return False

        with (
            patch("claude_task_runner.cli.queue_cmd._supervisor_is_alive", return_value=True),
            patch(
                "claude_task_runner.cli.queue_cmd._poll_until_running",
                side_effect=supervisor_tick,
            ),
        ):
            result = runner_cli.invoke(
                app,
                ["force-dispatch", "t1", "--queue", str(queue_dir), "--wait-seconds", "1"],
                env={"COLUMNS": "1000"},
            )
        assert result.exit_code == 0, result.stdout
        last = result.stdout.splitlines()[-1]
        if says_why:
            assert last == (
                "task t1 was dispatched, but its worker could not be started, so it is "
                f"deferred again: {reason}. Fix that, then force-dispatch it again; the "
                "supervisor also retries it once its cooldown has passed."
            )
        else:
            assert last.startswith("task t1 still not running after 1.0s, and its request")


@pytest.mark.parametrize(("agent", "daemon"), [(None, False), ("picasso", True)])
def test_a_lease_dispatch_thread_is_a_daemon(
    queue_dir: Path, agent: str | None, daemon: bool
) -> None:
    """A lease's worker runs on its agent and the next supervisor follows the lease, so
    a fast stop need not join its thread, with adoption off as well."""
    _make_task(queue_dir, "t1")
    fd_mod.write_request(queue_dir, "t1")
    settings = _make_settings(max_c=2)
    settings.agent_of = lambda _account: agent
    in_flight: dict[str, DispatchSlot] = {}
    release = threading.Event()
    with patch(
        "claude_task_runner.runner.orchestrator._dispatch_one_safely",
        side_effect=lambda *a, **k: release.wait(5),
    ):
        fd_mod.tick_consume(
            queue_dir=queue_dir, settings=settings, clock=RealClock(), in_flight_slots=in_flight
        )
        assert in_flight["t1"].thread.daemon is daemon
        release.set()
        in_flight["t1"].thread.join(timeout=5)
