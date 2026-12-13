"""The minute of a reset time: 0 to 59 is a time, anything above is not one."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.usage.reset_times import parse_five_hour, parse_weekly

NOW = datetime(2026, 5, 3, 18, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.mark.parametrize("minute", ["00", "01", "30", "59"])
def test_a_minute_up_to_59_is_a_time(clock: FakeClock, minute: str) -> None:
    assert parse_five_hour(f"11:{minute}pm (UTC)", clock) == datetime(
        2026, 5, 3, 23, int(minute), tzinfo=UTC
    )
    assert parse_weekly(f"May 4, 3:{minute}am (UTC)", clock) == datetime(
        2026, 5, 4, 3, int(minute), tzinfo=UTC
    )


@pytest.mark.parametrize("minute", ["60", "61", "75", "99"])
def test_a_minute_above_59_is_refused_not_a_crash(clock: FakeClock, minute: str) -> None:
    """``:60`` is the boundary a bound of ``<= 60`` would let through, and ``time()`` then raises."""
    assert parse_five_hour(f"11:{minute}pm (UTC)", clock) is None
    assert parse_weekly(f"May 4, 3:{minute}am (UTC)", clock) is None
