"""Exponential backoff state for the watchdog.

The watchdog tick runs every minute from cron and decides whether to
restart the supervisor of the one queue it manages. (A systemd install
runs no tick; the unit's ``Restart=on-failure`` restarts the supervisor
instead.)
If the supervisor crashes immediately after each restart, naive policy
would loop forever burning CPU and log volume. We protect with:

* The **lock**: while another process holds the per-user
  ``global.lock``, a supervisor started now would exit at once, so
  refuse without counting a restart (LOCKED). Counted, those refusals
  would hold back the restart once the lock frees.
* A **cooldown**: after a restart, refuse another for
  ``[watchdog].restart_cooldown_s`` seconds (default 30s).
* **Crash-loop backoff**: every restart since the supervisor last
  stayed up counts. Once ``[watchdog].crash_loop_threshold`` of them
  have piled up, each further restart waits twice as long as the one
  before, from twice the cooldown up to
  ``[watchdog].restart_backoff_max_s`` (default 600s), counted from the
  last restart (BACKOFF). A tick that finds the supervisor up
  min(10 x cooldown, restart_backoff_max_s) after its last restart, 300 s
  with the defaults, clears the history. Restarts older than 24 h are
  dropped as well.

The history used to be a 300 s window. At the tick's cadence of one a
minute, that window never held the threshold's five restarts, so a
supervisor that died on every start was restarted every minute,
indefinitely. The tick logs every verdict to ``watchdog.log``; nothing
sends a notification.

State persists to ``~/.claude_task_runner/watchdog_state.json``, which
names the queue it belongs to. The file is small (a list of timestamps)
and atomic-write keeps the watchdog safe to run concurrently with itself.

This module is **pure logic**: callers feed it the current time + a
loaded :class:`WatchdogState`, get back a :class:`WatchdogDecision`.
The watchdog tick subcommand handles the I/O (read state → decide →
maybe restart → write state).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from claude_task_runner.clock import Clock
from claude_task_runner.config.schema import WatchdogSettings
from claude_task_runner.queue.schema import CURRENT_SCHEMA_VERSION

logger = logging.getLogger(__name__)

WATCHDOG_STATE_FILENAME = "watchdog_state.json"


class WatchdogStateError(ValueError):
    """The watchdog state JSON is malformed."""


class WatchdogVerdict(StrEnum):
    """What the watchdog should do this tick."""

    SKIP = "skip"
    """Supervisor is alive; nothing to do."""

    LOCKED = "locked"
    """Supervisor is down, but another process holds the per-user
    ``global.lock``, so a supervisor started now would exit at once.
    Wait, and count no restart."""

    COOLDOWN = "cooldown"
    """Supervisor is dead but we restarted recently — wait."""

    BACKOFF = "backoff"
    """Repeated rapid crashes; refuse to restart and notify."""

    RESTART = "restart"
    """OK to restart now."""


class WatchdogState(BaseModel):
    """Persisted watchdog bookkeeping."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = CURRENT_SCHEMA_VERSION
    queue: Path | None = None
    """The queue this history belongs to: the one the watchdog manages. A
    tick that finds another queue registered starts an empty history, so
    one queue's restarts never hold back another's. ``None`` in a file
    written before the field existed."""

    recent_restarts: list[AwareDatetime] = Field(default_factory=list)
    """The restarts since the supervisor last stayed up, oldest first,
    none older than 24 h (see :func:`decide`)."""

    transient_config_since: AwareDatetime | None = None
    """When the tick first found a configuration file (the queue TOML or an
    account's ``runner-account.toml``) that cannot be read but may come
    back, in the spell that is still going; ``None`` when there is no such
    spell. ``watchdog tick`` reports the spell as a WARNING until
    ``[watchdog].transient_config_escalation_s`` has passed, then as an
    ERROR. Absent from a file written before the field existed."""


RETIRED_STATE_KEYS = frozenset({"last_backoff_alerted_at"})
"""Keys a state file written by an older version may hold, which
:func:`load_state` discards. ``last_backoff_alerted_at`` throttled, to
one per 10 minutes, a crash-loop alert that nothing ever sent; the tick
logs each BACKOFF verdict instead. Dropping the key keeps the restart
history such a file holds, where ``extra="forbid"`` would reject the
whole file and the tick would start the history empty."""


@dataclass(frozen=True)
class WatchdogDecision:
    """Outcome of :func:`decide`. Watchdog acts on ``verdict`` and
    persists the returned ``new_state``.

    Attributes
    ----------
    verdict
        SKIP, LOCKED, COOLDOWN, BACKOFF, or RESTART.
    new_state
        The state to persist after acting (whether or not we restarted).
        For RESTART verdict, this includes the new restart timestamp.
    next_check_at
        Suggested time for the next watchdog tick. ``None`` means
        "default cadence". For COOLDOWN/BACKOFF it says when waiting
        is over. ``watchdog tick`` does not read it; cron runs the
        tick every minute regardless.
    detail
        Human-readable explanation, which the tick logs with the
        verdict.
    """

    verdict: WatchdogVerdict
    new_state: WatchdogState
    next_check_at: datetime | None
    detail: str


def watchdog_state_path() -> Path:
    """Resolve ``~/.claude_task_runner/watchdog_state.json``."""
    base = Path.home() / ".claude_task_runner"
    base.mkdir(parents=True, exist_ok=True)
    return base / WATCHDOG_STATE_FILENAME


def load_state(path: Path) -> WatchdogState:
    """Read the watchdog state, returning a fresh empty one if missing."""
    if not path.exists():
        return WatchdogState()
    try:
        with path.open("rb") as fh:
            payload = json.load(fh)
    except OSError as exc:
        raise WatchdogStateError(f"failed to read {path}: {exc}") from exc
    except ValueError as exc:
        # JSONDecodeError, and the bare ValueErrors json raises for bytes that
        # are not UTF-8 and for an integer past the interpreter's digit limit.
        raise WatchdogStateError(f"{path}: invalid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise WatchdogStateError(f"{path}: top-level JSON must be an object")

    sv = payload.get("schema_version", CURRENT_SCHEMA_VERSION)
    if sv != CURRENT_SCHEMA_VERSION:
        raise WatchdogStateError(
            f"{path}: schema_version={sv} does not match {CURRENT_SCHEMA_VERSION}"
        )
    # Only here, at the file: code that builds a WatchdogState with a
    # retired key is still rejected.
    payload = {k: v for k, v in payload.items() if k not in RETIRED_STATE_KEYS}
    try:
        return WatchdogState.model_validate(payload)
    except ValidationError as exc:
        raise WatchdogStateError(f"{path}: {exc}") from exc


def write_state_atomic(state: WatchdogState, path: Path) -> None:
    """Atomic JSON write of the watchdog state."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    payload = state.model_dump(mode="json")
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=parent,
        delete=False,
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as tmp:
        json.dump(payload, tmp, indent=2, sort_keys=True, default=str)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


STALE_RESTART_AGE = timedelta(hours=24)
"""Restarts older than this are forgotten.

While no tick runs (cron removed, the machine off), the watchdog cannot
see whether the supervisor stayed up, and a restart a day old says
nothing about a crash loop now. A live crash loop restarts at least once
every ``restart_backoff_max_s`` plus a tick, far more often than this."""


MAX_BACKOFF_EXPONENT = 32
"""The largest power of two :func:`decide` multiplies the cooldown by (a factor of about 4e9)."""


def _forget_stale(state: WatchdogState, *, now: datetime) -> WatchdogState:
    """Drop the restarts older than :data:`STALE_RESTART_AGE`, and any stamped after ``now``.

    A restart cannot be in the future; one is, when the wall clock stepped back after it was
    recorded (a resumed virtual machine, a time-sync step). Kept, it would hold every later restart
    back until the clock caught up with it, and make a supervisor that is up look as if it had
    been up for a negative time.
    """
    cutoff = now - STALE_RESTART_AGE
    kept = [t for t in state.recent_restarts if cutoff < t <= now]
    if len(kept) == len(state.recent_restarts):
        return state
    future = [t for t in state.recent_restarts if t > now]
    if future:
        logger.warning(
            "dropped %d restart stamp(s) later than now (%s), the newest %s: "
            "the clock stepped back since they were recorded",
            len(future),
            now.isoformat(),
            max(future).isoformat(),
        )
    return state.model_copy(update={"recent_restarts": kept})


def stayed_up_s(settings: WatchdogSettings) -> float:
    """How long the supervisor must be up after its last restart to end a crash loop.

    Ten cooldowns, capped at ``restart_backoff_max_s``: 300 s with the
    defaults. A tick that finds the supervisor up at least this long
    after its last restart clears the restart history, so the next crash
    starts a fresh count. A supervisor that dies sooner, even one that a
    tick found up in between, keeps adding to the count.
    """
    return min(
        settings.restart_cooldown_s * 10,
        settings.restart_backoff_max_s,
    )


def decide(
    *,
    state: WatchdogState,
    supervisor_alive: bool,
    settings: WatchdogSettings,
    clock: Clock,
    lock_held: bool = False,
    lock_holder_pid: int | None = None,
) -> WatchdogDecision:
    """Pure decision: should the watchdog restart now?

    Decision tree:

    1. Supervisor is alive → SKIP (no action). If it has been up
       :func:`stayed_up_s` since its last restart, the restart history
       is cleared: whatever crash loop there was is over.
    2. Supervisor is dead, but another process holds ``global.lock``
       (``lock_held``; ``lock_holder_pid`` is the PID the lock file
       records, if any) → LOCKED. A supervisor started now would exit
       at once, so no restart is counted: a crash-loop count made of
       those refusals would hold back the restart once the lock frees.
    3. Supervisor is dead, and ``crash_loop_threshold`` or more restarts
       since it last stayed up → BACKOFF until the last restart plus
       ``restart_cooldown_s * 2 ** excess``, capped at
       ``restart_backoff_max_s``, where ``excess`` counts the restarts
       from the threshold on (1 at the threshold). The wait doubles with
       each further restart.
    4. Supervisor is dead, last restart within ``restart_cooldown_s`` →
       COOLDOWN (wait).
    5. Otherwise → RESTART.

    Restarts older than :data:`STALE_RESTART_AGE` are dropped first.

    Caller is responsible for actually invoking the restart and for
    persisting :attr:`WatchdogDecision.new_state` afterward.
    """
    now = clock.now()
    state = _forget_stale(state, now=now)

    if supervisor_alive:
        new_state = state
        if state.recent_restarts:
            up_s = (now - state.recent_restarts[-1]).total_seconds()
            if up_s >= stayed_up_s(settings):
                new_state = state.model_copy(update={"recent_restarts": []})
        return WatchdogDecision(
            verdict=WatchdogVerdict.SKIP,
            new_state=new_state,
            next_check_at=None,
            detail="supervisor alive",
        )

    if lock_held:
        holder = "another supervisor"
        if lock_holder_pid is not None:
            holder += f" (pid {lock_holder_pid})"
        return WatchdogDecision(
            verdict=WatchdogVerdict.LOCKED,
            new_state=state,
            next_check_at=None,
            detail=f"{holder} holds global.lock; starting none until it exits",
        )

    # Crash-loop protection takes priority over plain cooldown: rapid
    # repeated restarts is itself the signature of a crash loop, so a
    # "we just restarted, give it a moment" cooldown alone isn't
    # sufficient.
    if len(state.recent_restarts) >= settings.crash_loop_threshold:
        # Compute exponential backoff: each crash beyond the threshold
        # doubles the wait, up to ``restart_backoff_max_s``.
        excess = len(state.recent_restarts) - settings.crash_loop_threshold + 1
        # The exponent is capped: 2 ** 1024 does not convert to a float, and a loop that
        # restarts that often waits the maximum long before the cap changes the answer.
        backoff_s = min(
            settings.restart_cooldown_s * (2 ** min(excess, MAX_BACKOFF_EXPONENT)),
            settings.restart_backoff_max_s,
        )
        last = state.recent_restarts[-1]
        wait_until = last + timedelta(seconds=backoff_s)
        if wait_until > now:
            return WatchdogDecision(
                verdict=WatchdogVerdict.BACKOFF,
                new_state=state,
                next_check_at=wait_until,
                detail=(
                    f"crash loop: {len(state.recent_restarts)} restarts without the "
                    f"supervisor staying up {stayed_up_s(settings):g}s; backing off "
                    f"until {wait_until.isoformat()}"
                ),
            )

    # Below crash-loop threshold: enforce a short cooldown so rapid
    # double-fires (e.g., cron racing the supervisor's startup) don't
    # spawn duplicates.
    if state.recent_restarts:
        last = state.recent_restarts[-1]
        elapsed = (now - last).total_seconds()
        if elapsed < settings.restart_cooldown_s:
            wait_until = last + timedelta(seconds=settings.restart_cooldown_s)
            return WatchdogDecision(
                verdict=WatchdogVerdict.COOLDOWN,
                new_state=state,
                next_check_at=wait_until,
                detail=(
                    f"cooldown: last restart {elapsed:.0f}s ago, "
                    f"need {settings.restart_cooldown_s}s"
                ),
            )

    # OK to restart.
    new_restarts = [*state.recent_restarts, now]
    new_state = state.model_copy(update={"recent_restarts": new_restarts})
    return WatchdogDecision(
        verdict=WatchdogVerdict.RESTART,
        new_state=new_state,
        next_check_at=None,
        detail=(
            f"restart approved (recent count: {len(new_restarts)} "
            f"of threshold {settings.crash_loop_threshold})"
        ),
    )
