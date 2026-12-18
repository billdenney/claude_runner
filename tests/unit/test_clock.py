"""Tests for the Clock protocol implementations."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.clock import (
    FakeClock,
    RealClock,
    TimestampOutOfRange,
    out_of_range_message,
    utc_from_timestamp,
)


class TestRealClock:
    def test_now_returns_utc(self) -> None:
        clock = RealClock()
        now = clock.now()
        assert now.utcoffset() == timedelta(0)
        assert now.tzinfo is UTC

    def test_now_is_utc_whatever_the_host_zone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        if sys.platform == "win32":
            pytest.skip("time.tzset is not available on Windows")
        monkeypatch.setenv("TZ", "America/New_York")
        time.tzset()
        try:
            now = RealClock().now()
        finally:
            monkeypatch.undo()
            time.tzset()
        assert now.utcoffset() == timedelta(0)
        assert now.tzinfo is UTC

    def test_monotonic_advances(self) -> None:
        clock = RealClock()
        a = clock.monotonic()
        b = clock.monotonic()
        assert b >= a


class TestFakeClock:
    def test_initial_now(self) -> None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        clock = FakeClock(start)
        assert clock.now() == start
        assert clock.monotonic() == 0.0

    def test_advance_moves_forward(self) -> None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        clock = FakeClock(start)
        clock.advance(60)
        assert clock.now() == start + timedelta(seconds=60)
        assert clock.monotonic() == 60.0

    def test_advance_negative_rejected(self) -> None:
        clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
        with pytest.raises(ValueError, match="cannot move backward"):
            clock.advance(-1)

    def test_naive_start_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            FakeClock(datetime(2026, 1, 1))

    def test_set_to_advances(self) -> None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        clock = FakeClock(start)
        target = start + timedelta(hours=3)
        clock.set_to(target)
        assert clock.now() == target
        assert clock.monotonic() == 3 * 3600

    def test_set_to_backward_rejected(self) -> None:
        clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
        with pytest.raises(ValueError, match="cannot move backward"):
            clock.set_to(datetime(2025, 12, 31, tzinfo=UTC))

    def test_set_to_naive_rejected(self) -> None:
        clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
        with pytest.raises(ValueError, match="timezone-aware"):
            clock.set_to(datetime(2026, 1, 2))

    def test_normalizes_non_utc_start_to_utc(self) -> None:
        from datetime import timezone

        eastern = timezone(timedelta(hours=-5))
        start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=eastern)
        clock = FakeClock(start)
        # 12:00 EST == 17:00 UTC
        assert clock.now() == datetime(2026, 1, 1, 17, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# utc_from_timestamp: a POSIX timestamp to an aware UTC datetime
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        pytest.param(0, datetime(1970, 1, 1, tzinfo=UTC), id="epoch"),
        pytest.param(1.5, datetime(1970, 1, 1, 0, 0, 1, 500_000, tzinfo=UTC), id="fraction"),
        pytest.param(
            253402300799, datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC), id="last-second"
        ),
    ],
)
def test_utc_from_timestamp_known_answers(timestamp: float, expected: datetime) -> None:
    got = utc_from_timestamp(timestamp)
    assert got == expected
    assert got.tzinfo is UTC


@pytest.mark.parametrize(
    ("timestamp", "cause", "message"),
    [
        pytest.param(
            253402300800,
            ValueError,
            "timestamp 253402300800 is out of range: outside the years 1 to 9999",
            id="year-10000",
        ),
        pytest.param(
            -62135596801,
            ValueError,
            "timestamp -62135596801 is out of range: outside the years 1 to 9999",
            id="year-0",
        ),
        pytest.param(
            float("nan"), ValueError, "timestamp nan is out of range: not a number", id="nan"
        ),
        pytest.param(
            float("inf"),
            OverflowError,
            "timestamp inf is out of range: outside the platform's time_t",
            id="inf",
        ),
        pytest.param(
            1e20,
            OverflowError,
            "timestamp 1e+20 is out of range: outside the platform's time_t",
            id="past-time_t",
        ),
        pytest.param(
            2**63 - 1,
            OSError,
            "timestamp 9223372036854775807 is out of range: "
            "the C library's gmtime rejects it (errno 75)",
            id="gmtime-errno-75",
            marks=pytest.mark.skipif(
                not sys.platform.startswith("linux"), reason="glibc gmtime's EOVERFLOW"
            ),
        ),
    ],
)
def test_utc_from_timestamp_fails_one_typed_way(
    timestamp: float, cause: type, message: str
) -> None:
    """Each way ``fromtimestamp`` fails becomes TimestampOutOfRange, a
    ValueError, chained to the original, so one ``except`` covers them. The
    message is the package's own, whatever words the interpreter uses."""
    with pytest.raises(TimestampOutOfRange) as exc_info:
        utc_from_timestamp(timestamp)
    assert isinstance(exc_info.value, ValueError)
    assert type(exc_info.value.__cause__) is cause
    assert str(exc_info.value) == message


def test_the_message_for_an_os_error_without_an_errno_leaves_it_out() -> None:
    assert (
        out_of_range_message(1.5, OSError("no code"))
        == "timestamp 1.5 is out of range: the C library's gmtime rejects it"
    )


def test_boot_id_reads_the_kernels_and_is_none_when_it_cannot(tmp_path: Path) -> None:
    from claude_task_runner.clock import boot_id

    assert boot_id(tmp_path) is None
    (tmp_path / "sys" / "kernel" / "random").mkdir(parents=True)
    path = tmp_path / "sys" / "kernel" / "random" / "boot_id"
    path.write_text("\n")
    assert boot_id(tmp_path) is None
    path.write_bytes(b"\xff")
    assert boot_id(tmp_path) is None
    path.write_text("5b0d3a5e-2f1c\n")
    assert boot_id(tmp_path) == "5b0d3a5e-2f1c"


def test_the_agent_and_the_dispatcher_share_one_boot_id_reader() -> None:
    import inspect

    from claude_task_runner.agent import agent, journal
    from claude_task_runner.runner import dispatcher

    assert agent.boot_id is boot_id_of_clock()
    assert not hasattr(journal, "boot_id")
    assert "_read_boot_id" not in vars(dispatcher)
    assert "clock_boot_id(_PROC_ROOT)" in inspect.getsource(dispatcher._process_identity)


def boot_id_of_clock() -> object:
    from claude_task_runner import clock

    return clock.boot_id
