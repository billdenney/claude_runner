"""Tests for the wrap-aware day/night band selector (ADR-0022)."""

from __future__ import annotations

from datetime import UTC, datetime, time

import pytest

from claude_task_runner.throttle.time_of_day import parse_hhmm, to_local, which_band


class TestParseHHMM:
    def test_valid_morning(self) -> None:
        assert parse_hhmm("06:00") == time(6, 0)

    def test_valid_evening(self) -> None:
        assert parse_hhmm("21:30") == time(21, 30)

    def test_midnight(self) -> None:
        assert parse_hhmm("00:00") == time(0, 0)

    def test_last_minute(self) -> None:
        assert parse_hhmm("23:59") == time(23, 59)

    def test_rejects_25_hour(self) -> None:
        with pytest.raises(ValueError, match="HH:MM"):
            parse_hhmm("25:00")

    def test_rejects_60_minute(self) -> None:
        with pytest.raises(ValueError, match="HH:MM"):
            parse_hhmm("12:60")

    def test_rejects_no_zero_pad(self) -> None:
        with pytest.raises(ValueError, match="HH:MM"):
            parse_hhmm("6:00")

    def test_rejects_seconds(self) -> None:
        with pytest.raises(ValueError, match="HH:MM"):
            parse_hhmm("06:00:00")

    def test_rejects_empty(self) -> None:
        with pytest.raises(ValueError, match="HH:MM"):
            parse_hhmm("")


class TestToLocal:
    def test_naive_input_rejected(self) -> None:
        naive = datetime(2026, 5, 27, 12, 0)
        with pytest.raises(ValueError, match="timezone-aware"):
            to_local(naive)

    def test_empty_tz_uses_system_local(self) -> None:
        # Just confirms it doesn't raise and the result is tz-aware.
        utc = datetime(2026, 5, 27, 12, 0, tzinfo=UTC)
        result = to_local(utc, "")
        assert result.tzinfo is not None

    def test_explicit_iana(self) -> None:
        utc = datetime(2026, 5, 27, 12, 0, tzinfo=UTC)
        result = to_local(utc, "America/New_York")
        # 12:00 UTC on 2026-05-27 is 08:00 EDT (UTC-4).
        assert result.hour == 8
        assert result.tzinfo is not None


class TestWhichBandWrapMidnight:
    """night_start > night_end: night wraps midnight (e.g. 21:00 → 06:00)."""

    NS = time(21, 0)
    NE = time(6, 0)

    def _band_at(self, hh: int, mm: int = 0) -> str:
        now = datetime(2026, 5, 27, hh, mm, tzinfo=UTC)
        return which_band(now, night_start=self.NS, night_end=self.NE)

    def test_before_night_starts(self) -> None:
        assert self._band_at(20, 59) == "day"

    def test_at_night_start(self) -> None:
        assert self._band_at(21, 0) == "night"

    def test_after_night_start(self) -> None:
        assert self._band_at(23, 0) == "night"

    def test_at_midnight(self) -> None:
        assert self._band_at(0, 0) == "night"

    def test_predawn(self) -> None:
        assert self._band_at(5, 0) == "night"

    def test_at_night_end(self) -> None:
        # End is exclusive: 06:00 is the first day minute.
        assert self._band_at(6, 0) == "day"

    def test_morning(self) -> None:
        assert self._band_at(12, 0) == "day"


class TestWhichBandNoWrap:
    """night_start < night_end: night is the same-day window (e.g. 01:00 → 10:00)."""

    NS = time(1, 0)
    NE = time(10, 0)

    def _band_at(self, hh: int, mm: int = 0) -> str:
        now = datetime(2026, 5, 27, hh, mm, tzinfo=UTC)
        return which_band(now, night_start=self.NS, night_end=self.NE)

    def test_pre_midnight(self) -> None:
        assert self._band_at(0, 30) == "day"

    def test_at_night_start(self) -> None:
        assert self._band_at(1, 0) == "night"

    def test_inside_night(self) -> None:
        assert self._band_at(5, 0) == "night"

    def test_at_night_end_exclusive(self) -> None:
        assert self._band_at(10, 0) == "day"

    def test_late_morning(self) -> None:
        assert self._band_at(12, 0) == "day"

    def test_evening(self) -> None:
        assert self._band_at(23, 0) == "day"


class TestWhichBandDegenerate:
    def test_zero_length_night_is_always_day(self) -> None:
        ns = ne = time(12, 0)
        for hh in range(24):
            now = datetime(2026, 5, 27, hh, 0, tzinfo=UTC)
            assert which_band(now, night_start=ns, night_end=ne) == "day"


SCHEDULES = [
    (time(21, 0), time(6, 0), 9 * 60),  # wrap
    (time(1, 0), time(10, 0), 9 * 60),  # no wrap
    (time(0, 0), time(8, 30), 8 * 60 + 30),  # starts at midnight
    (time(20, 0), time(0, 0), 4 * 60),  # wraps and ends at midnight
    (time(23, 59), time(0, 0), 1),  # one minute
    (time(0, 0), time(23, 59), 23 * 60 + 59),  # all but the last minute
]


class TestWhichBandExclusivity:
    """Every minute of the day is in exactly one band, and the night is one stretch of the
    length the schedule gives, whatever the schedule."""

    @staticmethod
    def _bands(night_start: time, night_end: time) -> list[str]:
        return [
            which_band(
                datetime(2026, 5, 27, minute // 60, minute % 60, tzinfo=UTC),
                night_start=night_start,
                night_end=night_end,
            )
            for minute in range(24 * 60)
        ]

    @pytest.mark.parametrize(("night_start", "night_end", "night_minutes"), SCHEDULES)
    def test_every_minute_is_in_one_band_and_the_night_has_the_scheduled_length(
        self, night_start: time, night_end: time, night_minutes: int
    ) -> None:
        bands = self._bands(night_start, night_end)
        assert set(bands) <= {"day", "night"}
        assert bands.count("night") == night_minutes
        # One stretch: the band changes exactly twice around the clock.
        assert sum(a != b for a, b in zip(bands, [*bands[1:], bands[0]], strict=True)) == 2

    @pytest.mark.parametrize(
        ("night_start", "night_end", "edges"),
        [
            (
                time(20, 0),
                time(0, 0),
                {(19, 59): "day", (20, 0): "night", (23, 59): "night", (0, 0): "day"},
            ),
            (
                time(0, 0),
                time(8, 30),
                {(0, 0): "night", (8, 29): "night", (8, 30): "day", (23, 59): "day"},
            ),
            (
                time(21, 0),
                time(6, 0),
                {(20, 59): "day", (21, 0): "night", (5, 59): "night", (6, 0): "day"},
            ),
            (
                time(1, 0),
                time(10, 0),
                {(0, 59): "day", (1, 0): "night", (9, 59): "night", (10, 0): "day"},
            ),
        ],
    )
    def test_the_band_flips_exactly_at_the_scheduled_minutes(
        self, night_start: time, night_end: time, edges: dict[tuple[int, int], str]
    ) -> None:
        for (hh, mm), band in edges.items():
            now = datetime(2026, 5, 27, hh, mm, tzinfo=UTC)
            assert which_band(now, night_start=night_start, night_end=night_end) == band, (hh, mm)

    def test_seconds_within_the_minute_do_not_move_the_edge(self) -> None:
        for second in (0, 30, 59):
            now = datetime(2026, 5, 27, 20, 0, second, tzinfo=UTC)
            assert which_band(now, night_start=time(20, 0), night_end=time(0, 0)) == "night"
            now = datetime(2026, 5, 27, 19, 59, second, tzinfo=UTC)
            assert which_band(now, night_start=time(20, 0), night_end=time(0, 0)) == "day"
