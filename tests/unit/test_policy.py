"""Tests for ``throttle.policy.resolve`` (ADR-0022).

Verifies queue + per-account merge semantics: every per-account field
that's ``None`` inherits the queue-wide value; explicit per-account
values override.
"""

from __future__ import annotations

from datetime import time

import pytest

from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import (
    AccountConcurrencyPolicy,
    AccountDispatchPctBand,
    AccountDispatchPctNight,
    AccountDispatchPctWeek,
    AccountDispatchPolicy,
    AccountPolicy,
)
from claude_task_runner.throttle.policy import (
    ORDERED_PAIRS,
    ResolvedBand,
    ResolvedNight,
    ResolvedWeek,
    merged_conflicts,
    resolve,
)


@pytest.fixture
def queue_settings():
    """Queue-side defaults loaded from the package TOML."""
    return load_settings()


class TestResolveDefaults:
    def test_account_with_no_overrides_inherits_queue(self, queue_settings) -> None:
        acct = AccountPolicy()
        r = resolve(queue_settings, acct, account_name="default")
        # Defaults from package TOML.
        assert r.account_name == "default"
        assert r.day == ResolvedBand(fivehr_slowdown_pct=40, fivehr_stop_pct=60)
        assert r.night.fivehr_slowdown_pct == 70
        assert r.night.fivehr_stop_pct == 90
        assert r.night.time_start == time(21, 0)
        assert r.night.time_end == time(6, 0)
        assert r.week.early_pct == 60
        assert r.week.eow_pct == 95
        assert r.week.eow_time_switch_s == 40 * 3600
        assert r.max_concurrency == 1  # AccountConcurrencyPolicy default
        assert r.timezone == ""

    def test_max_concurrency_explicit(self, queue_settings) -> None:
        acct = AccountPolicy(concurrency=AccountConcurrencyPolicy(max_concurrency=5))
        r = resolve(queue_settings, acct, account_name="work")
        assert r.max_concurrency == 5


class TestResolveOverrides:
    def test_day_override(self, queue_settings) -> None:
        acct = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(day=AccountDispatchPctBand(fivehr_slowdown_pct=20))
        )
        r = resolve(queue_settings, acct, account_name="a")
        # Slow overridden; stop inherits.
        assert r.day.fivehr_slowdown_pct == 20
        assert r.day.fivehr_stop_pct == 60

    def test_night_full_override(self, queue_settings) -> None:
        acct = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(
                night=AccountDispatchPctNight(
                    fivehr_slowdown_pct=50,
                    fivehr_stop_pct=75,
                    time_start="22:00",
                    time_end="07:00",
                )
            )
        )
        r = resolve(queue_settings, acct, account_name="a")
        assert r.night == ResolvedNight(
            fivehr_slowdown_pct=50,
            fivehr_stop_pct=75,
            time_start=time(22, 0),
            time_end=time(7, 0),
        )

    def test_week_override_only_eow_switch(self, queue_settings) -> None:
        acct = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(
                week=AccountDispatchPctWeek(eow_time_switch="24h"),
            )
        )
        r = resolve(queue_settings, acct, account_name="a")
        assert r.week == ResolvedWeek(early_pct=60, eow_pct=95, eow_time_switch_s=24 * 3600)

    def test_timezone_override(self, queue_settings) -> None:
        acct = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(timezone="America/Los_Angeles"),
        )
        r = resolve(queue_settings, acct, account_name="a")
        assert r.timezone == "America/Los_Angeles"


# Each key a per-account file may override, one at a time, with a value that keeps the queue's
# orderings (so the file is valid) and differs from the queue's default.
EACH_OVERRIDE = [
    ("day", "fivehr_slowdown_pct", 10),
    ("day", "fivehr_stop_pct", 99),
    ("night", "fivehr_slowdown_pct", 5),
    ("night", "fivehr_stop_pct", 95),
    ("night", "time_start", "20:00"),
    ("night", "time_end", "05:00"),
    ("week", "early_pct", 10),
    ("week", "eow_pct", 99),
    ("week", "eow_time_switch", "12h"),
]


class TestEveryOverrideIsHonoured:
    """Ignoring any one override key must fail a test, not only the keys a case happens to set."""

    @staticmethod
    def _flat(resolved) -> dict[str, object]:
        return {
            "day.fivehr_slowdown_pct": resolved.day.fivehr_slowdown_pct,
            "day.fivehr_stop_pct": resolved.day.fivehr_stop_pct,
            "night.fivehr_slowdown_pct": resolved.night.fivehr_slowdown_pct,
            "night.fivehr_stop_pct": resolved.night.fivehr_stop_pct,
            "night.time_start": resolved.night.time_start,
            "night.time_end": resolved.night.time_end,
            "week.early_pct": resolved.week.early_pct,
            "week.eow_pct": resolved.week.eow_pct,
            "week.eow_time_switch": resolved.week.eow_time_switch_s,
        }

    @pytest.mark.parametrize(("band", "key", "value"), EACH_OVERRIDE)
    def test_one_key_changes_that_value_and_no_other(
        self, queue_settings, band, key, value
    ) -> None:
        classes = {
            "day": (AccountDispatchPctBand, "day"),
            "night": (AccountDispatchPctNight, "night"),
            "week": (AccountDispatchPctWeek, "week"),
        }
        model, field_name = classes[band]
        account = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(**{field_name: model(**{key: value})})
        )
        before = self._flat(resolve(queue_settings, account_policy_default(), account_name="a"))
        after = self._flat(resolve(queue_settings, account, account_name="a"))
        expected = {
            "night.time_start": time(20, 0),
            "night.time_end": time(5, 0),
            "week.eow_time_switch": 12 * 3600,
        }.get(f"{band}.{key}", value)
        changed = {name for name in before if before[name] != after[name]}
        assert changed == {f"{band}.{key}"}
        assert after[f"{band}.{key}"] == expected

    def test_the_table_names_every_key_of_the_account_side_bands(self) -> None:
        """A key added to an account-side band fails until this table covers it."""
        keys = {
            f"{band}.{name}"
            for band, model in (
                ("day", AccountDispatchPctBand),
                ("night", AccountDispatchPctNight),
                ("week", AccountDispatchPctWeek),
            )
            for name in model.model_fields
        }
        assert {f"{band}.{key}" for band, key, _ in EACH_OVERRIDE} == keys

    def test_the_timezone_and_the_concurrency_are_honoured_too(self, queue_settings) -> None:
        account = AccountPolicy(
            concurrency=AccountConcurrencyPolicy(max_concurrency=4),
            dispatch_pct=AccountDispatchPolicy(timezone="Europe/Paris"),
        )
        resolved = resolve(queue_settings, account, account_name="a")
        assert (resolved.max_concurrency, resolved.timezone) == (4, "Europe/Paris")


def account_policy_default() -> AccountPolicy:
    return AccountPolicy()


class TestResolvedFrozen:
    def test_resolved_policy_is_frozen(self, queue_settings) -> None:
        r = resolve(queue_settings, AccountPolicy(), account_name="default")
        with pytest.raises((AttributeError, Exception)):
            r.max_concurrency = 99  # type: ignore[misc]


class TestMergedConflicts:
    """A one-field override can invert an ordering the queue-wide settings keep."""

    @staticmethod
    def _week(**fields: int) -> AccountPolicy:
        return AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(week=AccountDispatchPctWeek(**fields))
        )

    def test_a_weekly_end_below_the_queues_start_is_refused_naming_both_and_where_each_is_from(
        self, queue_settings
    ) -> None:
        assert merged_conflicts(queue_settings, self._week(eow_pct=55)) == [
            "[dispatch_pct.week] early_pct (60, from the queue's [dispatch_pct.week]) must be "
            "below eow_pct (55, from the account's runner-account.toml)"
        ]

    def test_a_valid_one_field_override_is_accepted(self, queue_settings) -> None:
        assert merged_conflicts(queue_settings, self._week(eow_pct=99)) == []
        assert merged_conflicts(queue_settings, self._week(early_pct=10)) == []

    def test_a_day_slowdown_above_the_queues_stop_is_refused(self, queue_settings) -> None:
        account = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(day=AccountDispatchPctBand(fivehr_slowdown_pct=95))
        )
        assert merged_conflicts(queue_settings, account) == [
            "[dispatch_pct.day] fivehr_slowdown_pct (95, from the account's runner-account.toml) "
            "must be below fivehr_stop_pct (60, from the queue's [dispatch_pct.day])"
        ]

    def test_a_night_stop_below_the_queues_slowdown_is_refused(self, queue_settings) -> None:
        account = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(night=AccountDispatchPctNight(fivehr_stop_pct=50))
        )
        assert merged_conflicts(queue_settings, account) == [
            "[dispatch_pct.night] fivehr_slowdown_pct (70, from the queue's [dispatch_pct.night]) "
            "must be below fivehr_stop_pct (50, from the account's runner-account.toml)"
        ]

    def test_an_inverted_pair_the_account_sets_whole_names_it_as_the_source_of_both(
        self, queue_settings
    ) -> None:
        assert merged_conflicts(queue_settings, self._week(early_pct=80, eow_pct=70)) == [
            "[dispatch_pct.week] early_pct (80, from the account's runner-account.toml) must be "
            "below eow_pct (70, from the account's runner-account.toml)"
        ]

    def test_equal_ends_are_a_conflict_as_in_the_queue_wide_model(self, queue_settings) -> None:
        assert len(merged_conflicts(queue_settings, self._week(eow_pct=60))) == 1

    def test_the_source_is_the_name_the_caller_gives_the_file(self, queue_settings) -> None:
        shown = merged_conflicts(
            queue_settings,
            self._week(eow_pct=55),
            account_source="/home/u/.claude/runner-account.toml",
        )
        assert shown[0].endswith("(55, from the account's /home/u/.claude/runner-account.toml)")

    def test_every_conflict_is_reported_in_band_order(self, queue_settings) -> None:
        account = AccountPolicy(
            dispatch_pct=AccountDispatchPolicy(
                day=AccountDispatchPctBand(fivehr_slowdown_pct=95),
                week=AccountDispatchPctWeek(eow_pct=55),
            )
        )
        assert [c.split("]")[0] for c in merged_conflicts(queue_settings, account)] == [
            "[dispatch_pct.day",
            "[dispatch_pct.week",
        ]

    def test_an_account_with_no_overrides_has_none(self, queue_settings) -> None:
        assert merged_conflicts(queue_settings, AccountPolicy()) == []

    def test_every_band_and_every_ordered_pair_is_checked(self, queue_settings) -> None:
        """The table names each band of the account-side policy, and inverting each of its pairs
        against the queue's other end is found: a band added to the settings fails until it is."""
        account_bands = set(AccountDispatchPolicy.model_fields) - {"timezone"}
        assert set(ORDERED_PAIRS) == account_bands
        for band, (low, high) in ORDERED_PAIRS.items():
            account_band = getattr(AccountDispatchPolicy(), band)
            inverted_high = type(account_band)(**{high: 0})
            inverted_low = type(account_band)(**{low: 100})
            for account_override in (inverted_high, inverted_low):
                policy = AccountPolicy(
                    dispatch_pct=AccountDispatchPolicy(**{band: account_override})
                )
                found = merged_conflicts(queue_settings, policy)
                assert len(found) == 1, (band, found)
                assert found[0].startswith(f"[dispatch_pct.{band}] {low} (")

    def test_resolve_itself_does_not_raise_on_a_conflict(self, queue_settings) -> None:
        """A conflict is reported where the file loads. resolve() runs on every tick for every
        account, and a failure there would stop the dispatch of the others."""
        resolved = resolve(queue_settings, self._week(eow_pct=55), account_name="work")
        assert (resolved.week.early_pct, resolved.week.eow_pct) == (60, 55)
