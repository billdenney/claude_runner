"""Quota readings from ``agy usage --json`` (ADR-0045).

``agy usage --json`` makes no model call. Its ``command.data.groups`` lists the
quota pools of the signed-in account, each with ``buckets``: an ``id``
(``gemini-weekly``, ``gemini-5h``, ``3p-weekly``, ``3p-5h``), a ``window``
(``weekly`` or ``5h``), ``remaining_fraction`` from 0 to 1, and a ``reset_time``
that is absent while a bucket is full. "Within each group, models share a weekly
limit and a 5-hour limit", so a pool is the unit the throttle follows, and
each pool is one account to the supervisor (``AccountSettings.pool``). This
source reads the one pool its account names.

``utilization_pct`` is ``round((1 - remaining_fraction) * 100)``. A window the
pool does not report is ``None`` for the 5-hour window (ADR-0038) and an error for
the weekly one, which every pool has.

A window that has been used says when it resets. One that has not (``reset_time``
absent with ``remaining_fraction`` under 1) is an error: the throttle skips the
weekly check of a reading with no reset time, so an exhausted pool would read as
available. A drift stops dispatch through the account until a poll is clean.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from claude_task_runner.clock import Clock
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.paths import ConfigDirError, expand_config_dir
from claude_task_runner.usage.drift import (
    UsageApiAuthExpired,
    UsageCaptureSpawnError,
    UsageCaptureTimeout,
    UsageFormatDrift,
)
from claude_task_runner.usage.models import UsageReading, WindowReading

NOT_REPORTED = "not reported"
"""``resets_at_raw`` of a bucket that carries no ``reset_time``."""

USAGE_TIMEOUT_S = 60.0

_BUCKET_ID = re.compile(r"^(?P<pool>.+)-(?P<window>weekly|5h)$")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _window(bucket: dict[str, Any], group: str) -> WindowReading:
    fraction = bucket.get("remaining_fraction")
    if (
        isinstance(fraction, bool)
        or not isinstance(fraction, int | float)
        or not 0 <= fraction <= 1
    ):
        raise UsageFormatDrift(
            f"agy usage: bucket {bucket.get('id')!r} of {group!r} has remaining_fraction "
            f"{fraction!r}, which is not a number from 0 to 1"
        )
    raw = bucket.get("reset_time")
    resets_at: datetime | None = None
    if raw is not None:
        if not isinstance(raw, str):
            raise UsageFormatDrift(f"agy usage: bucket {bucket.get('id')!r} has reset_time {raw!r}")
        try:
            resets_at = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)
        except ValueError:
            raise UsageFormatDrift(
                f"agy usage: bucket {bucket.get('id')!r} has reset_time {raw!r}, not an ISO time"
            ) from None
    if resets_at is None and fraction < 1:
        raise UsageFormatDrift(
            f"agy usage: bucket {bucket.get('id')!r} of {group!r} is used "
            f"(remaining_fraction {fraction}) but reports no reset_time, so when it frees "
            "up is not known; it is not read as available"
        )
    return WindowReading(
        utilization_pct=min(100, max(0, round((1 - fraction) * 100))),
        resets_at_raw=raw if isinstance(raw, str) else NOT_REPORTED,
        resets_at=resets_at,
    )


def pools_in(payload: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """``{pool: {window: bucket}}`` from a parsed ``agy usage --json`` document.

    The pool of a group is the common prefix of its bucket ids. Raises
    :class:`UsageFormatDrift` for a document that is not the documented shape, or a
    group whose buckets name different pools.
    """
    try:
        groups = payload["command"]["data"]["groups"]
    except (KeyError, TypeError):
        raise UsageFormatDrift("agy usage --json has no command.data.groups") from None
    if not isinstance(groups, list):
        raise UsageFormatDrift("agy usage --json: command.data.groups is not a list")
    pools: dict[str, dict[str, dict[str, Any]]] = {}
    for group in groups:
        name = group.get("name") if isinstance(group, dict) else None
        buckets = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(buckets, list) or not buckets:
            raise UsageFormatDrift(f"agy usage: group {name!r} has no buckets")
        windows: dict[str, dict[str, Any]] = {}
        group_pools: set[str] = set()
        for bucket in buckets:
            match = _BUCKET_ID.match(str(bucket.get("id")) if isinstance(bucket, dict) else "")
            if match is None:
                raise UsageFormatDrift(
                    f"agy usage: group {name!r} has an unreadable bucket {bucket!r}"
                )
            group_pools.add(match["pool"])
            if match["window"] in windows:
                raise UsageFormatDrift(
                    f"agy usage: group {name!r} lists the {match['window']} bucket of pool "
                    f"{match['pool']!r} twice"
                )
            windows[match["window"]] = bucket
        if len(group_pools) != 1:
            raise UsageFormatDrift(
                f"agy usage: the buckets of group {name!r} name different pools: {sorted(group_pools)}"
            )
        pool = group_pools.pop()
        if pool in pools:
            raise UsageFormatDrift(f"agy usage: pool {pool!r} is reported by more than one group")
        pools[pool] = windows
    return pools


def reading_for_pool(payload: Any, pool: str, now: datetime) -> UsageReading:
    """The reading of ``pool`` from a parsed ``agy usage --json`` document."""
    pools = pools_in(payload)
    windows = pools.get(pool)
    if windows is None:
        raise UsageFormatDrift(
            f"agy usage reports no pool {pool!r}; it reports: {', '.join(sorted(pools)) or 'none'}"
        )
    weekly = windows.get("weekly")
    if weekly is None:
        raise UsageFormatDrift(f"agy usage: pool {pool!r} reports no weekly window")
    five = windows.get("5h")
    return UsageReading(
        captured_at=now,
        five_hour=_window(five, pool) if five is not None else None,
        seven_day=_window(weekly, pool),
    )


class AgyUsageSource:
    """The quota of one pool of one ``agy`` account, from ``agy usage --json``."""

    def __init__(
        self,
        clock: Clock,
        *,
        executable: str,
        pool: str,
        home: str = "",
        linux_user: str | None = None,
        run: Runner = subprocess.run,
    ) -> None:
        self._clock = clock
        self._executable = executable
        self._pool = pool
        self._home = home
        self._linux_user = linux_user
        self._run = run

    def read(self) -> UsageReading:
        """Run ``agy usage --json`` as the account (its ``HOME``) and read the pool.

        Raises the usage errors the supervisor already routes: a login failure is
        :class:`UsageApiAuthExpired` (the account goes to ``ERROR_DRIFT``), a binary
        that will not start :class:`UsageCaptureSpawnError`, a slow run
        :class:`UsageCaptureTimeout`, and an answer of another shape
        :class:`UsageFormatDrift`.
        """
        argv = [self._executable, "usage", "--json"]
        env = None
        if self._home:
            try:
                home = str(expand_config_dir(self._home))
            except ConfigDirError as exc:
                raise UsageCaptureSpawnError(str(exc)) from exc
            if needs_sudo(self._linux_user):
                # The account's user reads its own login; the supervisor's environment
                # does not go with it.
                sudo = shutil.which("sudo")
                if sudo is None:
                    raise UsageCaptureSpawnError(
                        f"linux_user={self._linux_user!r} requested but sudo not on PATH"
                    )
                argv = [sudo, "-n", "-u", str(self._linux_user), "env", f"HOME={home}", *argv]
            else:
                env = {**os.environ, "HOME": home}
        try:
            # ``agy`` is run from an empty directory: it reads the working directory
            # as its workspace, and a quota query has no use for one. It is readable
            # by the account's user, which a ``mkdtemp`` directory is not.
            with tempfile.TemporaryDirectory(prefix="agy-usage-") as empty:
                os.chmod(empty, 0o755)
                done = self._run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=USAGE_TIMEOUT_S,
                    check=False,
                    cwd=empty,
                    env=env,
                )
        except subprocess.TimeoutExpired as exc:
            raise UsageCaptureTimeout(f"agy usage did not finish in {USAGE_TIMEOUT_S:g} s") from exc
        except OSError as exc:
            raise UsageCaptureSpawnError(f"agy could not be started: {exc}") from exc
        if done.returncode != 0:
            message = (done.stderr or done.stdout).strip() or f"exit status {done.returncode}"
            if "sign in" in message.lower():
                raise UsageApiAuthExpired(
                    f"agy is not signed in for this account (OAuth login): {message}"
                )
            raise UsageCaptureSpawnError(f"agy usage failed: {message}")
        try:
            payload = json.loads(done.stdout)
        except ValueError:
            raise UsageFormatDrift("agy usage --json printed something that is not JSON") from None
        return reading_for_pool(payload, self._pool, self._clock.now())
