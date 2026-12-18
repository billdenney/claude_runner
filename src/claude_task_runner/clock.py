"""Clock protocol injected throughout the codebase for testability.

Direct calls to `datetime.now()`, `datetime.utcnow()`, or `time.monotonic()`
outside of this module are flagged in code review. See ADR-0009.

A POSIX timestamp becomes a `datetime` only through :func:`utc_from_timestamp`.
`tests/unit/test_fromtimestamp_gate.py` fails on any other `fromtimestamp` in
the package except its exact allowlist: the runner-status report, a script
that runs under the system python3 and cannot import this module.
"""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol


class Clock(Protocol):
    """Time source. Implementations must return UTC datetimes."""

    def now(self) -> datetime: ...
    def monotonic(self) -> float: ...


class RealClock:
    """Production clock backed by `datetime.now(UTC)` and `time.monotonic()`."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class FakeClock:
    """Test clock that advances on demand. Always returns UTC datetimes."""

    def __init__(self, start: datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("FakeClock start must be timezone-aware")
        self._now = start.astimezone(UTC)
        self._mono = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("Clock cannot move backward")
        self._now = self._now + timedelta(seconds=seconds)
        self._mono += seconds

    def set_to(self, when: datetime) -> None:
        if when.tzinfo is None:
            raise ValueError("set_to requires a timezone-aware datetime")
        target = when.astimezone(UTC)
        if target < self._now:
            raise ValueError("Clock cannot move backward")
        delta = (target - self._now).total_seconds()
        self._now = target
        self._mono += delta


class TimestampOutOfRange(ValueError):
    """A POSIX timestamp that no timezone-aware ``datetime`` can hold."""


def out_of_range_message(timestamp: float, exc: Exception) -> str:
    """What to say about ``timestamp``, which ``fromtimestamp`` refused with ``exc``.

    The wording is the package's own, chosen by the kind of refusal: the
    interpreter's text for the same refusal changes between versions (3.14
    words the year error differently from 3.11 to 3.13), and the message
    reaches warnings and reports that tests and operators match on. The
    runner-status report cannot import this module and repeats these words
    (``tests/unit/test_runner_status_summary.py`` keeps the two equal).
    """
    if isinstance(exc, OverflowError):
        reason = "outside the platform's time_t"
    elif isinstance(exc, OSError):
        errno = f" (errno {exc.errno})" if exc.errno is not None else ""
        reason = f"the C library's gmtime rejects it{errno}"
    elif math.isnan(timestamp):
        reason = "not a number"
    else:
        reason = "outside the years 1 to 9999"
    return f"timestamp {timestamp!r} is out of range: {reason}"


def utc_from_timestamp(timestamp: float) -> datetime:
    """``datetime.fromtimestamp(timestamp, tz=UTC)``, failing in one typed way.

    ``fromtimestamp`` raises ``ValueError`` for NaN or a year outside
    1..9999, ``OverflowError`` past the platform's ``time_t`` (an infinity,
    or ±1e20), and ``OSError`` when the C library's ``gmtime`` rejects a
    value that fits ``time_t`` (errno 75 at ±2**63 on Linux). A file mtime
    set far in the future, or a corrupt header, reaches any of the three,
    and ``OverflowError`` is not an ``OSError``. Each becomes
    :class:`TimestampOutOfRange`, a ``ValueError``, chained to the original,
    with the message of :func:`out_of_range_message`.
    """
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise TimestampOutOfRange(out_of_range_message(timestamp, exc)) from exc


def boot_id(proc_root: Path = Path("/proc")) -> str | None:
    """This boot's id, from ``<proc_root>/sys/kernel/random/boot_id``; ``None`` when it
    cannot be read. It tells a time or a process on the boot clock of this boot from one
    of an earlier boot."""
    try:
        text = (proc_root / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    return text.strip() or None
