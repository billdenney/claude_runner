"""Back-off on repeated pre-dispatch hook exit-1 deferrals (ADR-0042).

The n-th exit 1 in a row waits ``deferral_recheck_cooldown_s * 2 ** (n - 1)``,
capped at ``deferral_recheck_max_cooldown_s``. A worker that starts for the
task resets the count; ``test_hook_exit_contract.py`` pins that reset on
the ``running`` write.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.config.loader import ConfigError, load_settings
from claude_task_runner.config.schema import FailureClassifierSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner.dispatcher import (
    _record_pre_dispatch_deferral,
    deferral_backoff_s,
)
from claude_task_runner.runner.hooks import HookResult
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


class _StaticClock:
    def __init__(self, now: datetime) -> None:
        self.at = now

    def now(self) -> datetime:
        return self.at


def _settings(base: float = 900.0, cap: float = 86400.0) -> FailureClassifierSettings:
    return FailureClassifierSettings(
        failure_circuit_breaker_threshold=3,
        deferral_recheck_cooldown_s=base,
        deferral_recheck_max_cooldown_s=cap,
    )


class TestSchedule:
    def test_the_default_schedule(self) -> None:
        """900 s doubling to a day: the cap is reached at the eighth exit 1."""
        assert [deferral_backoff_s(_settings(), n) for n in range(1, 11)] == [
            900.0,
            1800.0,
            3600.0,
            7200.0,
            14400.0,
            28800.0,
            57600.0,
            86400.0,
            86400.0,
            86400.0,
        ]

    def test_without_settings_the_defaults_apply(self) -> None:
        assert [deferral_backoff_s(None, n) for n in (1, 2, 8, 9)] == [
            900.0,
            1800.0,
            86400.0,
            86400.0,
        ]

    def test_a_cap_equal_to_the_base_turns_it_off(self) -> None:
        settings = _settings(base=900.0, cap=900.0)
        assert {deferral_backoff_s(settings, n) for n in range(1, 50)} == {900.0}

    @pytest.mark.parametrize("consecutive", [0, -5])
    def test_a_count_below_one_is_the_first(self, consecutive: int) -> None:
        assert deferral_backoff_s(_settings(), consecutive) == 900.0

    @pytest.mark.parametrize("consecutive", [1024, 1025, 875, 10**9])
    def test_a_huge_count_is_the_cap_not_an_overflow(self, consecutive: int) -> None:
        assert deferral_backoff_s(_settings(), consecutive) == 86400.0

    def test_a_zero_base_stays_zero(self) -> None:
        settings = FailureClassifierSettings(
            failure_circuit_breaker_threshold=3,
            deferral_recheck_cooldown_s=0.0,
            deferral_recheck_max_cooldown_s=0.0,
        )
        assert deferral_backoff_s(settings, 2000) == 0.0


class TestRecordedDeferrals:
    def test_each_exit_1_in_a_row_waits_twice_as_long(self, tmp_path: Path) -> None:
        clock = _StaticClock(NOW)
        task = Task(id="t", title="t", prompt="p")
        plan = SpawnPlan(strategy=ResumeStrategy.FRESH, session_id=None, prompt="p", extra_args=[])
        hook = HookResult("hook", 1, "", "DEFERRED: waiting", 0.0, False)
        state = TaskState(task_id="t")
        waits: list[timedelta] = []
        for _ in range(4):
            state = _record_pre_dispatch_deferral(
                task=task,
                state=state,
                plan=plan,
                queue_dir=tmp_path,
                hook_result=hook,
                clock=clock,
                persist_state=False,
                settings_failure_classifier=_settings(base=600.0, cap=3000.0),
            ).new_state
            assert state.next_eligible_at is not None
            waits.append(state.next_eligible_at - clock.at)
            assert state.last_turned_back_at == clock.at
            clock.at = state.next_eligible_at
        assert waits == [
            timedelta(seconds=600),
            timedelta(seconds=1200),
            timedelta(seconds=2400),
            timedelta(seconds=3000),
        ]
        assert (state.consecutive_hook_deferrals, state.deferral_count) == (4, 4)
        assert state.deferred_reason == "pre-dispatch hook deferred (exit 1): DEFERRED: waiting"


class TestSettings:
    def test_defaults(self) -> None:
        loaded = load_settings(None)
        assert loaded.failure_classifier.deferral_recheck_cooldown_s == 900.0
        assert loaded.failure_classifier.deferral_recheck_max_cooldown_s is None
        assert loaded.failure_classifier.deferral_backoff_cap_s() == 86400.0
        assert loaded.dispatch.refill_passes_per_tick == 5

    @pytest.mark.parametrize(
        ("cooldown_s", "cap_s"),
        [(900, 86400.0), (86400, 86400.0), (172800, 172800.0), (604800.5, 604800.5)],
    )
    def test_a_cap_left_out_follows_a_cooldown_over_a_day(
        self, tmp_path: Path, cooldown_s: float, cap_s: float
    ) -> None:
        """A queue that set a cooldown over a day before the cap existed still
        loads; its exit 1 then waits the cooldown every time."""
        toml = tmp_path / "claude_runner.toml"
        toml.write_text(f"[failure_classifier]\ndeferral_recheck_cooldown_s = {cooldown_s}\n")
        loaded = load_settings(toml).failure_classifier
        assert loaded.deferral_recheck_max_cooldown_s is None
        assert loaded.deferral_backoff_cap_s() == cap_s
        assert [deferral_backoff_s(loaded, n) for n in (1, 2, 30)] == [
            float(cooldown_s),
            min(cap_s, 2.0 * cooldown_s),
            cap_s,
        ]

    def test_a_cap_below_the_base_fails_to_load(self, tmp_path: Path) -> None:
        toml = tmp_path / "claude_runner.toml"
        toml.write_text(
            "[failure_classifier]\ndeferral_recheck_cooldown_s = 1200\n"
            "deferral_recheck_max_cooldown_s = 1199.5\n"
        )
        with pytest.raises(ConfigError) as excinfo:
            load_settings(toml)
        assert (
            "[failure_classifier].deferral_recheck_max_cooldown_s = 1199.5 s is under "
            "deferral_recheck_cooldown_s = 1200 s, the cooldown the back-off starts from. "
            "Raise deferral_recheck_max_cooldown_s, or set it equal to "
            "deferral_recheck_cooldown_s to turn the back-off off."
        ) in str(excinfo.value)

    def test_a_cap_equal_to_the_base_loads(self, tmp_path: Path) -> None:
        toml = tmp_path / "claude_runner.toml"
        toml.write_text(
            "[failure_classifier]\ndeferral_recheck_cooldown_s = 1200\n"
            "deferral_recheck_max_cooldown_s = 1200\n"
        )
        loaded = load_settings(toml).failure_classifier
        assert loaded.deferral_recheck_max_cooldown_s == 1200
        assert loaded.deferral_backoff_cap_s() == 1200

    def test_an_explicit_cap_below_a_day_is_used(self, tmp_path: Path) -> None:
        toml = tmp_path / "claude_runner.toml"
        toml.write_text("[failure_classifier]\ndeferral_recheck_max_cooldown_s = 3600\n")
        loaded = load_settings(toml).failure_classifier
        assert [deferral_backoff_s(loaded, n) for n in (1, 2, 3, 4)] == [
            900.0,
            1800.0,
            3600.0,
            3600.0,
        ]

    def test_negative_refill_passes_fail_to_load(self, tmp_path: Path) -> None:
        toml = tmp_path / "claude_runner.toml"
        toml.write_text("[dispatch]\nrefill_passes_per_tick = -1\n")
        with pytest.raises(ConfigError, match="refill_passes_per_tick"):
            load_settings(toml)
