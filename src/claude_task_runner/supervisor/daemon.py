"""Long-running supervisor daemon: poll → step → execute → persist.

The daemon is the only piece in :mod:`supervisor` that performs I/O.
It composes the pure :func:`state_machine.step` with:

* :class:`UsageSource` for live readings (or ``FakeUsageSource`` in tests).
* :class:`SupervisorSnapshot` persistence (atomic JSON via
  :mod:`supervisor.persistence`).
* PID file + global lock (:mod:`supervisor.pidfile`).
* Action execution: notifications, event emission, wakeup scheduling.

In-flight tasks are NOT killed when the daemon exits — architectural
invariant 2. When ``[supervisor].adopt_workers`` is on (ADR-0025),
restart recovery is done by :func:`supervisor.adoption.adopt_running_workers`,
which re-attaches a monitor thread to each still-running file-backed
worker (tailing its log to completion); the broad demotion sweep in
:func:`supervisor.reconcile.reconcile_orphans` then only demotes the
survivors that could NOT be adopted. A worker that finished before this
supervisor started is recorded from its stream log first, by
:func:`supervisor.adoption.finalize_exited_workers`. With adoption off,
every running orphan is demoted for a session-resume re-dispatch, as
before.

Driving a single tick is done by :func:`run_one_tick`, which is what
tests exercise. The full daemon loop in :func:`start_daemon` adds
sleep / signal handling around it.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import signal
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import cast

from claude_task_runner.backends.routing import data_rule_notices
from claude_task_runner.clock import Clock, RealClock
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.loader import (
    AccountResolution,
    BrokenAccount,
    BrokenCause,
    ConfigError,
    load_settings,
    resolve_accounts,
)
from claude_task_runner.config.schema import (
    AccountConcurrencyPolicy,
    AccountPolicy,
    ResolvedAccount,
    Settings,
    WorktreeReclaimSettings,
)
from claude_task_runner.queue import store as store_mod
from claude_task_runner.queue.schema import TaskState
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.account_dispatch import QueueCeiling
from claude_task_runner.runner.in_flight import DispatchSlot
from claude_task_runner.runner.spawn_gate import SpawnGate
from claude_task_runner.runner.turn_backs import TurnBackLog
from claude_task_runner.supervisor import account_pause
from claude_task_runner.supervisor import adoption as adoption_mod
from claude_task_runner.supervisor import agent_api as agent_api_mod
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor import pidfile as pidfile_mod
from claude_task_runner.supervisor import reconcile as reconcile_mod
from claude_task_runner.supervisor import reconcile_corrupt as reconcile_corrupt_mod
from claude_task_runner.supervisor import reconcile_silent as reconcile_silent_mod
from claude_task_runner.supervisor import state_machine as sm_mod
from claude_task_runner.supervisor.actions import (
    Action,
    EmitEvent,
    Notify,
    ScheduleWakeupAt,
)
from claude_task_runner.supervisor.leases import LeaseTable
from claude_task_runner.supervisor.states import SupervisorSnapshot
from claude_task_runner.throttle import policy as throttle_policy
from claude_task_runner.usage.drift import (
    UsageCaptureSpawnError,
    UsageCaptureTimeout,
    UsageFormatDrift,
)
from claude_task_runner.usage.models import UsageReading
from claude_task_runner.usage.multi_account_source import MultiAccountSourceError
from claude_task_runner.usage.source import UsageSource
from claude_task_runner.worktree import reclaim as reclaim_mod

logger = logging.getLogger(__name__)


# Type alias for the union of "what one poll can yield".
PollResult = UsageReading | UsageFormatDrift | UsageCaptureTimeout | UsageCaptureSpawnError


def safe_poll(source: UsageSource) -> PollResult:
    """Call ``source.read()`` with the documented exceptions caught.

    Returns the relevant exception object (not raised) so the daemon
    loop stays simple and the state machine can route on type.

    An ``OSError`` the capture did not turn into one of them (a pty or file
    descriptor that cannot be had, a working directory that has gone) is
    logged and returned as a :class:`UsageCaptureSpawnError`, so the tick
    is skipped like any capture that could not start instead of ending the
    supervisor. An account the multi-account source attributed it to stays
    attributed.
    """
    try:
        return source.read()
    except UsageFormatDrift as exc:
        return exc
    except UsageCaptureTimeout as exc:
        return exc
    except UsageCaptureSpawnError as exc:
        return exc
    except OSError as exc:
        logger.error("usage poll failed: %s", exc, exc_info=True)
        return _spawn_error_from(exc)


def _spawn_error_from(exc: OSError) -> UsageCaptureSpawnError:
    """``exc`` as a :class:`UsageCaptureSpawnError`, keeping its account."""
    if isinstance(exc, MultiAccountSourceError):
        inner = UsageCaptureSpawnError(f"usage capture failed: {exc.original}")
        # wrap returns an instance of inner's type as well.
        return cast("UsageCaptureSpawnError", MultiAccountSourceError.wrap(exc.account, inner))
    return UsageCaptureSpawnError(f"usage capture failed: {exc}")


@dataclass(frozen=True)
class TickContext:
    """Inputs the daemon collects each tick before invoking the state machine.

    Surveys the queue (pending + in-flight counts), polls usage, and
    bundles them with the loaded settings. Tests construct one
    explicitly to drive :func:`run_one_tick` deterministically.

    ``account_policies`` maps account name → the :class:`AccountPolicy`
    read from that account's ``runner-account.toml``
    (:func:`config.loader.resolve_accounts`, called every tick). For a
    poll result attributed to an account, :func:`run_one_tick` composes
    its policy onto the queue-wide ``settings.dispatch_pct`` with
    :func:`throttle.policy.resolve`: each ``[dispatch_pct.*]`` key the
    account sets overrides the queue's value, and its ``max_concurrency``
    is the cap the decision ramps down from. An account missing from the
    dict, or a result attributed to no account, gets the queue-wide
    ``[dispatch_pct.*]`` and the queue's concurrency ceiling
    (:func:`_resolve_account_policy`), so the empty default applies the
    queue-wide policy to every tick.

    ``broken_accounts`` names the accounts whose ``runner-account.toml``
    does not load (:class:`config.loader.BrokenAccount`). A poll result
    attributed to one makes no throttle decision, since its policy is
    unknown and nothing stands in for it (ADR-0035).
    """

    settings: Settings
    poll_result: PollResult
    pending_count: int
    in_flight_count: int
    account_policies: dict[str, AccountPolicy] = field(default_factory=dict)
    broken_accounts: frozenset[str] = frozenset()


def run_one_tick(
    snapshot: SupervisorSnapshot,
    ctx: TickContext,
    clock: Clock,
) -> tuple[SupervisorSnapshot, list[Action]]:
    """Drive the state machine for exactly one tick.

    Pure-ish: no I/O performed here either. Action execution is the
    daemon's responsibility (:func:`execute_actions`). Tests can call
    this with hand-built :class:`TickContext` and skip the whole
    side-effects layer.

    Multi-account attribution + per-account dispatch_pct (PR 8 + ADR-0022):
        When ``ctx.poll_result`` is a :class:`UsageReading` with
        ``.account`` set (produced by
        :class:`MultiAccountUsageSource`), the daemon:

        1. Focuses the snapshot on that account's per-account state
           (mirror to top-level so the state machine sees the right
           prior state).
        2. Resolves the per-account ``[dispatch_pct.*]`` policy
           against the queue-wide settings via
           :func:`throttle.policy.resolve`. Per-account ``None``
           fields inherit queue-wide; explicit values override.
           Passes the resulting :class:`ResolvedPolicy` into
           ``StepInput``.
        3. Runs ``step()``.
        4. Copies the resulting top-level state back into
           ``snapshot.accounts[<account>]``.

        A single-account queue's usage source does not name the account,
        so its poll results are attributed to the only configured
        account (:func:`_sole_account`). Dispatch gates on the
        per-account state, so without this the account stayed in the
        state it was seeded with and a throttled queue kept dispatching.

        A poll result that still has no account (several accounts
        configured, but a source that does not name them, as after a
        SIGHUP that added an account) updates only the top-level fields,
        with a policy carrying the queue's concurrency ceiling
        (:func:`_resolve_account_policy`), and logs an error each tick.

    Accounts whose ``runner-account.toml`` does not load
    (``ctx.broken_accounts``):
        A poll result attributed to one makes no decision: only its
        ``last_capture_at`` moves, so the round robin goes on to the next
        account, and its last reading ages as usual.

    Freshness (``[usage].max_reading_age_s``):
        Each tick reads one account, so after ``step()`` every account
        goes through :func:`state_machine.expire_stale_readings`. One that
        takes tasks but whose last clean reading is too old moves to
        NO_READING, and the top-level view is re-mirrored in case it was
        the account read this tick.
    """
    account_name = _reading_account(ctx.poll_result) or _sole_account(ctx.settings)
    if account_name is None:
        logger.error(
            "usage poll result names no account, but %d accounts are configured, so no "
            "account's state is updated and each stops taking tasks once its last "
            "reading is over [usage].max_reading_age_s old. Restart the supervisor "
            "after changing [[accounts]].",
            len(ctx.settings.accounts),
        )
    if account_name is not None and account_name in ctx.broken_accounts:
        # It cannot take tasks (its runner-account.toml does not load, say),
        # so no decision is made for it, which could need its policy. Record the capture so the
        # round robin moves on; its reading ages as usual.
        new_snapshot = _record_capture_only(snapshot, account_name, clock)
        new_snapshot, expiry_actions = sm_mod.expire_stale_readings(
            new_snapshot,
            now=clock.now(),
            max_reading_age_s=ctx.settings.usage.max_reading_age_s,
        )
        if expiry_actions:
            new_snapshot = _focus_on_account(new_snapshot, account_name)
        return new_snapshot, expiry_actions
    focused = _focus_on_account(snapshot, account_name)

    account_policy = _resolve_account_policy(ctx, account_name)
    resolved_policy = throttle_policy.resolve(
        ctx.settings,
        account_policy,
        account_name=account_name or "default",
    )

    inp = sm_mod.StepInput(
        snapshot=focused,
        reading=ctx.poll_result,
        policy=resolved_policy,
        settings_supervisor=ctx.settings.supervisor,
        settings_usage=ctx.settings.usage,
        pending_count=ctx.pending_count,
        in_flight_count=ctx.in_flight_count,
    )
    new_focused, actions = sm_mod.step(inp, clock)
    new_snapshot = _propagate_to_account(new_focused, account_name, clock)
    new_snapshot, expiry_actions = sm_mod.expire_stale_readings(
        new_snapshot,
        now=clock.now(),
        max_reading_age_s=ctx.settings.usage.max_reading_age_s,
    )
    if expiry_actions:
        new_snapshot = _focus_on_account(new_snapshot, account_name)
    return new_snapshot, actions + expiry_actions


def _emit_stuck_sleep_loop_event(
    event_callback: Callable[[str, dict[str, object]], None],
    result: reconcile_silent_mod.ReapResult,
) -> None:
    """Emit ``STUCK_SLEEP_LOOP_EVENT`` for a reap that killed a stuck sleep loop; nothing otherwise.

    A stuck-sleep-loop kill rides on the same ``ReapResult`` as any other reap but carries this
    extra event, so operators can grep for the specific cause and correlate it with the matched
    bash argv. The startup pass and the per-tick pass both emit it.
    """
    if result.stuck_loop_bash_pid is None:
        return
    event_callback(
        reconcile_silent_mod.STUCK_SLEEP_LOOP_EVENT,
        {
            "task_id": result.task_id,
            "claude_pid": result.pid,
            "bash_pid": result.stuck_loop_bash_pid,
            "matched_argv": result.stuck_loop_matched_argv,
            "heartbeat_staleness_s": result.silence_s,
            "sigtermed": result.sigtermed,
        },
    )


def _record_capture_only(
    snapshot: SupervisorSnapshot, account_name: str, clock: Clock
) -> SupervisorSnapshot:
    """``snapshot`` with ``accounts[account_name].last_capture_at`` set to now."""
    acct = snapshot.accounts.get(account_name)
    if acct is None:
        return snapshot
    accounts = dict(snapshot.accounts)
    accounts[account_name] = acct.model_copy(update={"last_capture_at": clock.now()})
    return snapshot.model_copy(update={"accounts": accounts})


def apply_policy_errors(
    snapshot: SupervisorSnapshot, resolution: AccountResolution
) -> SupervisorSnapshot:
    """``snapshot`` with each account's ``policy_error`` set from ``resolution``.

    The error for an account whose ``runner-account.toml`` does not load,
    ``None`` for every other account in the snapshot.
    """
    errors = {b.name: b.error for b in resolution.broken}
    accounts = {
        name: acct
        if acct.policy_error == errors.get(name)
        else acct.model_copy(update={"policy_error": errors.get(name)})
        for name, acct in snapshot.accounts.items()
    }
    if accounts == snapshot.accounts:
        return snapshot
    return snapshot.model_copy(update={"accounts": accounts})


def _file_stamp(path: str) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` of ``path``, or ``None`` when it cannot be read."""
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


@dataclass
class AccountFileWatch:
    """Logs each account that cannot take tasks, and its recovery.

    The supervisor keeps one for its lifetime and shows it every tick's
    :class:`config.loader.AccountResolution`. For a broken account it logs
    one ERROR naming the account and the error, and again only when the
    error changes or, for a ``runner-account.toml`` that does not load,
    the file does, so an edit that leaves it broken is reported too. When
    the account can take tasks again it logs one INFO line saying what
    cleared, by the :attr:`~config.loader.BrokenAccount.cause` it had: the
    file loads (or is gone, so the defaults apply), the ``config_dir`` is
    there, or ``sudo`` is on PATH (or no longer needed). While no declared
    account loads it also logs, once, an ERROR saying nothing can dispatch.
    """

    logged: dict[str, tuple[BrokenCause, str, str, tuple[int, int] | None]] = field(
        default_factory=dict
    )
    """Per broken account: ``(cause, path, error, file stamp)`` of the last
    ERROR; the stamp is ``None`` unless the cause is the file."""

    all_broken_logged: bool = False

    def observe(self, resolution: AccountResolution) -> None:
        for broken in resolution.broken:
            key = (broken.cause, broken.path, broken.error, _broken_stamp(broken))
            if self.logged.get(broken.name) == key:
                continue
            self.logged[broken.name] = key
            logger.error(
                "account %r takes no new tasks until this is fixed: %s",
                broken.name,
                broken.error,
            )
        loaded = {acct.name: acct for acct in resolution.accounts}
        for name in [n for n in self.logged if n not in resolution.broken_names]:
            cause, path, _error, _stamp = self.logged.pop(name)
            if name in loaded:
                logger.info(
                    "account %r takes tasks again: %s", name, _recovery(cause, path, loaded[name])
                )
        if resolution.broken and not resolution.accounts:
            if not self.all_broken_logged:
                self.all_broken_logged = True
                logger.error(
                    "no account can take tasks (%s): nothing is dispatched until one is fixed",
                    ", ".join(b.name for b in resolution.broken),
                )
        else:
            self.all_broken_logged = False


def _broken_stamp(broken: BrokenAccount) -> tuple[int, int] | None:
    """The stamp of ``broken``'s file when the file is what does not load;
    ``None`` for any other cause, whose file (an empty ``path`` included,
    which would stat the working directory) says nothing about it."""
    return _file_stamp(broken.path) if broken.cause == "file" else None


def _recovery(cause: BrokenCause, path: str, account: ResolvedAccount) -> str:
    """What cleared for an account that had ``cause`` and loads again."""
    if cause == "sudo":
        if needs_sudo(account.linux_user):
            return "sudo is on PATH"
        return "its workers no longer run as another Linux user, so it needs no sudo"
    if os.path.lexists(path):
        policy = f"{path} loads"
    else:
        # Deleted, or never there: a config_dir that did not exist
        # (a mount not up yet) and now does without the file.
        policy = (
            f"{path} does not exist, so the defaults apply "
            "(max_concurrency = 1 and the queue's [dispatch_pct.*])"
        )
    if cause == "config_dir":
        return f"its config_dir can be read, and {policy}"
    return policy


def _resolve_account_policy(ctx: TickContext, account_name: str | None) -> AccountPolicy:
    """Pick the :class:`AccountPolicy` to compose into the ResolvedPolicy.

    When the reading is attributed and the account's policy was resolved,
    return it verbatim: its ``max_concurrency`` is the cap
    :func:`runner.account_dispatch.choose_account` applies, so the
    decision's ramp scales the number dispatch really uses. Otherwise
    synthesise a policy that carries the queue's ceiling
    (:attr:`QueueCeiling.value`: an explicit ``[concurrency].max_concurrency``
    when it binds, else the sum of the accounts' own caps, an account
    missing from ``ctx.account_policies`` counting its default of 1 and one
    in ``ctx.broken_accounts`` counting 0) rather than the per-account
    default of 1. ADR-0022 requires
    ``max_concurrency`` never to be implicit.
    """
    if account_name is not None:
        explicit = ctx.account_policies.get(account_name)
        if explicit is not None:
            return explicit
    ceiling = QueueCeiling.of(
        ctx.settings.concurrency.max_concurrency,
        {
            acct.name: ctx.account_policies.get(acct.name, AccountPolicy())
            for acct in ctx.settings.accounts
            if acct.name not in ctx.broken_accounts
        },
        broken=sorted(ctx.broken_accounts),
    )
    return AccountPolicy(
        concurrency=AccountConcurrencyPolicy(max_concurrency=max(1, ceiling.value)),
    )


@dataclass
class QueueCeilingWatch:
    """Logs the queue's concurrency ceiling once per config load, and warns while it binds.

    The supervisor keeps one for its lifetime and shows it every tick's
    :class:`QueueCeiling`. The first tick after a start, and the first
    after :meth:`rearm`, which the supervisor calls on each successful
    reload, log one INFO line with :meth:`QueueCeiling.describe`. While
    ``[concurrency].max_concurrency`` holds the queue below its accounts'
    own caps, it logs one WARNING naming both numbers, and again only when
    either number changes (an edit to the queue TOML or to an account's
    ``runner-account.toml``), after :meth:`rearm`, or after a tick on which
    the ceiling did not bind.
    """

    announce: bool = True
    """Whether the next tick logs the INFO line."""

    warned_for: tuple[int, int] | None = None
    """``(max_concurrency, accounts_total)`` of the last warning; ``None``
    when the next binding tick warns."""

    def rearm(self) -> None:
        """Log the INFO line on the next tick, and warn then if it binds,
        even if the numbers are unchanged."""
        self.announce = True
        self.warned_for = None

    def observe(self, ceiling: QueueCeiling) -> None:
        """Log what :meth:`rearm` or a binding ceiling calls for."""
        if self.announce:
            self.announce = False
            logger.info("concurrency ceiling: %s", ceiling.describe())
        if ceiling.configured is None or not ceiling.binds:
            self.warned_for = None
            return
        key = (ceiling.configured, ceiling.accounts_total)
        if key == self.warned_for:
            return
        self.warned_for = key
        logger.warning(
            "[concurrency].max_concurrency = %d holds the queue below its accounts' "
            "own caps, which sum to %d (%s): at most %d tasks run at once. Delete "
            "the key to make each account's max_concurrency the only limit, or "
            "keep it as a deliberate global cap",
            ceiling.configured,
            ceiling.accounts_total,
            ceiling.breakdown,
            ceiling.configured,
        )


def _reading_account(poll_result: object) -> str | None:
    """Extract the account name from a ``UsageReading`` or attributed exception.

    Returns ``None`` when the reading has no account, or the poll yielded
    an exception with no ``.account`` attribute. A single-account
    source produces both; :func:`run_one_tick` then falls back to
    :func:`_sole_account`.
    """
    name = getattr(poll_result, "account", None)
    return name if isinstance(name, str) and name else None


def _sole_account(settings: Settings) -> str | None:
    """Return the only configured account's name, or ``None`` if there are several.

    With one ``[[accounts]]`` entry (or the legacy ``[claude].config_dir``
    alias, which becomes ``"default"``) the supervisor polls usage with a
    source that returns readings and errors with no account name. They
    can only belong to that one account.
    """
    accounts = settings.accounts
    return accounts[0].name if len(accounts) == 1 else None


def _focus_on_account(
    snapshot: SupervisorSnapshot,
    account_name: str | None,
) -> SupervisorSnapshot:
    """Return a snapshot whose top-level fields mirror ``accounts[name]``.

    No-op when ``account_name`` is None (no account could be named) or
    the name is not in ``snapshot.accounts`` (defensive — covers a race
    where the supervisor's accounts list was reduced mid-tick).

    The state machine reads the top-level fields; mirroring lets it
    operate on the focused account's prior state without changes.
    """
    if account_name is None:
        return snapshot
    acct = snapshot.accounts.get(account_name)
    if acct is None:
        return snapshot
    return snapshot.model_copy(
        update={
            "state": acct.state,
            "since": acct.since,
            "last_5h_util_pct": acct.last_5h_util_pct,
            "last_weekly_util_pct": acct.last_weekly_util_pct,
            "last_5h_reset_at": acct.last_5h_reset_at,
            "last_weekly_reset_at": acct.last_weekly_reset_at,
            "scheduled_wakeup_at": acct.scheduled_wakeup_at,
            "consecutive_clean_polls": acct.consecutive_clean_polls,
            "last_drift_message": acct.last_drift_message,
            "target_concurrency": acct.target_concurrency,
            "last_reading_at": acct.last_reading_at,
        }
    )


def _propagate_to_account(
    snapshot: SupervisorSnapshot,
    account_name: str | None,
    clock: Clock,
) -> SupervisorSnapshot:
    """Copy ``snapshot``'s top-level fields back into ``accounts[name]``.

    Inverse of :func:`_focus_on_account`. Also bumps
    ``accounts[name].last_capture_at`` to the current clock so the
    :class:`MultiAccountUsageSource` round-robin picker advances past
    this account on the next tick.

    No-op when ``account_name`` is None or not in ``snapshot.accounts``:
    the tick then updates only the top-level fields.
    """
    if account_name is None:
        return snapshot
    acct = snapshot.accounts.get(account_name)
    if acct is None:
        return snapshot
    updated_acct = acct.model_copy(
        update={
            "state": snapshot.state,
            "since": snapshot.since,
            "last_5h_util_pct": snapshot.last_5h_util_pct,
            "last_weekly_util_pct": snapshot.last_weekly_util_pct,
            "last_5h_reset_at": snapshot.last_5h_reset_at,
            "last_weekly_reset_at": snapshot.last_weekly_reset_at,
            "scheduled_wakeup_at": snapshot.scheduled_wakeup_at,
            "consecutive_clean_polls": snapshot.consecutive_clean_polls,
            "last_drift_message": snapshot.last_drift_message,
            "target_concurrency": snapshot.target_concurrency,
            "last_reading_at": snapshot.last_reading_at,
            "last_capture_at": clock.now(),
        }
    )
    new_accounts = dict(snapshot.accounts)
    new_accounts[account_name] = updated_acct
    return snapshot.model_copy(update={"accounts": new_accounts})


def execute_actions(
    actions: list[Action],
    *,
    notify_callback: Callable[[str, str], None] | None = None,
    event_callback: Callable[[str, dict[str, object]], None] | None = None,
) -> None:
    """Side-effectful execution of state-machine actions.

    Notifications and event emissions are delegated to caller-supplied
    callbacks so the daemon can wire them to whatever notification
    backend (`notify_send`, file banner, webhook) is configured. The
    other action types (``MonitorInFlight``, ``StopDispatch``,
    ``ScheduleWakeupAt``) are advisory: the caller observes the action
    list and reacts.
    """
    for action in actions:
        if isinstance(action, Notify):
            if notify_callback is not None:
                notify_callback(action.level, action.message)
            else:
                logger.info("notify[%s]: %s", action.level, action.message)
        elif isinstance(action, EmitEvent):
            if event_callback is not None:
                event_callback(action.event_type, action.payload)
            else:
                logger.debug("event %s: %s", action.event_type, action.payload)


def next_wakeup(actions: list[Action]) -> datetime | None:
    """Return the latest ``ScheduleWakeupAt.when`` in ``actions``, or None."""
    when: datetime | None = None
    for action in actions:
        if isinstance(action, ScheduleWakeupAt) and (when is None or action.when > when):
            when = action.when
    return when


REFILL_JOIN_TIMEOUT_S = 1.0
"""Longest a refill pass waits for each turned-back dispatch thread to end.
The thread asks for the pass as the last thing it does, so the wait is
normally a few microseconds; the bound keeps a thread stuck in its exit
from stalling the sleep, and its slot is then reaped at a later pass."""


@dataclass
class RefillPasses:
    """The refill passes the sleep between two ticks may run (ADR-0042).

    A dispatch the pre-dispatch hook turns back frees its slot within
    seconds; a refill pass reuses it before the next tick. ``run_pass`` is
    one pass (:func:`run_refill_pass`), from and to the snapshot it keeps.
    A pass is :meth:`wanted` while ``requested`` says a dispatch was turned
    back since the last one, ``interrupted`` (a stop, a drain, or another
    wake) is false, and fewer than ``max_passes`` have run since the tick,
    so a queue whose every candidate is turned back stops after
    ``max_passes``, with one WARNING.
    """

    run_pass: Callable[[SupervisorSnapshot], SupervisorSnapshot]
    requested: Callable[[], bool]
    interrupted: Callable[[], bool]
    max_passes: int
    snapshot: SupervisorSnapshot
    """The snapshot as the last pass left it; the tick's own before the first."""
    passes: int = 0
    cap_logged: bool = False

    def wanted(self) -> bool:
        """Whether a refill pass should run now."""
        if self.interrupted() or not self.requested():
            return False
        if self.passes < self.max_passes:
            return True
        if not self.cap_logged and self.max_passes > 0:
            self.cap_logged = True
            logger.warning(
                "the pre-dispatch hook turned back the dispatches of all %d refill passes "
                "since the last tick ([dispatch].refill_passes_per_tick); the next tick "
                "dispatches again",
                self.max_passes,
            )
        return False

    def run(self) -> None:
        """Run one pass. A pass that raises is logged and ends the refills
        until the next tick, which dispatches as usual."""
        self.passes += 1
        try:
            self.snapshot = self.run_pass(self.snapshot)
        except Exception:
            logger.exception("refill pass failed; the next tick dispatches as usual")
            self.passes = self.max_passes
            self.cap_logged = True


def sleep_for_next_poll(
    *,
    wakeup_at: datetime | None,
    poll_interval_s: float,
    clock: Clock,
    sleep_fn: Callable[[float], None] = time.sleep,
    refill: RefillPasses | None = None,
) -> None:
    """Sleep until the next poll tick.

    If ``wakeup_at`` is set and is closer than ``poll_interval_s``, we
    sleep until then. Otherwise we sleep ``poll_interval_s``.

    A ``wakeup_at`` that is already due means the next poll is due: we
    return without sleeping. The state machine never schedules a wakeup
    less than one poll interval after its decision, so one that has
    passed means this tick ran that long after deciding (a long worktree
    reclaim, say, or a stalled disk), and a warning says the supervisor
    is not keeping up with its poll interval.

    ``sleep_fn`` does the sleeping. :func:`start_daemon` passes
    :func:`sleep_until_woken`, so that a stop or drain signal ends the
    sleep early, and so does a turned-back dispatch's request for a refill
    pass. With ``refill``, each time the sleep ends early and a pass is
    :meth:`RefillPasses.wanted`, one runs, and the sleep goes on until the
    time it was first due, measured on ``clock``; the next tick is not
    pushed back except by the pass that is running when it falls due.
    """
    now = clock.now()
    delay = float(poll_interval_s)
    if wakeup_at is not None:
        until = (wakeup_at - now).total_seconds()
        if until < 0:
            logger.warning(
                "supervisor is not keeping up with its poll interval: this tick "
                "ended %.1f s after the wakeup it scheduled for %s; polling again "
                "at once",
                -until,
                wakeup_at.isoformat(),
            )
        delay = min(delay, max(until, 0.0))
    due = now + timedelta(seconds=delay)
    while delay > 0:
        sleep_fn(delay)
        if refill is None or not refill.wanted():
            return
        refill.run()
        delay = (due - clock.now()).total_seconds()


def sleep_between_ticks(
    *,
    wakeup_at: datetime | None,
    settings: Settings,
    clock: Clock,
    snapshot: SupervisorSnapshot,
    wake_flag: Mapping[str, bool],
    stopping: Callable[[], bool],
    turn_backs: TurnBackLog,
    run_pass: Callable[[SupervisorSnapshot], SupervisorSnapshot],
    slice_sleep: Callable[[float], None] = time.sleep,
) -> SupervisorSnapshot:
    """The supervisor's sleep after a tick, with its refill passes (ADR-0042).

    Sleeps until the next poll is due (:func:`sleep_for_next_poll`), in
    slices of :func:`sleep_until_woken` that ``slice_sleep`` sleeps. It ends
    early when a signal handler sets ``wake_flag``, and wakes for each
    refill pass ``turn_backs`` asks for, up to
    ``[dispatch].refill_passes_per_tick``, unless ``wake_flag`` is set or
    ``stopping`` (a stop or drain) is true. ``run_pass`` is one pass
    (:func:`run_refill_pass` with the supervisor's arguments). Returns the
    snapshot as the last pass left it, ``snapshot`` itself without one.
    """
    refill = RefillPasses(
        run_pass=run_pass,
        requested=turn_backs.refill_requested,
        interrupted=functools.partial(_woken_or_stopping, wake_flag, stopping),
        max_passes=settings.dispatch.refill_passes_per_tick,
        snapshot=snapshot,
    )
    sleep_for_next_poll(
        wakeup_at=wakeup_at,
        poll_interval_s=settings.usage.poll_interval_s,
        clock=clock,
        sleep_fn=functools.partial(
            sleep_until_woken,
            woken=functools.partial(_woken_or_refill, wake_flag, refill),
            sleep_fn=slice_sleep,
        ),
        refill=refill,
    )
    return refill.snapshot


def _report_exited(
    ex: adoption_mod.ExitedWorkerResult,
    notify_callback: Callable[[str, str], None] | None,
    event_callback: Callable[[str, dict[str, object]], None] | None,
) -> None:
    """Tell the operator that an exited worker's run was recorded from its log."""
    if notify_callback is not None:
        notify_callback(
            "info",
            f"recorded exited worker for task {ex.task_id} from its log "
            f"(pid={ex.pid}): status={ex.status} stop_reason={ex.stop_reason}",
        )
    if event_callback is not None:
        event_callback(
            "exited_worker_finalized",
            {
                "task_id": ex.task_id,
                "pid": ex.pid,
                "log_path": ex.log_path,
                "status": ex.status,
                "stop_reason": ex.stop_reason,
            },
        )


def _record_late_exit(
    state: TaskState,
    *,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    prior_accounts: Mapping[str, str],
    notify_callback: Callable[[str, str], None] | None,
    event_callback: Callable[[str, dict[str, object]], None] | None,
) -> bool:
    """``reconcile_orphans``' ``record_exited``: record the run of ``state``'s
    worker from its log as the startup finalize pass does, report it, and say
    whether it was recorded."""
    ex = adoption_mod.record_if_exited(
        queue_dir, state, settings=settings, clock=clock, prior_accounts=prior_accounts
    )
    if ex is None:
        return False
    logger.info(
        "recorded the run of task %s's worker pid=%s, which exited during startup",
        ex.task_id,
        ex.pid,
    )
    _report_exited(ex, notify_callback, event_callback)
    return True


def _stop_requested(stop_flag: Mapping[str, bool]) -> bool:
    """Whether SIGTERM or SIGINT asked the supervisor to stop."""
    return stop_flag["stop"]


def _stopping(stop_flag: Mapping[str, bool], drain_flag: Mapping[str, bool]) -> bool:
    """Whether the supervisor is stopping or draining, so it starts nothing new."""
    return stop_flag["stop"] or drain_flag["draining"]


def _woken_or_stopping(wake_flag: Mapping[str, bool], stopping: Callable[[], bool]) -> bool:
    """Whether a refill pass must leave the rest to the loop: a signal
    handler asked for a wake, or the supervisor is stopping or draining."""
    return wake_flag["pending"] or stopping()


def _woken_or_refill(wake_flag: Mapping[str, bool], refill: RefillPasses) -> bool:
    """Whether the sleep between ticks ends now: a stop or drain handler set
    ``wake_flag``, or ``refill`` wants a pass."""
    return wake_flag["pending"] or refill.wanted()


def run_refill_pass(
    snapshot: SupervisorSnapshot,
    *,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    in_flight_slots: dict[str, DispatchSlot],
    turn_backs: TurnBackLog,
    state_path: Path,
    spawn_gate: SpawnGate | None = None,
    idle_log: orch_mod.IdleDispatchLog | None = None,
    parked_tracker: adoption_mod.ParkedWorkerTracker | None = None,
    notify_callback: Callable[[str, str], None] | None = None,
    event_callback: Callable[[str, dict[str, object]], None] | None = None,
    lease_table: LeaseTable | None = None,
) -> SupervisorSnapshot:
    """One refill pass (ADR-0042): wait for the turned-back dispatch threads
    to end, then reap, select and dispatch as a tick's dispatch step does,
    on the account states of the last tick, and save the snapshot.

    No usage is read: the pass only reuses slots the last tick's decisions
    already allowed, and each account's cap and throttle target still bound
    it. The account pause markers are read again, as before a tick's
    dispatch.
    """
    answer_refill_requests(turn_backs, in_flight_slots)
    snapshot = account_pause.refresh(queue_dir, snapshot)
    snapshot = orch_mod.tick_dispatch(
        queue_dir=queue_dir,
        settings=settings,
        clock=clock,
        snapshot=snapshot,
        in_flight_slots=in_flight_slots,
        claude_executable=settings.claude.executable,
        notify_callback=notify_callback,
        event_callback=event_callback,
        spawn_gate=spawn_gate,
        idle_log=idle_log,
        parked_tracker=parked_tracker,
        turn_backs=turn_backs,
        lease_table=lease_table,
    )
    snapshot = with_recent_dispatches(snapshot, turn_backs)
    persist_mod.write_atomic(snapshot, state_path)
    return snapshot


def answer_refill_requests(
    turn_backs: TurnBackLog, in_flight_slots: dict[str, DispatchSlot]
) -> None:
    """Take the refill requests made so far, and wait for each requesting
    dispatch thread to end, so that the reap that follows frees its slot.

    Called just before each dispatch step, a tick's and a refill pass's:
    that step answers every request made before it, as a tick answers every
    wake request made before it, and only a turn-back after it asks for
    another pass. A request left over when the passes ran out is answered by
    the next tick rather than spending one of its passes."""
    for task_id in turn_backs.take_refill():
        slot = in_flight_slots.get(task_id)
        if slot is not None:
            slot.thread.join(timeout=REFILL_JOIN_TIMEOUT_S)


def with_recent_dispatches(
    snapshot: SupervisorSnapshot, turn_backs: TurnBackLog
) -> SupervisorSnapshot:
    """``snapshot`` with ``turn_backs``' recent dispatches, for ``supervisor.json``."""
    return snapshot.model_copy(update={"recent_dispatches": turn_backs.recent()})


SIGNAL_CHECK_INTERVAL_S = 0.5
"""Longest :func:`sleep_until_woken` sleeps before it checks its flag again.

It bounds how late the sleep between ticks sees a stop or drain signal
(ADR-0025): :func:`start_daemon` sleeps with :func:`sleep_until_woken`."""


def sleep_until_woken(
    delay: float,
    *,
    woken: Callable[[], bool],
    sleep_fn: Callable[[float], None] = time.sleep,
    slice_s: float = SIGNAL_CHECK_INTERVAL_S,
) -> None:
    """Sleep ``delay`` seconds, or until ``woken()`` returns true.

    Sleeps in slices of at most ``slice_s`` and calls ``woken()`` before
    each one, so a flag that a signal handler sets ends the sleep within
    one slice. A single ``time.sleep(delay)`` would not end early: when a
    handler returns without raising, Python resumes the sleep (PEP 475).

    The handler cannot wake a :class:`threading.Event` instead. Python
    runs a handler in the main thread between two bytecodes, which can be
    inside ``Event.wait`` while it holds the event's lock, and
    ``Event.set`` in the handler then waits for that lock forever. A pipe
    the handler writes to would wake the sleep at once, but it would
    still need this loop: the handler runs only when the main thread
    runs, and a signal the kernel delivers to another thread leaves the
    main thread asleep in ``select`` until its timeout.

    Raises :class:`ValueError` for a ``delay`` that ``time.sleep`` rejects
    (negative, NaN or infinite; an infinite one would otherwise sleep
    forever, a slice at a time) and for a ``slice_s`` that is not a
    positive, finite number of seconds.
    """
    if not math.isfinite(delay) or delay < 0:
        raise ValueError(f"delay must be a finite number of seconds >= 0, got {delay!r}")
    if not (math.isfinite(slice_s) and slice_s > 0):
        raise ValueError(f"slice_s must be a finite number of seconds > 0, got {slice_s!r}")
    remaining = delay
    while remaining > 0 and not woken():
        step = min(remaining, slice_s)
        sleep_fn(step)
        remaining -= step


@dataclass
class TickFailureCounters:
    """Per-subsystem tick-failure tallies for the daemon loop.

    The three subsystems below each run inside a ``try/except
    Exception`` in :func:`start_daemon`: a crash in one must not take
    the supervisor down (architectural invariant — the loop stays
    alive), but a *sustained* outage of any one of them means the
    supervisor "looks alive" while a whole subsystem is silently dead.

    These counters make that observable. ``*_total`` is the lifetime
    count of failures; ``dispatch_consecutive`` tracks the current
    run of back-to-back ``tick_dispatch`` failures (reset to 0 on the
    first success) and drives the escalation in
    :data:`DISPATCH_OUTAGE_ESCALATION_TICKS`. ``dispatch_outage`` is
    set once the escalation fires so a doctor / ops surface can read a
    single boolean rather than re-deriving the threshold.

    A doctor check cannot read this in-memory object directly (it lives
    in the supervisor process); the daemon surfaces the same numbers
    via the ``supervisor_dispatch_outage`` :class:`EmitEvent` so the
    operator's event sink / journal sees the escalation. Persisting the
    counts onto :class:`SupervisorSnapshot` is the natural follow-up
    for the doctor surface (see ``supervisor/states.py``).
    """

    force_dispatch_total: int = 0
    reap_total: int = 0
    dispatch_total: int = 0
    dispatch_consecutive: int = 0
    dispatch_outage: bool = False
    worktree_reclaim_total: int = 0
    """Periodic worktree-reclaim passes (ADR-0034) that raised."""


def worktree_reclaim_due(
    settings: WorktreeReclaimSettings,
    *,
    last_run_at: datetime | None,
    now: datetime,
    draining: bool,
) -> bool:
    """Whether the periodic worktree-reclaim pass (ADR-0034) should run now.

    Never when ``[worktree_reclaim].periodic`` is off, and never in drain
    mode (the operator's intent there is "finish what is running and exit").
    Otherwise on the first tick, then once every ``interval_s``.
    """
    if not settings.periodic or draining:
        return False
    if last_run_at is None:
        return True
    return (now - last_run_at).total_seconds() >= settings.interval_s


def run_worktree_reclaim(
    *,
    queue_dir: Path,
    settings: WorktreeReclaimSettings,
    in_flight_task_ids: set[str],
    notify_callback: Callable[[str, str], None] | None = None,
    event_callback: Callable[[str, dict[str, object]], None] | None = None,
    clones: reclaim_mod.CloneScope | None = None,
) -> reclaim_mod.ReclaimReport:
    """Run one periodic reclaim pass, bounded by ``max_per_pass`` removals.

    Each removal becomes a ``worktree_reclaimed`` event. A failed fetch is
    one warning notification; a failed probe or removal is a warning plus a
    ``worktree_reclaim_failed`` event. Worktrees that are merely kept (not
    completed, not merged, dirty...) are logged at DEBUG only: on a live
    queue most worktrees are kept on most passes. ``clones`` says which
    workspace clones the pass may remove (:func:`reclaim_mod.clone_scope`).
    """
    report = reclaim_mod.reclaim_worktrees(
        queue_dir,
        settings,
        apply=True,
        in_flight_task_ids=in_flight_task_ids,
        limit=settings.max_per_pass,
        clones=clones,
    )
    for error in report.errors:
        logger.warning("worktree reclaim: %s", error)
        if notify_callback is not None:
            notify_callback("warning", f"worktree reclaim: {error}")
    for result in report.results:
        if result.outcome is reclaim_mod.Outcome.RECLAIMED:
            if event_callback is not None:
                event_callback("worktree_reclaimed", result.to_json())
            if result.branch_deleted is False:
                logger.warning("worktree reclaim, task %s: %s", result.task_id, result.detail)
        elif (
            result.outcome is reclaim_mod.Outcome.FAILED
            or result.reason is reclaim_mod.KeepReason.GIT_ERROR
        ):
            logger.warning("worktree reclaim failed for task %s: %s", result.task_id, result.detail)
            if notify_callback is not None:
                notify_callback(
                    "warning", f"worktree reclaim failed for task {result.task_id}: {result.detail}"
                )
            if event_callback is not None:
                event_callback("worktree_reclaim_failed", result.to_json())
        else:
            logger.debug(
                "worktree reclaim, task %s: %s (%s)",
                result.task_id,
                result.outcome.value,
                result.detail,
            )
    logger.info("worktree reclaim: %s", report.summary())
    return report


# After this many *consecutive* ``tick_dispatch`` failures the daemon
# escalates: a prominent ERROR is logged and a
# ``supervisor_dispatch_outage`` event is emitted. The supervisor is
# NOT halted — halting would drop the live in-flight slot map and
# orphan running tasks (architectural invariant 2). Escalation is the
# clean alerting mechanism; the operator decides whether to restart.
DISPATCH_OUTAGE_ESCALATION_TICKS = 5


@dataclass
class DaemonHandle:
    """Returned by :func:`start_daemon` so callers can inspect / stop it.

    The ``tick_failures`` field carries the
    :class:`TickFailureCounters` accumulated over the loop's lifetime,
    so a caller (or a test) can inspect whether a subsystem was
    silently failing even though the supervisor stayed up.
    """

    queue_dir: Path
    state_path: Path
    pid_path: Path
    tick_failures: TickFailureCounters = field(default_factory=TickFailureCounters)


def _diff_settings(old: Settings, new: Settings) -> int:
    """Return a coarse count of top-level setting groups whose dumped JSON differs.

    Used only for the SIGHUP reload summary log line; we don't try to
    pinpoint individual keys (the operator can compare the TOML files
    if they want detail). Returns 0 when the merged dicts are equal,
    so the SIGHUP path can emit "0 changes" idempotently.
    """
    old_d = old.model_dump(mode="json")
    new_d = new.model_dump(mode="json")
    if old_d == new_d:
        return 0
    keys = set(old_d) | set(new_d)
    return sum(1 for k in keys if old_d.get(k) != new_d.get(k))


SignalHandler = Callable[[int, FrameType | None], object]
"""A Python-level signal handler, as :func:`signal.signal` takes one."""


@contextmanager
def _signal_handlers_installed(handlers: Mapping[int, SignalHandler]) -> Iterator[None]:
    """Install ``handlers`` for the block, then put back the ones they replaced.

    :func:`start_daemon` runs in its caller's process, and a handler left
    behind outlives the loop it served. Its handlers used to stay: after
    it returned in a pytest run, SIGTERM and SIGINT still went to its
    ``_on_signal``, so neither Ctrl-C nor ``timeout`` could stop the run.
    The previous handlers are restored when the block exits, by return or
    by exception. One that :func:`signal.getsignal` reports as ``None``
    was installed outside Python and cannot be restored, so ours stays.
    """
    previous = {signum: signal.getsignal(signum) for signum in handlers}
    try:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        yield
    finally:
        for signum, old in previous.items():
            if old is not None:
                signal.signal(signum, old)


WORKER_START_WAIT_S = 10.0
"""Longest a stopping :func:`start_daemon` waits for dispatch threads that
have started a worker but not yet recorded its pid (:mod:`runner.spawn_gate`).

That window is one ``Popen`` and one state write, so it normally lasts
milliseconds. The bound matters only when the write stalls on a slow disk,
and it keeps the exit well inside the systemd unit's ``TimeoutStopSec``."""


def _wait_for_worker_starts(gate: SpawnGate) -> None:
    """Close ``gate``, wait for the workers being started, and log any that
    still have no pid on record when the wait ends. A forced request whose
    dispatch had not started is filed again from this thread
    (:meth:`runner.spawn_gate.SpawnGate.refile_claims`)."""
    starting = gate.close(WORKER_START_WAIT_S)
    refiled = gate.refile_claims()
    if refiled:
        logger.info(
            "supervisor exiting: %d forced request(s) whose dispatch had not started are "
            "on file again for the next supervisor: %s",
            len(refiled),
            refiled,
        )
    if starting:
        logger.error(
            "supervisor exiting with %d worker(s) still starting after %g s and "
            "no pid on record: %s. The next supervisor cannot adopt them and will "
            "dispatch these tasks again; check each for a second claude process",
            len(starting),
            WORKER_START_WAIT_S,
            starting,
        )


def start_daemon(
    *,
    queue_dir: Path,
    settings: Settings,
    source: UsageSource | None = None,
    source_builder: Callable[[Callable[[], SupervisorSnapshot]], UsageSource] | None = None,
    pending_count_fn: Callable[[], int],
    in_flight_count_fn: Callable[[], int],
    clock: Clock | None = None,
    notify_callback: Callable[[str, str], None] | None = None,
    event_callback: Callable[[str, dict[str, object]], None] | None = None,
    install_signal_handlers: bool = True,
    max_ticks: int | None = None,
    config_path: Path | None = None,
) -> DaemonHandle:
    """Run the supervisor loop in the calling thread.

    Acquires the host-wide lock (single supervisor enforcement),
    persists each tick, sleeps between polls. Returns the
    :class:`DaemonHandle` once the loop exits (e.g., on SIGTERM).

    Parameters
    ----------
    config_path
        Path to ``claude_runner.toml``, recorded so the SIGHUP handler
        can re-read it. When ``None`` (the historical default), SIGHUP
        re-reads only the package defaults — useful in tests but in
        production callers should pass the same path they fed to
        ``load_settings``.
    max_ticks
        Caps the loop at N ticks — used in integration tests to drive
        a finite number of state transitions deterministically.

    Signal handling (when ``install_signal_handlers=True``). The handlers
    replace the caller's for the duration of the call only: the previous
    ones are put back when this returns or raises.

    * ``SIGTERM`` / ``SIGINT`` — request a clean stop. A stop ends the
      sleep between ticks within :data:`SIGNAL_CHECK_INTERVAL_S`. One
      that arrives during a tick ends it once its usage poll returns,
      before anything is dispatched. In-flight workers are NOT killed
      (architectural invariant 2). With ``[supervisor].adopt_workers``
      on, the process exits without joining the dispatch threads and
      the next supervisor adopts the workers (ADR-0025). It waits only
      for a thread that has started a worker to record its pid, for at
      most :data:`WORKER_START_WAIT_S` (see :mod:`runner.spawn_gate`).
      With it off, the interpreter joins the threads at exit, so each
      in-flight attempt finishes first.
    * ``SIGUSR1`` — drain: stop dispatching, keep ticking, and exit once
      no task is in flight. It ends the sleep like a stop, so the first
      drain tick runs at once. Later drain ticks keep the poll interval.
    * ``SIGHUP`` — request a hot-reload of ``claude_runner.toml`` on
      the next tick. It does not end the sleep, so the reload waits for
      the next scheduled tick. Newly-added task YAMLs in ``todo/`` are
      picked up automatically because the orchestrator rescans on every
      tick. Malformed TOML is logged and the old config stays active.
      In-flight tasks are unaffected.
    """
    clk = clock if clock is not None else RealClock()

    state_path = persist_mod.supervisor_state_path(queue_dir, settings.supervisor.state_file)
    # A change in where tasks may go is never silent (ADR-0047 section 4).
    for notice in data_rule_notices(settings):
        logger.warning("data rules: %s", notice)
    pid_path = queue_dir / ".claude_task_runner" / "supervisor.pid"
    tick_failures = TickFailureCounters()
    handle = DaemonHandle(
        queue_dir=queue_dir,
        state_path=state_path,
        pid_path=pid_path,
        tick_failures=tick_failures,
    )

    stop_flag = {"stop": False}
    reload_flag = {"pending": False}
    drain_flag = {"draining": False}
    # Set by the stop and drain handlers so that sleep_until_woken ends
    # the sleep between ticks; cleared at the top of each tick, which
    # acts on the request. A handler only assigns to these dicts: it must
    # not take a lock (see sleep_until_woken).
    wake_flag = {"pending": False}

    def _on_signal(signum: int, _frame: object) -> None:
        # SIGTERM / SIGINT request a stop. The loop checks for it before a
        # tick's dispatch phase and again before the sleep, and the sleep
        # ends within SIGNAL_CHECK_INTERVAL_S. A tick already under way
        # finishes its usage poll first. With adoption on (ADR-0025) the
        # dispatch threads are daemons, so the process then exits WITHOUT
        # joining them and the file-backed workers survive for the next
        # supervisor to adopt; it waits only for a worker being started to
        # have its pid on record (runner.spawn_gate). With adoption off
        # the threads are non-daemon, so the interpreter joins them at
        # exit and each in-flight attempt finishes first (the historical
        # behaviour).
        if settings.supervisor.adopt_workers:
            logger.info(
                "supervisor caught signal %s; fast stop (adopt_workers on — "
                "workers keep running for the next supervisor)",
                signum,
            )
        else:
            logger.info("supervisor caught signal %s; stopping", signum)
        stop_flag["stop"] = True
        wake_flag["pending"] = True

    def _on_sighup(_signum: int, _frame: object) -> None:
        # Defer the reload to the next tick — running reload work
        # inside the signal handler would be unsafe (re-entrant I/O,
        # GIL surprises). The handler only flips a flag. It leaves the
        # sleep alone, so the reload waits for the next scheduled tick:
        # nothing waits on a reload the way systemd waits on a stop, and
        # an early tick would add a usage poll per SIGHUP.
        logger.info("supervisor caught SIGHUP; reload pending on next tick")
        reload_flag["pending"] = True

    def _on_sigusr1(_signum: int, _frame: object) -> None:
        # Graceful drain (PR 11). Operator (or systemd's ExecStop)
        # delivers SIGUSR1 when they want to restart without losing
        # in-flight work. The handler flips the drain flag; the main
        # loop stops dispatching new tasks but keeps ticking so the
        # reaper sees in-flight completions. Once in_flight_slots is
        # empty, the loop exits cleanly. Idempotent — a second
        # SIGUSR1 doesn't do anything new. It ends the sleep, so the
        # first drain tick runs at once; the ticks after it keep the
        # poll interval, because each tick clears wake_flag.
        if not drain_flag["draining"]:
            logger.info(
                "supervisor caught SIGUSR1; entering drain mode "
                "(no new dispatches; exit when in_flight=0)"
            )
        drain_flag["draining"] = True
        wake_flag["pending"] = True

    handlers: dict[int, SignalHandler] = (
        {
            signal.SIGTERM: _on_signal,
            signal.SIGINT: _on_signal,
            signal.SIGHUP: _on_sighup,
            signal.SIGUSR1: _on_sigusr1,
        }
        if install_signal_handlers
        else {}
    )

    # Tracks live dispatch slots (thread + account attribution) keyed by
    # task id. With [supervisor].adopt_workers off the threads are
    # non-daemon, so the supervisor process won't terminate until in-flight
    # tasks finish; with it on they are daemon threads and the next
    # supervisor adopts their workers (ADR-0025). Either way in-flight
    # tasks are not killed by supervisor death (invariant 2). The slot's
    # ``account`` field is the source of truth for
    # :class:`InFlightRecord` rebuilds each tick.
    in_flight_slots: dict[str, DispatchSlot] = {}
    # Every dispatch thread this run starts holds this gate while it starts
    # a worker; the exit below waits for them (runner.spawn_gate). Once a
    # stop is asked for, the gate admits no more, so no dispatch starts a
    # worker after the signal, wherever it was when the signal came.
    spawn_gate = SpawnGate(stopping=functools.partial(_stop_requested, stop_flag))
    # Remembers the last "no eligible tasks" summary across ticks so a
    # drained queue logs it once per change, not once per tick.
    idle_log = orch_mod.IdleDispatchLog()
    # Workers parked with no monitor thread: retry delays, and the parks and
    # recorded runs queued between ticks (supervisor.adoption).
    parked_tracker = adoption_mod.ParkedWorkerTracker()

    # The lease API's table and listener (ADR-0048), once started below.
    agent_api: tuple[LeaseTable, agent_api_mod.AgentApiServer] | None = None

    # The handlers go in before the lock is taken, so a stop during startup
    # still reaches the loop's first check, and come out after it is
    # released, whether this returns or raises.
    with _signal_handlers_installed(handlers), pidfile_mod.acquire_global_lock():
        pidfile_mod.write_pid_file(pid_path)
        try:
            account_names = [a.name for a in settings.accounts]
            loaded = persist_mod.load(state_path)
            snapshot = (
                persist_mod.initial_snapshot(since=clk.now(), account_names=account_names)
                if loaded is None
                else persist_mod.sync_accounts(loaded, since=clk.now(), account_names=account_names)
            )
            # Dispatches the pre-dispatch hook turns back ask for refill
            # passes through this; the recent ones carry over a restart.
            turn_backs = TurnBackLog(snapshot.recent_dispatches)
            # Operator pauses live in marker files (supervisor.account_pause).
            # On a queue's first start, pauses supervisor.json records get
            # markers so the first refresh keeps them.
            kept_pauses = account_pause.adopt_snapshot_flags(queue_dir, snapshot)
            if kept_pauses:
                logger.info(
                    "kept the account pause recorded in %s for: %s",
                    state_path.name,
                    ", ".join(kept_pauses),
                )
            snapshot = account_pause.refresh(queue_dir, snapshot)

            # Corrupt-state quarantine (ADR-0028): MUST run before every
            # other recovery pass. A TaskState YAML left unparseable by a
            # crash / power-loss mid-write is silently skipped by the
            # silent-orphan reaper, adoption, AND reconcile_orphans alike
            # -- the task never reconciles, never re-dispatches, never
            # finishes (a "corrupt-state zombie"). Move each such file to
            # state/.corrupt/ so the task reverts to the no-state==pending
            # baseline and re-dispatches; a salvageable completed status
            # is preserved so finished work is not redone.
            if settings.supervisor.quarantine_corrupt_state:
                corrupt_results = reconcile_corrupt_mod.quarantine_corrupt_state_files(
                    queue_dir, now=clk.now()
                )
                for cr in corrupt_results:
                    if notify_callback is not None:
                        notify_callback(
                            "warning",
                            f"corrupt-state quarantine: task {cr.task_id} "
                            + (
                                f"(preserved {cr.preserved_status})"
                                if cr.preserved_status
                                else "(reverts to pending)"
                            ),
                        )
                    if event_callback is not None:
                        event_callback(
                            "corrupt_state_quarantined",
                            {
                                "task_id": cr.task_id,
                                "quarantined_path": cr.quarantined_path,
                                "preserved_status": cr.preserved_status,
                            },
                        )
                if corrupt_results:
                    logger.warning(
                        "quarantined %d corrupt state file(s) on startup: %s",
                        len(corrupt_results),
                        sorted(cr.task_id for cr in corrupt_results),
                    )

            # A state lock file outlives a state file removed by hand, or a lock
            # taken for a task with no state; nothing else removes it.
            orphan_locks = store_mod.remove_orphan_state_locks(queue_dir)
            if orphan_locks:
                logger.info(
                    "removed %d lock file(s) of state files that are gone: %s",
                    len(orphan_locks),
                    [lock.name for lock in orphan_locks],
                )
            # The lease API (ADR-0048) starts before the recovery passes: it
            # reloads the leases on record, and the tasks agents still run on
            # them are followed, not reaped or demoted. ``snapshot`` is read at
            # each restart an agent asks for, so it sees the latest tick's.
            agent_api = agent_api_mod.start_agent_api(
                settings,
                clk,
                queue_dir,
                admit=agent_api_mod.admission(queue_dir, lambda: snapshot),
            )
            lease_table = agent_api[0] if agent_api is not None else None

            # Exited-worker finalize (ADR-0025, amended 2026-09-26): must
            # precede the silent-orphan reaper and reconcile_orphans. A
            # file-backed worker that finished after the last supervisor
            # stopped leaves its task "running" with a dead pid, and those
            # passes would park it possibly_hung or demote it for a
            # re-dispatch although its work is done. Its stream log holds
            # the terminal result event, so record the run from the log,
            # as the adoption monitor would have. A dead worker with no
            # result event crashed and is left to the passes below. The
            # snapshot's in_flight records are still the previous
            # supervisor's here, and name each task's dispatch account.
            exited = adoption_mod.finalize_exited_workers(
                queue_dir,
                settings=settings,
                clock=clk,
                prior_in_flight=snapshot.in_flight,
            )
            for ex in exited:
                _report_exited(ex, notify_callback, event_callback)
            if exited:
                logger.info(
                    "recorded %d worker(s) that exited while no supervisor ran: %s",
                    len(exited),
                    sorted(ex.task_id for ex in exited),
                )

            # Silent-orphan reaper (must precede reconcile_orphans):
            # walks in-flight state YAMLs and grades each by heartbeat
            # silence — SILENT → possibly_hung (parked for operator),
            # KILL → terminate the worker's process group, then failed.
            # Skipping this pass would let reconcile_orphans's broad
            # demotion sweep auto-redispatch tasks that are genuinely
            # hung, burning slots on a re-hang.
            silent_results = reconcile_silent_mod.reconcile_silent_orphans(
                queue_dir,
                settings=settings.task_caps,
                clock=clk,
            )
            for result in silent_results:
                if notify_callback is not None:
                    notify_callback(
                        "warning",
                        f"silent-orphan task {result.task_id}: "
                        f"verdict={result.verdict.value} silence="
                        f"{result.silence_s:.0f}s pid={result.pid} "
                        f"sigtermed={result.sigtermed}",
                    )
                if event_callback is not None:
                    event_callback(
                        "silent_orphan_reaped",
                        {
                            "task_id": result.task_id,
                            "verdict": result.verdict.value,
                            "silence_s": result.silence_s,
                            "pid": result.pid,
                            "sigtermed": result.sigtermed,
                        },
                    )
                    _emit_stuck_sleep_loop_event(event_callback, result)

            # Startup adoption (ADR-0025): re-attach to still-running
            # file-backed workers BEFORE the demotion sweep. Each adopted
            # task gets a DispatchSlot whose thread tails the worker's log
            # to completion; the adopted ids are then shielded from
            # reconcile_orphans below so it doesn't demote a live worker.
            # No-op when [supervisor].adopt_workers is off (legacy
            # demote-on-restart behaviour is preserved). Runs AFTER the
            # silent-orphan reaper so SILENT / KILL survivors are already
            # demoted and only HEALTHY live workers are adopted.
            adopted = adoption_mod.adopt_running_workers(
                queue_dir,
                settings=settings,
                clock=clk,
                in_flight_slots=in_flight_slots,
                prior_in_flight=snapshot.in_flight,
                on_park=parked_tracker.note_park,
            )
            adopted_ids = {a.task_id for a in adopted}
            if lease_table is not None:
                followed = adoption_mod.follow_held_leases(
                    queue_dir,
                    table=lease_table,
                    settings=settings,
                    clock=clk,
                    in_flight_slots=in_flight_slots,
                )
                adopted_ids.update(followed)
            for adoption in adopted:
                if notify_callback is not None:
                    notify_callback(
                        "info",
                        f"adopted running worker for task {adoption.task_id} (pid={adoption.pid})",
                    )
                if event_callback is not None:
                    event_callback(
                        "worker_adopted",
                        {
                            "task_id": adoption.task_id,
                            "pid": adoption.pid,
                            "log_path": adoption.log_path,
                        },
                    )
            if adopted_ids:
                logger.info(
                    "adopted %d running worker(s) on startup: %s",
                    len(adopted_ids),
                    sorted(adopted_ids),
                )

            # Orphan reconciliation (PR 12): if the previous supervisor
            # exited ungracefully (crash, SIGKILL after TimeoutStopSec, or
            # the bootstrap case of a pre-drain-handler supervisor being
            # forcibly restarted), TaskState YAMLs are stuck at
            # status="running" with their session_id recorded. Demote
            # those orphans to "failed" so the orchestrator picks them up
            # via the normal session-resume path
            # (runner.session.plan_next_spawn → claude --resume <id>).
            # Clear the stale snapshot.in_flight records the dead
            # supervisor wrote — this supervisor owns the in-memory slot
            # map from here on. Runs AFTER the silent-orphan reaper so
            # SILENT / KILL tasks have already been flagged distinctly;
            # this sweep then handles the remaining HEALTHY-but-orphaned
            # set (recent dispatches that the dead supervisor didn't
            # have time to mark possibly_hung). Adopted tasks (ADR-0025)
            # are shielded — they have a live worker + monitor thread — and
            # one whose worker still runs unadopted is parked possibly_hung.
            # A worker can exit after the finalize pass above found it running
            # and before adoption looked: its run is recorded from its log here,
            # not lost to a demotion.
            snapshot, orphan_ids, parked = reconcile_mod.reconcile_orphans(
                queue_dir,
                snapshot,
                adopted_ids=adopted_ids,
                record_exited=functools.partial(
                    _record_late_exit,
                    queue_dir=queue_dir,
                    settings=settings,
                    clock=clk,
                    prior_accounts=adoption_mod.accounts_in_flight_before(
                        settings, snapshot.in_flight
                    ),
                    notify_callback=notify_callback,
                    event_callback=event_callback,
                )
                if settings.supervisor.adopt_workers
                else None,
            )
            for p in parked:
                reconcile_mod.report_park(p, notify_callback, event_callback)
            if orphan_ids:
                logger.info(
                    "reconciled %d orphan task(s) for session resume: %s",
                    len(orphan_ids),
                    orphan_ids,
                )
            persist_mod.write_atomic(snapshot, state_path)

            prior_pending = pending_count_fn()

            # If the caller passed a source_builder, instantiate the
            # source now that we have the loaded snapshot. The builder
            # gets a snapshot accessor so a multi-account wrapper can
            # consult the freshest ``accounts[*].last_capture_at``
            # between ticks. ``source`` (the plain pre-built source)
            # remains supported for single-account / test paths.
            if source_builder is not None and source is None:

                def _get_snapshot() -> SupervisorSnapshot:
                    return snapshot

                effective_source: UsageSource = source_builder(_get_snapshot)
            elif source is not None:
                effective_source = source
            else:
                raise ValueError(
                    "start_daemon requires either source or source_builder; got neither"
                )

            ticks = 0
            last_worktree_reclaim_at: datetime | None = None
            ceiling_watch = QueueCeilingWatch()
            account_file_watch = AccountFileWatch()
            while not stop_flag["stop"]:
                if max_ticks is not None and ticks >= max_ticks:
                    break
                # This tick answers every wake request made before it. One
                # made during the tick ends the next sleep at once.
                wake_flag["pending"] = False

                if reload_flag["pending"]:
                    reloaded, prior_pending = _apply_sighup_reload(
                        current=settings,
                        config_path=config_path,
                        prior_pending=prior_pending,
                        pending_count_fn=pending_count_fn,
                    )
                    # A failed reload returns the config already in force.
                    if reloaded is not settings:
                        ceiling_watch.rearm()
                        reloaded = keep_started_agents(settings, reloaded)
                    settings = reloaded
                    reload_flag["pending"] = False

                # Resolve account policies each tick so per-account
                # runner-account.toml edits are picked up live (matches
                # the live-config posture of `resolve_accounts` already
                # called per-tick from tick_dispatch). An account whose
                # file does not load is reported, recorded in the snapshot
                # and left out of the policies; it never stops the loop.
                resolution = resolve_accounts(settings)
                account_policies = resolution.policies
                account_file_watch.observe(resolution)
                snapshot = apply_policy_errors(snapshot, resolution)
                ceiling_watch.observe(
                    QueueCeiling.of(
                        settings.concurrency.max_concurrency,
                        account_policies,
                        broken=(b.name for b in resolution.broken),
                    )
                )

                ctx = TickContext(
                    settings=settings,
                    poll_result=safe_poll(effective_source),
                    pending_count=pending_count_fn(),
                    in_flight_count=in_flight_count_fn(),
                    account_policies=account_policies,
                    broken_accounts=resolution.broken_names,
                )
                snapshot, actions = run_one_tick(snapshot, ctx, clk)
                execute_actions(
                    actions,
                    notify_callback=notify_callback,
                    event_callback=event_callback,
                )
                snapshot = account_pause.refresh(queue_dir, snapshot)
                persist_mod.write_atomic(snapshot, state_path)

                # A stop that arrived during the usage poll ends the tick
                # here, before anything is dispatched. A new dispatch would
                # only hold up the exit: it waits for that worker to start
                # (adoption on) or for its whole attempt (adoption off).
                if stop_flag["stop"]:
                    break

                # Drain force-dispatch requests BEFORE the throttle gate so
                # operator overrides land even when the state machine has
                # parked the supervisor in THROTTLED_5H / THROTTLED_WEEKLY.
                #
                # Skipped entirely in drain mode: force-dispatch is by
                # definition new work, and the operator's intent during
                # drain is "finish what's running and exit." The next
                # supervisor picks up the request file.
                if not drain_flag["draining"]:
                    try:
                        fd_mod.tick_consume(
                            queue_dir=queue_dir,
                            settings=settings,
                            clock=clk,
                            in_flight_slots=in_flight_slots,
                            claude_executable=settings.claude.executable,
                            spawn_gate=spawn_gate,
                            prior_in_flight=snapshot.in_flight,
                            on_park=parked_tracker.note_park,
                            lease_table=lease_table,
                        )
                    except Exception:
                        # Keep the loop alive, but tally the failure so a
                        # sustained force-dispatch outage is observable
                        # (finding: was daemon.py:598). The doctor surface
                        # is a separate concern; here we only expose the
                        # count.
                        tick_failures.force_dispatch_total += 1
                        logger.exception(
                            "force-dispatch tick_consume failed (total=%d)",
                            tick_failures.force_dispatch_total,
                        )

                # Steady-state silent-orphan reap (companion to the
                # startup pass above). Runs every
                # ``[task_caps].steady_state_reap_interval_ticks`` ticks
                # against the orchestrator's live slot map. Covers the
                # silent-but-alive case where the dispatcher's loop is
                # wedged on a stdout read (the subprocess emits no
                # events for hours) — its in-process kill check is
                # event-driven and cannot fire. The supervisor's tick
                # reads the state YAML and acts on the recorded pid
                # without consulting the dispatcher.
                #
                # Skipped in drain mode: the operator's intent is
                # "finish what's running and exit", and reaping a still-
                # alive in-flight task during drain would cause the
                # very thread the drain is waiting for to terminate
                # mid-tick, racing the drain-complete check below.
                reap_interval = max(1, settings.task_caps.steady_state_reap_interval_ticks)
                if not drain_flag["draining"] and ticks % reap_interval == 0:
                    try:
                        steady_results = reconcile_silent_mod.reap_silent_orphans_tick(
                            queue_dir,
                            set(in_flight_slots.keys()),
                            settings=settings.task_caps,
                            clock=clk,
                        )
                    except Exception:
                        # Tally so a sustained reap outage (orphans
                        # silently accumulating) is observable (finding:
                        # was daemon.py:626).
                        tick_failures.reap_total += 1
                        logger.exception(
                            "per-tick silent-orphan reap failed (total=%d)",
                            tick_failures.reap_total,
                        )
                    else:
                        for result in steady_results:
                            if notify_callback is not None:
                                notify_callback(
                                    "warning",
                                    f"silent-orphan task {result.task_id}: "
                                    f"verdict={result.verdict.value} silence="
                                    f"{result.silence_s:.0f}s pid={result.pid} "
                                    f"sigtermed={result.sigtermed} "
                                    f"(steady-state)",
                                )
                            if event_callback is not None:
                                event_callback(
                                    "silent_orphan_reaped_steady_state",
                                    {
                                        "task_id": result.task_id,
                                        "verdict": result.verdict.value,
                                        "silence_s": result.silence_s,
                                        "pid": result.pid,
                                        "sigtermed": result.sigtermed,
                                    },
                                )
                                _emit_stuck_sleep_loop_event(event_callback, result)

                # Reap finished dispatch threads + spawn new ones up to the
                # target concurrency. tick_dispatch returns the snapshot
                # with the refreshed InFlightRecord list; persist it so
                # ``account list`` (and a restarted supervisor) see the
                # current attribution. In drain mode tick_dispatch skips
                # the dispatch step but still reaps + refreshes.
                try:
                    # Read the pause markers again right before dispatch: the
                    # force-dispatch and silent-reaper steps since the last read
                    # can take long enough for a pause to land in between.
                    snapshot = account_pause.refresh(queue_dir, snapshot)
                    answer_refill_requests(turn_backs, in_flight_slots)
                    snapshot = orch_mod.tick_dispatch(
                        queue_dir=queue_dir,
                        settings=settings,
                        clock=clk,
                        snapshot=snapshot,
                        in_flight_slots=in_flight_slots,
                        claude_executable=settings.claude.executable,
                        draining=drain_flag["draining"],
                        notify_callback=notify_callback,
                        event_callback=event_callback,
                        spawn_gate=spawn_gate,
                        idle_log=idle_log,
                        parked_tracker=parked_tracker,
                        turn_backs=turn_backs,
                        lease_table=lease_table,
                    )
                    snapshot = with_recent_dispatches(snapshot, turn_backs)
                    persist_mod.write_atomic(snapshot, state_path)
                except Exception:
                    # Dispatch is the supervisor's core job: if it is fully
                    # broken the process still "looks alive" but never
                    # dispatches. Count consecutive failures and escalate
                    # once they exceed the threshold (finding: was
                    # daemon.py:668). We do NOT halt — that would orphan
                    # the live in-flight slot map (invariant 2); the
                    # EmitEvent is the alerting hook a doctor/ops surface
                    # consumes.
                    tick_failures.dispatch_total += 1
                    tick_failures.dispatch_consecutive += 1
                    logger.exception(
                        "tick_dispatch failed (consecutive=%d, total=%d)",
                        tick_failures.dispatch_consecutive,
                        tick_failures.dispatch_total,
                    )
                    # Escalate once on the threshold-crossing edge (the
                    # ``dispatch_outage`` flag de-dupes so a long outage
                    # doesn't spam the operator every tick). A later clean
                    # tick clears the flag, re-arming escalation for a
                    # fresh outage episode.
                    if (
                        tick_failures.dispatch_consecutive >= DISPATCH_OUTAGE_ESCALATION_TICKS
                        and not tick_failures.dispatch_outage
                    ):
                        tick_failures.dispatch_outage = True
                        logger.error(
                            "DISPATCH OUTAGE: tick_dispatch has failed %d "
                            "consecutive ticks; the supervisor is alive but "
                            "not dispatching. Investigate immediately.",
                            tick_failures.dispatch_consecutive,
                        )
                        if notify_callback is not None:
                            notify_callback(
                                "critical",
                                "supervisor dispatch outage: tick_dispatch failed "
                                f"{tick_failures.dispatch_consecutive} consecutive "
                                "ticks (alive but not dispatching)",
                            )
                        if event_callback is not None:
                            event_callback(
                                "supervisor_dispatch_outage",
                                {
                                    "consecutive_failures": tick_failures.dispatch_consecutive,
                                    "total_failures": tick_failures.dispatch_total,
                                    "threshold": DISPATCH_OUTAGE_ESCALATION_TICKS,
                                },
                            )
                else:
                    # A clean dispatch cycle clears the consecutive run and
                    # any active outage flag — the subsystem recovered.
                    if tick_failures.dispatch_outage:
                        logger.info(
                            "dispatch recovered after %d consecutive failures",
                            tick_failures.dispatch_consecutive,
                        )
                    tick_failures.dispatch_consecutive = 0
                    tick_failures.dispatch_outage = False

                # Periodic worktree reclaim (ADR-0034), opt-in through
                # [worktree_reclaim].periodic. Runs AFTER tick_dispatch has
                # reaped the slot map: the dispatcher writes `completed`
                # before its post-dispatch hook runs inside the worktree, so
                # a task whose thread is still alive stays in
                # ``in_flight_slots`` and is kept. Synchronous, and bounded
                # by ``max_per_pass`` removals so a backlog cannot stall the
                # loop; the CLI is the tool for a bulk first reclaim.
                reclaim_now = clk.now()
                if worktree_reclaim_due(
                    settings.worktree_reclaim,
                    last_run_at=last_worktree_reclaim_at,
                    now=reclaim_now,
                    draining=drain_flag["draining"],
                ):
                    # Stamped first, so a pass that raises still waits a
                    # full interval instead of retrying every tick.
                    last_worktree_reclaim_at = reclaim_now
                    try:
                        run_worktree_reclaim(
                            queue_dir=queue_dir,
                            settings=settings.worktree_reclaim,
                            in_flight_task_ids=set(in_flight_slots.keys()),
                            notify_callback=notify_callback,
                            event_callback=event_callback,
                            clones=reclaim_mod.clone_scope(settings),
                        )
                    except Exception:
                        tick_failures.worktree_reclaim_total += 1
                        logger.exception(
                            "worktree reclaim pass failed (total=%d)",
                            tick_failures.worktree_reclaim_total,
                        )

                # Drain-complete check: once every dispatch thread has
                # finished, exit cleanly. Done AFTER tick_dispatch so the
                # reap step inside it gets a final pass at picking up
                # threads that completed during this tick.
                if drain_flag["draining"] and not in_flight_slots:
                    logger.info(
                        "drain complete: in_flight=0; exiting cleanly so a "
                        "fresh supervisor can pick up the queue"
                    )
                    break

                # A stop that arrived during the rest of the tick ends the
                # loop without sleeping.
                if stop_flag["stop"]:
                    break

                wakeup = next_wakeup(actions)
                # Slots that dispatches the pre-dispatch hook turns back
                # free are reused before the next tick (ADR-0042).
                snapshot = sleep_between_ticks(
                    wakeup_at=wakeup,
                    settings=settings,
                    clock=clk,
                    snapshot=snapshot,
                    wake_flag=wake_flag,
                    stopping=functools.partial(_stopping, stop_flag, drain_flag),
                    turn_backs=turn_backs,
                    run_pass=functools.partial(
                        run_refill_pass,
                        queue_dir=queue_dir,
                        settings=settings,
                        clock=clk,
                        in_flight_slots=in_flight_slots,
                        turn_backs=turn_backs,
                        state_path=state_path,
                        spawn_gate=spawn_gate,
                        idle_log=idle_log,
                        parked_tracker=parked_tracker,
                        notify_callback=notify_callback,
                        event_callback=event_callback,
                        lease_table=lease_table,
                    ),
                )
                ticks += 1
        finally:
            # Before the lock goes, let every dispatch thread that has started
            # a worker record its pid, or the next supervisor could neither
            # adopt that worker nor see it, and would dispatch its task again.
            _wait_for_worker_starts(spawn_gate)
            # Agents keep their workers; the next supervisor reloads the leases.
            if agent_api is not None:
                agent_api[1].stop()
            pidfile_mod.clear_pid_file(pid_path)

    return handle


def keep_started_agents(current: Settings, reloaded: Settings) -> Settings:
    """``reloaded`` with the ``[agent_api]`` and ``[[agents]]`` of ``current``, with a
    WARNING when they differ: the lease API and its table keep the agents they started
    with, and dispatch must route to the same ones. A change takes effect at the
    supervisor's next start."""
    if (reloaded.agent_api, reloaded.agents) == (current.agent_api, current.agents):
        return reloaded
    logger.warning(
        "[agent_api] and [[agents]] changes take effect at the supervisor's next start; "
        "until then the supervisor keeps the ones it started with"
    )
    return reloaded.model_copy(update={"agent_api": current.agent_api, "agents": current.agents})


def _apply_sighup_reload(
    *,
    current: Settings,
    config_path: Path | None,
    prior_pending: int,
    pending_count_fn: Callable[[], int],
) -> tuple[Settings, int]:
    """Apply a SIGHUP-triggered reload; return ``(new_settings, new_pending)``.

    On any failure (TOML parse error, a file that is not UTF-8 or cannot
    be read, schema violation; all a :class:`ConfigError`) we log
    an ERROR and return ``(current, prior_pending)`` — the old config
    stays active and the operator sees the failure in the journal. The
    edit the operator made is not in force, so it is an error, not a
    warning. Account files are not checked here: they are re-read every
    tick, and one that does not load disables only its account.
    The orchestrator rescans ``todo/`` on every tick already, so the
    only "rescan" work this function does is recount ``prior_pending``
    so the summary line can report how many new tasks appeared.
    """
    try:
        new_settings = load_settings(config_path)
    except ConfigError as exc:
        # load_settings raises ConfigError for an unreadable or non-UTF-8
        # file too, so nothing here can end the tick loop.
        logger.error("SIGHUP received: reload failed (%s); keeping old config", exc)
        return current, prior_pending

    changes = _diff_settings(current, new_settings)
    new_pending = pending_count_fn()
    delta = max(0, new_pending - prior_pending)
    logger.info(
        "SIGHUP received: reloaded config (%d changes); rescanned queue (%d new tasks)",
        changes,
        delta,
    )
    return new_settings, new_pending
