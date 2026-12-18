"""A task its provider refused goes to another account of its tier (ADR-0045, update of
2026-12-18).

An ``agy`` run whose result says the content safety filter blocked it is recorded as
``provider_refused`` against its backend, its account's quota pool and its model. The
run does not count toward the circuit breaker, the task goes back to ``pending`` with no
session, and routing gives it to no account with that backend, pool and model; when none
is left the task is deferred, never failed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.backends.agy.stream import parse_lines
from claude_task_runner.backends.base import RefusalCode
from claude_task_runner.backends.routing import (
    Serving,
    account_serving,
    hold_reason,
)
from claude_task_runner.cli.queue_cmd import app as queue_app
from claude_task_runner.clock import RealClock
from claude_task_runner.config.loader import resolve_accounts
from claude_task_runner.config.schema import FailureClassifierSettings, Settings
from claude_task_runner.queue.schema import (
    ProviderRefusal,
    RunRecord,
    Task,
    TaskState,
    TokenUsage,
)
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    state_write_lock,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.caps import CapViolation
from claude_task_runner.runner.dispatcher import (
    PROVIDER_REFUSED_STOP_REASON,
    StartRefused,
    _count_trailing_failures,
    _finalize_state,
    _write_start_state,
)
from claude_task_runner.runner.effort_levels import NO_BACKEND_HOLD_PREFIX
from claude_task_runner.runner.force_dispatch import _pick_account
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.runner.stream import StreamSummary
from claude_task_runner.supervisor.states import SupervisorSnapshot, SupervisorState

from ._agy_refusal import BLOCKED_ERROR, BLOCKED_LINES
from .test_agy_routing import _state as _account_state
from .test_model_tiers import ALL_OPEN, STRONG, THROTTLED, _tiered

FIXTURES = Path(__file__).parent.parent / "fixtures" / "agy"
WHEN = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
BLOCKED = BLOCKED_ERROR
OPUS = "claude-opus-5-5"
REFUSED_3P = ProviderRefusal(backend="agy", pool="3p", model=OPUS, refused_at=WHEN, error=BLOCKED)
REFUSAL_TEXT = (
    f"agy pool '3p' refused model 'claude-opus-5-5' at {WHEN.isoformat()} "
    "(queue forget-refusals clears it)"
)
THRESHOLD_3 = FailureClassifierSettings(failure_circuit_breaker_threshold=3)
RESUME = SpawnPlan(
    strategy=ResumeStrategy.RESUME, session_id="s-blocked", prompt="p", extra_args=[]
)


def _blocked_summary() -> StreamSummary:
    """The stream of the live attempt the content filter blocked, through agy's parser."""
    summary = StreamSummary()
    for _ in parse_lines(BLOCKED_LINES, summary=summary):
        pass
    return summary


def _run(attempt: int, *, stop_reason: str = "error", model: str | None = OPUS) -> RunRecord:
    return RunRecord(
        attempt=attempt,
        started_at=WHEN,
        finished_at=WHEN,
        stop_reason=stop_reason,
        error="boom",
        duration_s=1.0,
        usage=TokenUsage(),
        account="ag.3p",
        backend="agy",
        model=model,
        effort="medium",
        pid=4242,
    )


def _prior(runs: list[RunRecord] | None = None, **fields: Any) -> TaskState:
    """A task running its third attempt on ``ag.3p``, resuming the session it made there."""
    return TaskState(
        task_id="t1",
        status="running",
        attempts=3,
        session_id="s-blocked",
        session_account="ag.3p",
        session_backend="agy",
        session_model=OPUS,
        session_effort="medium",
        resume_attempts=2,
        backend="agy",
        model=OPUS,
        effort="medium",
        runs=runs or [],
        **fields,
    )


def _finalize(prior: TaskState, run: RunRecord, **kwargs: Any) -> tuple[TaskState, RunRecord]:
    return _finalize_state(
        prior=prior,
        plan=RESUME,
        run=run,
        summary=kwargs.pop("summary", _blocked_summary()),
        cap_violation=None,
        settings_failure_classifier=THRESHOLD_3,
        pool=kwargs.pop("pool", "3p"),
        **kwargs,
    )


class TestTheRefusedRunIsRecorded:
    def test_the_task_goes_back_to_pending_with_the_refusal_and_no_session(self) -> None:
        new, run = _finalize(_prior(), _run(3))
        assert run.stop_reason == PROVIDER_REFUSED_STOP_REASON
        assert run.error == (
            f"agy pool '3p' refused model 'claude-opus-5-5' at {WHEN.isoformat()}: {BLOCKED}"
        )
        assert new.status == "pending"
        assert new.provider_refusals == [REFUSED_3P]
        assert (new.attempts, new.runs) == (3, [run])
        assert (
            new.session_id,
            new.session_account,
            new.session_backend,
            new.session_model,
            new.session_effort,
            new.resume_attempts,
        ) == (None, None, None, None, None, 0)

    def test_an_earlier_refusal_is_kept(self) -> None:
        gemini = REFUSED_3P.model_copy(update={"pool": "gemini", "model": "gemini-4-neon"})
        new, _ = _finalize(_prior(provider_refusals=[gemini]), _run(3))
        assert new.provider_refusals == [gemini, REFUSED_3P]

    def test_the_model_comes_from_the_running_state_when_the_run_has_none(self) -> None:
        new, run = _finalize(_prior(), _run(3, model=None))
        assert run.model == OPUS
        assert new.provider_refusals == [REFUSED_3P]

    def test_a_run_with_no_model_at_all_is_an_ordinary_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        prior = _prior().model_copy(update={"model": None})
        new, run = _finalize(prior, _run(3, model=None))
        assert (new.status, run.stop_reason, new.provider_refusals) == ("failed", "error", [])
        assert "the run records no model; it is recorded as a failure" in caplog.text

    def test_a_cap_that_stopped_the_run_first_wins(self) -> None:
        violation = CapViolation(which="tokens", observed=2.0, cap=1.0)
        new, run = _finalize_state(
            prior=_prior(),
            plan=RESUME,
            run=_run(3),
            summary=_blocked_summary(),
            cap_violation=violation,
            settings_failure_classifier=THRESHOLD_3,
            pool="3p",
        )
        assert new.provider_refusals == []
        assert run.stop_reason != PROVIDER_REFUSED_STOP_REASON

    def test_another_error_is_an_ordinary_failure(self) -> None:
        summary = StreamSummary()
        lines = (FIXTURES / "error_invalid_model.ndjson").read_text().splitlines()
        for _ in parse_lines(lines, summary=summary):
            pass
        new, run = _finalize(_prior(), _run(3), summary=summary)
        assert (new.status, new.provider_refusals) == ("failed", [])
        assert new.session_account == "ag.3p"
        assert run.stop_reason == "error"


class TestTheCircuitBreakerPassesOverIt:
    def test_a_refusal_between_two_failures_neither_breaks_nor_adds_to_the_count(
        self,
    ) -> None:
        refused = _run(2, stop_reason=PROVIDER_REFUSED_STOP_REASON)
        assert _count_trailing_failures([_run(1), refused, _run(3)]) == 2

    def test_a_refusal_after_two_failures_does_not_trip_the_breaker(self) -> None:
        new, _ = _finalize(_prior([_run(1), _run(2)]), _run(3))
        assert new.status == "pending"

    def test_the_failure_after_it_trips_the_breaker_on_the_three_failures(self) -> None:
        refused = _run(3, stop_reason=PROVIDER_REFUSED_STOP_REASON)
        summary = StreamSummary()
        new, _ = _finalize(_prior([_run(1), _run(2), refused]), _run(4), summary=summary)
        assert new.status == "failed_circuit_breaker"


def _task(**fields: Any) -> Task:
    return Task(id="t1", title="t", prompt="p", needs_capabilities=[], **fields)


def _serving(settings: Settings, account: str, *refused: ProviderRefusal) -> Serving:
    served = account_serving(_task(tier="strong"), account, settings, refused=refused)
    assert isinstance(served, Serving), served
    return served


class TestRoutingSkipsWhatWasRefused:
    def test_the_refusing_pool_no_longer_serves_the_row(self, tmp_path: Path) -> None:
        refused = account_serving(
            _task(tier="strong"), "ag.3p", _tiered(tmp_path), refused=[REFUSED_3P]
        )
        assert not isinstance(refused, Serving)
        assert refused.detail == (
            f"'claude-opus-5-5' at effort 'medium' on agy: {REFUSAL_TEXT}; "
            "'gemini-4-neon' at effort 'medium' on agy: model 'gemini-4-neon' draws on quota "
            "pool 'gemini', this account's pool is '3p'; 'gemini-4-carbon' at effort 'medium' "
            "on agy: model 'gemini-4-carbon' draws on quota pool 'gemini', this account's "
            "pool is '3p'"
        )

    def test_its_only_row_refused_is_a_provider_refusal(self, tmp_path: Path) -> None:
        refused = account_serving(
            _task(model=OPUS, pin_model=True), "ag.3p", _tiered(tmp_path), refused=[REFUSED_3P]
        )
        assert not isinstance(refused, Serving)
        assert (refused.code, refused.detail) == (
            RefusalCode.PROVIDER_REFUSED,
            REFUSAL_TEXT,
        )

    def test_the_same_model_on_the_claude_backend_still_serves_it(self, tmp_path: Path) -> None:
        assert _serving(_tiered(tmp_path), "native", REFUSED_3P).ask.model == OPUS

    def test_another_pool_takes_its_next_row(self, tmp_path: Path) -> None:
        neon = REFUSED_3P.model_copy(update={"pool": "gemini", "model": "gemini-4-neon"})
        assert _serving(_tiered(tmp_path), "ag.gemini", neon).ask.model == "gemini-4-carbon"

    def test_a_refusal_of_another_pool_changes_nothing_here(self, tmp_path: Path) -> None:
        other = REFUSED_3P.model_copy(update={"pool": "gemini"})
        assert _serving(_tiered(tmp_path), "ag.3p", other).ask.model == OPUS


def _write(qd: Path, task: Task, state: TaskState) -> None:
    write_task_atomic(task, task_path_for(qd, task.id))
    write_state_atomic(state, state_path_for(qd, task.id))


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _route(qd: Path, settings: Settings, task: Task, states: dict[str, Any]) -> str | None:
    return orch_mod._route(
        task,
        queue_dir=qd,
        settings=settings,
        accounts_by_name={a.name: a for a in resolve_accounts(settings).accounts},
        account_states=states,
        in_flight=[],
        broken=None,
        now=WHEN,
        read_only=True,
    ).account


class TestTheNextDispatch:
    """The selector reads the refusals from the state the refused run left."""

    def test_it_goes_to_another_account_of_the_tier(self, tmp_path: Path, queue_dir: Path) -> None:
        settings = _tiered(tmp_path)
        task = _task(tier="strong")
        states = {**ALL_OPEN, "native": THROTTLED}
        _write(queue_dir, task, TaskState(task_id="t1", status="pending"))
        assert _route(queue_dir, settings, task, states) == "ag.3p"
        after, _ = _finalize(_prior(), _run(3))
        write_state_atomic(after, state_path_for(queue_dir, "t1"))
        assert _route(queue_dir, settings, task, states) == "ag.gemini"

    def test_no_affinity_pulls_it_back_to_the_refusing_account(
        self, tmp_path: Path, queue_dir: Path
    ) -> None:
        """The refusing account is the only one open: without the refusal recorded the
        session's affinity, or the tier, would send the task straight back."""
        settings = _tiered(tmp_path)
        task = _task(tier="strong")
        states = {
            "native": THROTTLED,
            "ag.3p": _account_state(),
            "ag.gemini": THROTTLED,
        }
        after, _ = _finalize(_prior(), _run(3))
        _write(queue_dir, task, after)
        assert after.session_host_account() is None
        assert _route(queue_dir, settings, task, states) is None

    def test_a_session_past_its_affinity_does_not_route_back_to_the_refusing_pool(
        self, tmp_path: Path, queue_dir: Path
    ) -> None:
        """The task was refused on ag.3p, then ran on native; native is throttled and
        the session has expired, so the task re-routes as if it had none."""
        settings = _tiered(tmp_path)
        task = _task(tier="strong")
        states = {"native": THROTTLED, "ag.3p": _account_state(), "ag.gemini": THROTTLED}
        stale = WHEN - timedelta(days=1)
        state = TaskState(
            task_id="t1",
            status="pending",
            session_id="s-native",
            session_account="native",
            last_finished_at=stale,
        )
        _write(queue_dir, task, state)
        assert _route(queue_dir, settings, task, states) == "ag.3p"
        _write(queue_dir, task, state.model_copy(update={"provider_refusals": [REFUSED_3P]}))
        assert _route(queue_dir, settings, task, states) is None

    def test_a_tier_ordered_by_utilisation_skips_the_refused_pool(
        self, tmp_path: Path, queue_dir: Path
    ) -> None:
        """By utilisation ag.gemini (0%) comes first, then ag.3p (10%), then native."""
        settings = _tiered(tmp_path, tiers={"strong": {"rows": STRONG, "order": "utilisation"}})
        task = _task(tier="strong")
        _write(queue_dir, task, TaskState(task_id="t1", status="pending"))
        assert _route(queue_dir, settings, task, ALL_OPEN) == "ag.gemini"
        gemini = [
            REFUSED_3P.model_copy(update={"pool": "gemini", "model": m})
            for m in ("gemini-4-neon", "gemini-4-carbon")
        ]
        refused = TaskState(task_id="t1", status="pending", provider_refusals=gemini)
        write_state_atomic(refused, state_path_for(queue_dir, "t1"))
        assert _route(queue_dir, settings, task, ALL_OPEN) == "ag.3p"
        write_state_atomic(
            refused.model_copy(update={"provider_refusals": [*gemini, REFUSED_3P]}),
            state_path_for(queue_dir, "t1"),
        )
        assert _route(queue_dir, settings, task, ALL_OPEN) == "native"


class TestThePreviewAgreesWithDispatch:
    def test_no_account_is_free_when_only_the_refusing_one_is_open(
        self, tmp_path: Path, queue_dir: Path
    ) -> None:
        """The session's account is throttled, so the task waits for it; the preview
        says whether another account would take it if the session were dropped, and
        the refusing one would not."""
        settings = _tiered(tmp_path)
        task = _task(tier="strong")
        states = {"native": THROTTLED, "ag.3p": _account_state(), "ag.gemini": THROTTLED}
        snapshot = SupervisorSnapshot(
            state=SupervisorState.DISPATCHING, since=WHEN, accounts=states
        )
        state = TaskState(
            task_id="t1",
            status="pending",
            session_id="s-native",
            session_account="native",
            last_finished_at=WHEN,
        )
        _write(queue_dir, task, state)
        before = orch_mod.preview_selection(queue_dir, settings, snapshot=snapshot, now=WHEN)
        assert (before.routes, before.affinity_held) == ({"t1": None}, ["t1"])
        _write(queue_dir, task, state.model_copy(update={"provider_refusals": [REFUSED_3P]}))
        after = orch_mod.preview_selection(queue_dir, settings, snapshot=snapshot, now=WHEN)
        assert (after.routes, after.affinity_held) == ({"t1": None}, [])


class TestEveryRowRefusedIsADeferral:
    def _only_opus_on_agy(self, tmp_path: Path) -> Settings:
        return _tiered(tmp_path, tiers={"strong": {"rows": [{"backend": "agy", "model": OPUS}]}})

    def test_the_hold_names_the_refusal(self, tmp_path: Path) -> None:
        reason = hold_reason(
            _task(tier="strong"), self._only_opus_on_agy(tmp_path), refused=[REFUSED_3P]
        )
        assert reason == (
            f"{NO_BACKEND_HOLD_PREFIX}native: tier 'strong' has no row for the claude backend; "
            f"ag.3p: {REFUSAL_TEXT}; ag.gemini: model 'claude-opus-5-5' draws on quota pool "
            "'3p', this account's pool is 'gemini'"
        )

    def test_the_selector_holds_it_from_its_state(self, tmp_path: Path, queue_dir: Path) -> None:
        settings = self._only_opus_on_agy(tmp_path)
        task = _task(tier="strong")
        _write(queue_dir, task, TaskState(task_id="t1", status="pending"))
        check = orch_mod._servable_by(settings, queue_dir=queue_dir, now=WHEN)
        assert check is not None
        assert check(task) is None
        after, _ = _finalize(_prior(), _run(3))
        write_state_atomic(after, state_path_for(queue_dir, "t1"))
        assert check(task) == hold_reason(task, settings, refused=[REFUSED_3P])

    def test_a_task_pinned_to_the_refusing_account_is_held_naming_it(self, tmp_path: Path) -> None:
        task = _task(model=OPUS, pin_model=True, account="ag.3p")
        reason = hold_reason(task, _tiered(tmp_path), refused=[REFUSED_3P])
        assert reason == (
            f"{NO_BACKEND_HOLD_PREFIX}pinned account 'ag.3p' cannot take this task: {REFUSAL_TEXT}"
        )

    def test_a_pinned_model_only_refusing_accounts_serve_is_held(self, tmp_path: Path) -> None:
        both = [REFUSED_3P, REFUSED_3P.model_copy(update={"backend": "claude", "pool": None})]
        task = _task(model=OPUS, pin_model=True)
        assert hold_reason(task, _tiered(tmp_path), refused=both[:1]) is None
        reason = hold_reason(task, _tiered(tmp_path), refused=both)
        assert reason is not None
        assert "claude refused model 'claude-opus-5-5'" in reason
        assert "agy pool '3p' refused model 'claude-opus-5-5'" in reason


class TestForceDispatchAndTheBackstop:
    def _opus_on_agy_then_claude(self, tmp_path: Path) -> Settings:
        rows = [{"backend": "agy", "model": OPUS}, {"backend": "claude", "model": OPUS}]
        return _tiered(tmp_path, tiers={"strong": {"rows": rows}})

    def test_force_dispatch_picks_another_account(self, tmp_path: Path) -> None:
        settings = self._opus_on_agy_then_claude(tmp_path)
        task = _task(tier="strong")
        resolution = resolve_accounts(settings)
        first = _pick_account(task, None, resolution, settings=settings)
        assert first.account is not None and first.account.name == "ag.3p"
        pick = _pick_account(task, None, resolution, settings=settings, refused=[REFUSED_3P])
        assert pick.account is not None and pick.account.name == "native"

    def test_a_queued_force_request_reads_the_refusals_from_the_state(
        self, tmp_path: Path, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = self._opus_on_agy_then_claude(tmp_path)
        task = _task(tier="strong")
        after, _ = _finalize(_prior(), _run(3))
        _write(queue_dir, task, after)
        fd_mod.write_request(queue_dir, "t1")
        spawned: list[dict[str, Any]] = []
        monkeypatch.setattr(fd_mod, "_spawn_dispatch_thread", lambda **kw: spawned.append(kw))
        fd_mod.tick_consume(
            queue_dir=queue_dir, settings=settings, clock=RealClock(), in_flight_slots={}
        )
        assert [kw["account"] for kw in spawned] == ["native"]

    def test_a_synchronous_force_dispatch_pinned_to_the_refusing_account_is_refused(
        self, tmp_path: Path, queue_dir: Path
    ) -> None:
        settings = _tiered(tmp_path)
        task = _task(model=OPUS, pin_model=True, account="ag.3p")
        after, _ = _finalize(_prior(), _run(3))
        _write(queue_dir, task, after)
        with pytest.raises(fd_mod.ForceDispatchError) as raised:
            fd_mod.dispatch_synchronously(
                task_id="t1", queue_dir=queue_dir, settings=settings, clock=RealClock()
            )
        assert str(raised.value) == (
            f"task t1: account 'ag.3p' cannot take this task: provider_refused: {REFUSAL_TEXT}"
        )

    def test_the_dispatch_backstop_parks_a_refused_task(
        self, tmp_path: Path, queue_dir: Path
    ) -> None:
        settings = _tiered(tmp_path)
        task = _task(model=OPUS, pin_model=True)
        after, _ = _finalize(_prior(), _run(3))
        _write(queue_dir, task, after.model_copy(update={"status": "pending"}))
        calls: list[dict[str, Any]] = []
        with patch(
            "claude_task_runner.runner.orchestrator.dispatcher_mod.dispatch",
            side_effect=lambda **kw: calls.append(kw),
        ):
            orch_mod._dispatch_one_safely(
                task, queue_dir, settings, RealClock(), "claude", "", None, "ag.3p"
            )
        assert calls == []
        state = load_state(state_path_for(queue_dir, "t1"))
        assert state.status == "deferred"
        assert (state.deferred_reason or "").startswith(NO_BACKEND_HOLD_PREFIX)
        assert "provider_refused" in (state.deferred_reason or "")


class TestTheStateRecordsIt:
    def test_it_round_trips(self, tmp_path: Path) -> None:
        path = tmp_path / "t1.yaml"
        state = TaskState(task_id="t1", status="pending", provider_refusals=[REFUSED_3P])
        write_state_atomic(state, path)
        assert load_state(path) == state
        assert "provider_refusals:" in path.read_text()

    def test_it_is_not_written_while_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "t1.yaml"
        write_state_atomic(TaskState(task_id="t1", status="pending"), path)
        assert "provider_refusals" not in path.read_text()
        assert load_state(path).provider_refusals == []


class TestForgetRefusals:
    def _invoke(self, qd: Path, *args: str) -> Any:
        return CliRunner().invoke(queue_app, ["forget-refusals", "t1", "--queue", str(qd), *args])

    def _seed(self, qd: Path, **fields: Any) -> TaskState:
        state = TaskState(task_id="t1", **{"status": "pending", **fields})
        write_state_atomic(state, state_path_for(qd, "t1"))
        return state

    def test_it_forgets_them(self, queue_dir: Path) -> None:
        later = REFUSED_3P.model_copy(update={"refused_at": WHEN + timedelta(hours=1)})
        state = self._seed(queue_dir, provider_refusals=[REFUSED_3P, later])
        result = self._invoke(queue_dir, "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "ok": True,
            "noop": False,
            "task_id": "t1",
            "forgotten": [REFUSED_3P.describe(), later.describe()],
        }
        assert load_state(state_path_for(queue_dir, "t1")) == state.model_copy(
            update={"provider_refusals": []}
        )

    def test_it_says_what_it_forgot(self, queue_dir: Path) -> None:
        later = REFUSED_3P.model_copy(update={"pool": "gemini", "model": "gemini-4-neon"})
        self._seed(queue_dir, provider_refusals=[REFUSED_3P, later])
        result = self._invoke(queue_dir)
        assert result.exit_code == 0, result.output
        assert result.stdout == (
            f"forgot 2 provider refusal(s) of task t1: {REFUSED_3P.describe()}; "
            f"{later.describe()}\n"
        )

    def test_a_task_with_none_is_a_noop(self, queue_dir: Path) -> None:
        state = self._seed(queue_dir)
        result = self._invoke(queue_dir)
        assert result.exit_code == 0
        assert result.stdout == "task t1 has no provider refusals.\n"
        assert load_state(state_path_for(queue_dir, "t1")) == state

    def test_a_task_with_none_is_a_noop_in_json(self, queue_dir: Path) -> None:
        self._seed(queue_dir)
        result = self._invoke(queue_dir, "--json")
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {
            "ok": True,
            "noop": True,
            "task_id": "t1",
            "forgotten": [],
        }

    def test_a_running_task_is_left_alone(self, queue_dir: Path) -> None:
        self._seed(queue_dir, status="running", provider_refusals=[REFUSED_3P])
        result = self._invoke(queue_dir, "--json")
        assert result.exit_code == 2
        assert json.loads(result.stdout) == {
            "ok": False,
            "error": "task 't1' is running: its worker may still be running and would "
            "write its refusals back when it finishes. Wait for it to finish, then run "
            "forget-refusals again.",
        }
        assert load_state(state_path_for(queue_dir, "t1")).provider_refusals == [REFUSED_3P]

    def test_a_state_another_writer_holds_is_left_alone(self, queue_dir: Path) -> None:
        state = self._seed(queue_dir, provider_refusals=[REFUSED_3P])
        path = state_path_for(queue_dir, "t1")
        with state_write_lock(path):
            result = self._invoke(queue_dir, "--json")
        assert result.exit_code == 2
        error = json.loads(result.stdout)["error"]
        assert error.startswith("cannot lock the state of task 't1': ")
        assert error.endswith("nothing was changed. Run the command again.")
        assert load_state(path) == state

    def test_a_task_with_no_state_is_an_error(self, queue_dir: Path) -> None:
        result = self._invoke(queue_dir, "--json")
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "ok": False,
            "error": f"no state for task 't1' ({state_path_for(queue_dir, 't1')})",
        }

    def test_a_dispatch_that_read_the_refusals_before_they_were_forgotten_does_not_start(
        self, queue_dir: Path
    ) -> None:
        """The selector read the state, then the operator forgot its refusals before the
        running write: the start is refused, so the running state (and the finalize built
        on it) cannot write the forgotten refusals back."""
        seen = self._seed(queue_dir, provider_refusals=[REFUSED_3P])
        assert self._invoke(queue_dir).exit_code == 0
        start = seen.model_copy(update={"status": "running", "attempts": 1})
        with pytest.raises(StartRefused, match="its state changed after the dispatch read it"):
            _write_start_state(seen, start, state_path_for(queue_dir, "t1"))
        assert load_state(state_path_for(queue_dir, "t1")).provider_refusals == []


def test_a_claude_only_queue_still_skips_a_refused_model(tmp_path: Path) -> None:
    """A plain task on a queue of claude accounts takes no routing filter, unless a
    provider refused it."""
    from claude_task_runner.backends.routing import account_filters
    from claude_task_runner.config.loader import load_defaults
    from claude_task_runner.queue.schema import DEFAULT_MODEL

    data = load_defaults()
    data["accounts"] = [{"name": "native", "config_dir": str(tmp_path)}]
    settings = Settings.model_validate(data)
    task = _task()
    assert account_filters(task, settings) == (None, None)
    refusal = REFUSED_3P.model_copy(
        update={"backend": "claude", "pool": None, "model": DEFAULT_MODEL}
    )
    serves, _rank = account_filters(task, settings, refused=[refusal])
    assert serves is not None
    (native,) = resolve_accounts(settings).accounts
    why = serves(native)
    assert why is not None
    assert (why.code, why.detail) == (
        RefusalCode.PROVIDER_REFUSED,
        f"{refusal.describe()} (queue forget-refusals clears it)",
    )
