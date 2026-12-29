"""Bridge between the supervisor's state machine and the runner's dispatcher.

The supervisor's :func:`run_one_tick` decides whether the queue is in a
dispatching state (``DISPATCHING`` / ``SLOWING_DOWN`` / ``IDLE``)
but the original codebase does not wire the supervisor to
:func:`runner.dispatcher.dispatch`. This module fills that gap: each tick
the daemon calls :func:`tick_dispatch`, which:

1. Reaps finished dispatch threads from the in-flight set.
2. Computes how many tasks this tick may start: each account's free
   slots under its own cap, within ``[concurrency]`` when the queue TOML
   sets it.
3. Picks eligible pending tasks (no ``running`` state file, all
   ``depends_on`` IDs are ``completed``), up to that number. A
   ``depends_on`` ID with no ``todo/`` YAML whose state is not completed
   or running can never complete: the task is held as
   ``depends_on_missing`` and parked ``deferred`` with a WARNING until its
   ``depends_on`` is fixed or the missing task is created (ADR-0036). So
   is one that exists but cannot complete while nothing changes: the task
   itself, another task in a dependency cycle with it, or a task stopped
   by its circuit breaker, held as ``depends_on_unmeetable``.
4. For each candidate calls :func:`runner.account_dispatch.choose_account`
   to pick the account to dispatch through (equal-priority across
   accounts, least 5h util wins). Skips the task when no account has
   capacity. Each account's capacity includes the ``target_concurrency``
   of its last throttle decision, so a SLOWING_DOWN account runs at
   most the ramp target the supervisor announced (ADR-0022).
5. Spawns one ``threading.Thread`` per dispatched task that calls
   :func:`runner.dispatcher.dispatch` with the chosen account's
   ``config_dir`` / ``linux_user``. Threads are non-daemon so the
   supervisor process won't exit until in-flight tasks finish.

The supervisor's snapshot is read-only here; we never emit ``DispatchTask``
actions back to the state machine. Throttle decisions stay in the state
machine. The orchestrator returns the updated snapshot (with refreshed
:class:`InFlightRecord` list) so the daemon can persist it.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from claude_task_runner.backends.base import Refusal, RefusalCode
from claude_task_runner.backends.registry import BackendLoadError
from claude_task_runner.backends.routing import (
    SessionRun,
    account_filters,
    all_claude,
    backend_of,
    backend_serving,
    hold_reason,
    is_plain,
)
from claude_task_runner.backends.tiers import resolve_request
from claude_task_runner.once import first_time
from claude_task_runner.queue.schema import DEFAULT_MODEL, RunRecord, Task, TaskHold, TaskState
from claude_task_runner.queue.sidecar import list_open_sidecars
from claude_task_runner.queue.store import (
    QueueIOError,
    QueueSchemaError,
    iter_pending_tasks,
    iter_state_files,
    list_pending_tasks,
    load_state,
    load_task,
    recheck_state,
    state_file_path,
    state_path_for,
    try_state_write_lock,
    write_state_atomic,
)
from claude_task_runner.runner import account_dispatch as account_dispatch_mod
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import effort_levels as effort_levels_mod
from claude_task_runner.runner import holds as holds_mod
from claude_task_runner.runner import lease_dispatch as lease_dispatch_mod
from claude_task_runner.runner import readiness as readiness_mod
from claude_task_runner.runner.block_list import blocked_task_ids
from claude_task_runner.runner.in_flight import DispatchSlot, to_in_flight_records
from claude_task_runner.runner.preamble import resume_preamble, worker_preamble
from claude_task_runner.runner.session import SessionLookupError, plan_next_spawn
from claude_task_runner.runner.spawn_gate import SpawnGate, StopRequested
from claude_task_runner.runner.turn_backs import TurnBackLog
from claude_task_runner.supervisor import adoption as adoption_mod
from claude_task_runner.supervisor import reconcile as reconcile_mod
from claude_task_runner.supervisor.reconcile_corrupt import salvage_backend
from claude_task_runner.supervisor.states import InFlightRecord, SupervisorState

if TYPE_CHECKING:
    from claude_task_runner.clock import Clock
    from claude_task_runner.config.schema import ResolvedAccount, Settings
    from claude_task_runner.supervisor.leases import LeaseTable
    from claude_task_runner.supervisor.states import (
        AccountState,
        InFlightRecord,
        SupervisorSnapshot,
    )

logger = logging.getLogger(__name__)

NotifyCallback = Callable[[str, str], None]
EventCallback = Callable[[str, dict[str, Any]], None]
ParkCallback = Callable[[TaskState, str], None]
"""Receives a task just parked with its live worker on record, and the words
that complete "worker pid=N is still running ..." for it."""


_PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}

_NOT_TURNED_BACK = datetime.min.replace(tzinfo=UTC)
"""The third element of :func:`dispatch_sort_key` for a task the hook has not
turned back: the same for all of them, so the task id orders them."""

DispatchSortKey = tuple[int, int, datetime, str]


def dispatch_sort_key(task: Task, state: TaskState | None = None) -> DispatchSortKey:
    """The supervisor's dispatch order, as a sort key (ADR-0042).

    ``(priority rank, turned back, last turned back at, task id)``:

    * the rank is 0 for ``high``, 1 for ``normal``, 2 for ``low`` and 99
      for any unrecognised value, which sinks to the back;
    * within a rank, every task the pre-dispatch hook has not turned back
      since a worker last started for it (``state`` has no
      ``last_turned_back_at``, which includes every task never tried)
      comes before every task it has;
    * the turned-back ones go least recently turned back first, so each
      gets its turn before any goes again;
    * the task id breaks the remaining ties.

    ``state`` is the task's state, ``None`` when it has none. A
    ``last_turned_back_at`` with no offset (a hand edit) is read as UTC,
    since it only orders tasks. Exposed so the CLI's ``queue list
    --order-by-dispatch`` shows the order the supervisor applies.
    """
    rank = _PRIORITY_ORDER.get(task.priority, 99)
    turned = state.last_turned_back_at if state is not None else None
    if turned is None:
        return (rank, 0, _NOT_TURNED_BACK, task.id)
    if turned.utcoffset() is None:
        turned = turned.replace(tzinfo=UTC)
    return (rank, 1, turned, task.id)


def _in_dispatch_order(tasks: list[Task], states: Mapping[str, TaskState | None]) -> None:
    """Sort ``tasks`` in place by :func:`dispatch_sort_key`, each with its
    state from ``states`` (``None`` when absent)."""
    tasks.sort(key=lambda t: dispatch_sort_key(t, states.get(t.id)))


def planned_dispatch_order(
    queue_dir: Path, states: dict[str, TaskState | None] | None = None
) -> list[Task]:
    """Return all pending tasks sorted in the order the supervisor would dispatch.

    Does NOT consult ``depends_on``, in-flight state, or per-tick
    capacity — it shows the ordering of the pending pool, which is
    what the operator usually wants to verify. A task currently in
    ``running`` / ``awaiting_sidecar`` / ``completed`` is still listed
    if its YAML is in ``todo/``; consumers can cross-reference with
    ``queue states`` if they need state-filtered output. Each task's state
    is read for its turn-back mark (:func:`dispatch_sort_key`); one that
    does not load orders the task as never turned back, with a warning.
    ``states``, when given, gets each listed task's state as read (``None``
    for none), so a caller can show the sort key without reading it again.
    """
    tasks: list[Task] = []
    for path in list_pending_tasks(queue_dir):
        try:
            tasks.append(load_task(path))
        except Exception as exc:
            # Deliberate skip-and-warn (not fail-fast): one corrupt task
            # YAML must not blind the operator to the rest of the pending
            # pool. The path is logged so the bad file is locatable.
            logger.warning("skipping unparseable task at %s: %s", path, exc)
    read = {t.id: _state_for_dispatch_order(queue_dir, t.id) for t in tasks}
    _in_dispatch_order(tasks, read)
    if states is not None:
        states.update(read)
    return tasks


def _state_for_dispatch_order(queue_dir: Path, task_id: str) -> TaskState | None:
    """``task_id``'s state for :func:`dispatch_sort_key`: ``None`` when it
    has none or it does not load (logged as a WARNING)."""
    sp = state_file_path(queue_dir, task_id)
    if not sp.exists():
        return None
    try:
        return load_state(sp)
    except Exception as exc:
        logger.warning("ordering task %s as never turned back: state %s: %s", task_id, sp, exc)
        return None


# Task statuses that ARE eligible for (re-)dispatch.
#
# This is an explicit allow-list: every status defined in
# :data:`claude_task_runner.queue.schema.TaskStatus` defaults to
# NOT-eligible, and a status only becomes eligible by being added to
# this set. The previous design was a deny-list ("skip these statuses,
# everything else is eligible"); that pattern silently treated
# `awaiting_sidecar` as eligible because it had not been added to the
# skip set, producing an infinite re-dispatch loop where each agent
# filed a new sidecar request and the orchestrator immediately picked
# the task up again. An allow-list flips the failure mode: a newly
# introduced status is fail-safe (not dispatched) until someone
# deliberately opts it in, which is the right default for a
# concurrency-burning side effect like dispatch.
#
# Currently dispatchable: tasks that have not yet started (`pending`)
# and tasks whose previous attempt failed for a transient reason
# (`failed`; the dispatcher's circuit breaker upgrades repeated
# `failed`s to `failed_circuit_breaker`, which is not in this set).
#
# Explicitly NOT dispatched (and the rationale):
#   - `running`               — already in flight in another thread.
#   - `awaiting_sidecar`      — waiting for an operator response;
#                               re-dispatch would just file another sidecar.
#   - `possibly_hung`         — heartbeat watchdog territory; the runner
#                               diagnoses, not the orchestrator.
#   - `completed`             — done.
#   - `failed_circuit_breaker`— give-up state; operator intervention required.
#   - `weekly_paused`         — throttled; the supervisor's state machine
#                               will lift this when the window opens.
_DISPATCHABLE_STATUSES = frozenset({"pending", "failed"})

# Categories the selector counts a skipped task under (see
# :func:`_skip_category`); they are the names the "no eligible tasks" line
# prints. Every category is one snake_case word, so the line reads as
# ``name count`` pairs and greps cleanly: the task-state or register name
# where one exists (a status that is never dispatched is reported as the
# status itself, ``running``, ``possibly_hung``, ...; ``block_dispatch``;
# ``depends_on``), a snake_case phrase otherwise. ``depends_on`` is a
# dependency that exists and has not completed; ``depends_on_missing`` one
# that cannot complete because no task by that id exists, and
# ``depends_on_unmeetable`` one that exists but cannot complete either: the
# task itself, a dependency cycle, a circuit-broken task (ADR-0036). A
# task held by readiness is ``readiness_`` plus the categories of its unmet
# requirements, sorted and joined by ``+`` (``readiness_missing_file``,
# ``readiness_awaiting_sidecar_response+missing_file``). ``input_hold`` and
# ``review_hold`` are the holds the pre-dispatch hook asked for (ADR-0042).
_SKIP_UNPARSEABLE_TASK = "unparseable_task"
_SKIP_BLOCK_DISPATCH = "block_dispatch"
_SKIP_IN_FLIGHT = "in_flight"
_SKIP_UNPARSEABLE_STATE = "unparseable_state"
_SKIP_UNANSWERED_SIDECAR = "unanswered_sidecar"
_SKIP_DEFERRED_COOLDOWN = "deferred_cooldown"
_SKIP_NEXT_ELIGIBLE_AT_WITHOUT_TIMEZONE = "next_eligible_at_without_timezone"
_SKIP_INVALID_EFFORT = "invalid_effort"
_SKIP_DEPENDS_ON = "depends_on"
_SKIP_DEPENDS_ON_MISSING = "depends_on_missing"
_SKIP_DEPENDS_ON_UNMEETABLE = "depends_on_unmeetable"
_SKIP_READINESS_PREFIX = "readiness_"
_SKIP_LIVE_WORKER = "live_worker"
_SKIP_INPUT_HOLD = "input_hold"
_SKIP_REVIEW_HOLD = "review_hold"
# Finished, not held: left out of the summary's unfinished count.
_COMPLETED = "completed"


def _unfinished_skips(skips: Mapping[str, int]) -> dict[str, int]:
    """``skips`` (category -> count, as :func:`_eligible_candidates` fills it)
    without the ``completed`` count."""
    return {name: n for name, n in skips.items() if name != _COMPLETED}


def _idle_summary(breakdown: Mapping[str, int]) -> str:
    """The log line for a tick whose selector admitted no task.

    ``breakdown`` is :func:`_unfinished_skips` of the selector's counts.
    Categories are listed largest first, ties by name, so the same breakdown
    always prints the same line.
    """
    if not breakdown:
        return "no eligible tasks: no unfinished tasks in todo/"
    parts = ", ".join(
        f"{name} {n}" for name, n in sorted(breakdown.items(), key=lambda item: (-item[1], item[0]))
    )
    return f"no eligible tasks: {sum(breakdown.values())} unfinished held ({parts})"


@dataclass
class IdleDispatchLog:
    """Says in the log why a dispatch tick found nothing to dispatch.

    An idle queue and a stalled supervisor otherwise look the same: both
    leave the log silent. The supervisor keeps one of these for its lifetime
    and passes it to every :func:`tick_dispatch`. When a tick gets as far as
    choosing candidates (some account can dispatch, a slot is free) and the
    selector admits none, one INFO line (:func:`_idle_summary`) breaks the
    unfinished tasks down by what holds them. Later empty ticks log nothing
    until that breakdown changes, so a queue that stays drained costs one
    line, not one per tick. The ``in_flight`` count is printed but is not a
    change on its own: it moves whenever a running task starts or finishes,
    which says nothing new about why the rest are held. The first tick that
    finds candidates after an empty spell logs that it did.
    """

    last_breakdown: dict[str, int] | None = None
    """The unfinished-task breakdown last logged; ``None`` when the last
    tick that chose candidates found some (or none has run yet)."""

    def observe(self, n_eligible: int, skips: Mapping[str, int]) -> None:
        """Record one selector pass: ``n_eligible`` admitted, the rest in ``skips``."""
        if n_eligible > 0:
            if self.last_breakdown is not None:
                logger.info("eligible tasks available again: %d", n_eligible)
                self.last_breakdown = None
            return
        breakdown = _unfinished_skips(skips)
        last = self.last_breakdown
        if last is not None and _without_in_flight(breakdown) == _without_in_flight(last):
            return
        self.last_breakdown = breakdown
        logger.info("%s", _idle_summary(breakdown))


def _without_in_flight(breakdown: Mapping[str, int]) -> dict[str, int]:
    """``breakdown`` without the ``in_flight`` count, for change detection."""
    return {name: n for name, n in breakdown.items() if name != _SKIP_IN_FLIGHT}


def tick_dispatch(
    *,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    snapshot: SupervisorSnapshot,
    in_flight_slots: dict[str, DispatchSlot],
    accounts: list[ResolvedAccount] | None = None,
    claude_executable: str = "claude",
    draining: bool = False,
    notify_callback: NotifyCallback | None = None,
    event_callback: EventCallback | None = None,
    spawn_gate: SpawnGate | None = None,
    idle_log: IdleDispatchLog | None = None,
    parked_tracker: adoption_mod.ParkedWorkerTracker | None = None,
    turn_backs: TurnBackLog | None = None,
    lease_table: LeaseTable | None = None,
) -> SupervisorSnapshot:
    """Reap finished threads and dispatch new tasks up to the target.

    Dispatch-thread lifetime (ADR-0025): when
    ``[supervisor].adopt_workers`` is on, dispatch threads are spawned as
    daemon threads so a fast stop (SIGTERM) can exit the supervisor
    promptly without joining them — the file-backed workers keep running
    as independent OS processes and the next supervisor adopts them.
    When adoption is off, threads are non-daemon so the graceful-drain
    stop can join them, preserving the historical behaviour exactly.
    ``spawn_gate`` goes to each dispatch thread, so the stop still waits
    for a thread that has started its worker but not yet recorded its pid
    (see :mod:`runner.spawn_gate`). Once the stop is asked for, no further
    thread is started. ``lease_table`` goes to each dispatch thread too,
    for a task whose account an agent serves (ADR-0048).

    Mutates ``in_flight_slots`` in place: removes finished threads,
    inserts newly-spawned :class:`DispatchSlot` entries (one per
    dispatched task, with account attribution).

    Returns the snapshot with refreshed
    :attr:`SupervisorSnapshot.in_flight` (the live attributed list)
    so the daemon can persist it without recomputing.

    ``accounts`` (when ``None``) is resolved from ``settings`` on the
    spot, without the accounts whose ``runner-account.toml`` does not
    load; pass it explicitly to share one resolution across multiple
    callers per tick.

    ``draining`` (PR 11): when ``True``, the function reaps finished
    threads and refreshes the in_flight snapshot — but does not
    enumerate candidates or dispatch new work. Used by the daemon's
    graceful-restart path so the supervisor can ride out its
    in-flight tasks before exiting.

    Dispatch gating (PR 9): a tick proceeds to candidate enumeration
    if AT LEAST ONE configured account is dispatchable (see
    :func:`_any_account_dispatchable`). The historical top-level
    ``snapshot.state`` gate was retired because, after PR 8's per-
    account capture, ``snapshot.state`` mirrors only the most-recently
    captured account — so a strict top-level gate alternated between
    "open" and "closed" each tick when one account was throttled and
    another was fine, halving effective dispatch throughput.

    ``idle_log`` is the supervisor's :class:`IdleDispatchLog`. A tick that
    reaches candidate selection reports to it how many tasks the selector
    admitted and what held the rest, and it logs a summary when none were
    admitted. ``None`` skips that report; dispatch is the same either way.

    ``parked_tracker`` is the supervisor's
    :class:`supervisor.adoption.ParkedWorkerTracker`, kept across ticks for
    its retry delays and the parks and recorded runs it queues between
    ticks; ``None`` uses a fresh one. Each parked worker that still runs
    counts against its account (``held``); a parked worker that has exited,
    or was stopped at its duration cap, has its run recorded on a thread
    that holds its task's slot. A task the selector parks this tick counts
    from this tick on. Every park made here, or by a dispatch thread since
    the previous tick, is reported (a ``warning`` notify and a
    ``live_worker_parked`` event).

    ``turn_backs`` is the supervisor's :class:`runner.turn_backs.TurnBackLog`:
    each dispatch started here is noted in it, and a dispatch thread the
    pre-dispatch hook turns back tells it so, which asks the supervisor for
    a refill pass (ADR-0042). ``None`` notes nothing.

    Candidates are dispatched in :func:`dispatch_sort_key` order.
    """
    _reap_finished(
        in_flight_slots,
        queue_dir=queue_dir,
        clock=clock,
        notify_callback=notify_callback,
        event_callback=event_callback,
    )

    # ADR-0025 thread lifetime: daemon when adoption is on (fast stop need
    # not join), non-daemon otherwise (drain joins). ``getattr`` tolerates
    # the lightweight ``SimpleNamespace`` settings stubs some tests pass
    # (which omit ``supervisor``); the real strict ``Settings`` always
    # carries the field, so production reads the operator's value.
    adopt_on = bool(getattr(getattr(settings, "supervisor", None), "adopt_workers", False))

    # A worker parked with no monitor thread (runner.dispatcher
    # .park_live_worker) still runs on an account: count it against that
    # account like a slot, and record its run once it exits.
    tracker = parked_tracker if parked_tracker is not None else adoption_mod.ParkedWorkerTracker()
    parked = tracker.tick(
        queue_dir,
        settings=settings,
        clock=clock,
        prior_in_flight=snapshot.in_flight,
        owned_ids=in_flight_slots.keys(),
    )
    _report_finished_parked(parked.finished, notify_callback, event_callback)
    _report_parks(tracker.drain_parks(), notify_callback, event_callback)
    for job in parked.to_finalize:
        _start_parked_finalize(job, tracker, queue_dir, settings, clock, in_flight_slots, adopt_on)
    held = list(parked.in_flight)

    if draining:
        # Drain mode: skip both the candidate enumeration and
        # choose_account routing. The reap above handled any threads
        # that finished since the last tick; the refresh below
        # surfaces the still-running set into the snapshot so the
        # daemon's persist step records accurate in_flight attribution.
        return _refresh_in_flight(snapshot, in_flight_slots, held)

    broken: dict[str, str] = {}
    if accounts is None:
        # Local import to avoid a circular at module top: loader
        # imports schema; schema is consumed by the rest of the codebase.
        from claude_task_runner.config.loader import resolve_accounts

        # An account that cannot take tasks (a runner-account.toml that does
        # not load, a linux_user that cannot be reached) is left out,
        # so it takes no tasks; the daemon logs it (ADR-0035). Its error
        # goes to choose_account so a decline names it.
        resolution = resolve_accounts(settings)
        accounts = list(resolution.accounts)
        broken = {b.name: b.error for b in resolution.broken}
    accounts_by_name = {a.name: a for a in accounts}

    # Per-account dispatch gate (replaces PR 5's top-level snapshot.state
    # gate). After PR 8's per-account capture, the top-level snapshot.state
    # mirrors whichever account was most recently captured — so a gate
    # that reads it alone alternates between "open" and "closed" each
    # tick, halving effective dispatch throughput in multi-account setups
    # where one account is throttled (e.g. high weekly util) while the
    # other is fine. Instead, gate per-account: if AT LEAST ONE configured
    # account is dispatchable (its AccountState is in _DISPATCHABLE_STATES
    # and it's not operator-paused), let choose_account do the actual
    # per-task routing.
    if not _any_account_dispatchable(snapshot, accounts_by_name):
        return _refresh_in_flight(snapshot, in_flight_slots, held)

    available = account_dispatch_mod.dispatch_headroom(
        accounts,
        [*to_in_flight_records(in_flight_slots), *held],
        _target_concurrency(queue_dir, settings),
    )
    if available == 0:
        return _refresh_in_flight(snapshot, in_flight_slots, held)

    state_ids = _state_task_ids(queue_dir)
    # Opt-in dispatch block-list (ADR-0029): a queue-relative JSONL of
    # `block_dispatch: true` task ids the selector skips outright.
    # ``getattr`` tolerates the SimpleNamespace settings stubs some
    # tests pass; the real strict ``Settings`` always carries the field.
    block_file = getattr(getattr(settings, "dispatch", None), "dispatch_block_file", None)
    skips: Counter[str] = Counter()
    admitted: dict[str, TaskState | None] = {}
    candidates = _eligible_candidates(
        queue_dir,
        in_flight_slots,
        state_ids.completed,
        now=clock.now(),
        block_file=block_file,
        effort_levels=settings.effort_levels,
        servable=_servable_by(settings, queue_dir=queue_dir, now=clock.now(), broken=broken),
        skips=skips,
        on_park=tracker.note_park,
        may_complete_ids=state_ids.may_complete,
        circuit_broken_ids=state_ids.circuit_broken,
        admitted_states=admitted,
    )
    # A task the selector just parked (or a dispatch thread did since the
    # tick began) holds its account's slot from now on, not from next tick.
    newly_parked = tracker.drain_parks()
    _report_parks(newly_parked, notify_callback, event_callback)
    new_records = [
        tracker.record_for(
            state, settings=settings, prior_in_flight=snapshot.in_flight, now=clock.now()
        )
        for state, _why in newly_parked
        if state.task_id not in in_flight_slots
    ]
    if new_records:
        held = sorted([*held, *new_records], key=lambda r: r.task_id)
        available = min(
            available,
            account_dispatch_mod.dispatch_headroom(
                accounts,
                [*to_in_flight_records(in_flight_slots), *held],
                _target_concurrency(queue_dir, settings),
            ),
        )
    if idle_log is not None:
        idle_log.observe(len(candidates), skips)
    if not candidates:
        return _refresh_in_flight(snapshot, in_flight_slots, held)

    _in_dispatch_order(candidates, admitted)

    dispatched = 0
    for task in candidates:
        if dispatched >= available:
            break
        if spawn_gate is not None and spawn_gate.stopping():
            # The stop came while this tick selected (a large queue takes seconds):
            # start nothing more, and leave the rest to the next supervisor.
            logger.info(
                "supervisor is stopping: dispatching nothing more this tick (%d started)",
                dispatched,
            )
            break
        # Build the per-tick view of attributed in-flight tasks so
        # choose_account sees each newly-dispatched slot as it lands.
        choice = _route(
            task,
            queue_dir=queue_dir,
            settings=settings,
            accounts_by_name=accounts_by_name,
            account_states=dict(snapshot.accounts),
            in_flight=[*to_in_flight_records(in_flight_slots), *held],
            broken=broken,
            now=clock.now(),
            read_only=False,
        )
        if choice.account is None:
            logger.info("dispatch skipped task %s: %s", task.id, choice.reason)
            continue
        acct = accounts_by_name[choice.account]
        thread = threading.Thread(
            target=_dispatch_one_safely,
            args=(
                task,
                queue_dir,
                settings,
                clock,
                claude_executable,
                acct.config_dir,
                acct.linux_user,
                choice.account,
            ),
            kwargs={
                "spawn_gate": spawn_gate,
                "on_park": tracker.note_park,
                "on_turned_back": turn_backs.note_turned_back if turn_backs else None,
                "lease_table": lease_table,
            },
            name=f"dispatch-{task.id}",
            # ADR-0025: daemon when adoption is on so a fast stop need not
            # join the worker thread; the file-backed worker survives as
            # its own process and is adopted by the next supervisor. A
            # lease's worker runs on its agent, and the next supervisor
            # follows the lease (ADR-0048), so its thread is a daemon too.
            daemon=adopt_on or settings.agent_of(choice.account) is not None,
        )
        if turn_backs is not None:
            # Noted before the thread starts, so a turn-back it reports
            # always finds its dispatch.
            turn_backs.note_dispatch(task.id, clock.now())
        thread.start()
        in_flight_slots[task.id] = DispatchSlot(
            task_id=task.id,
            account=choice.account,
            started_at=clock.now(),
            thread=thread,
        )
        dispatched += 1
        logger.info(
            "dispatched task %s via account=%s (in_flight=%d, %s)",
            task.id,
            choice.account,
            len(in_flight_slots),
            choice.reason,
        )

    return _refresh_in_flight(snapshot, in_flight_slots, held)


def _route(
    task: Task,
    *,
    queue_dir: Path,
    settings: Settings,
    accounts_by_name: dict[str, ResolvedAccount],
    account_states: dict[str, AccountState],
    in_flight: list[InFlightRecord],
    broken: Mapping[str, str] | None,
    now: datetime,
    read_only: bool,
) -> account_dispatch_mod.DispatchChoice:
    """The account ``task`` would be dispatched through now, honouring
    session affinity and its TTL.

    Resolves the affined account from the task's state YAML so
    choose_account can honour session affinity (ADR-0024): multi-account
    queues must resume a Claude session on the account that created it —
    sessions are namespaced by CLAUDE_CONFIG_DIR. ``session_host_account``
    returns None when the task has no session yet (first attempt) or when
    state load fails (which falls back to a fresh dispatch on whichever
    account choose_account picks).

    Session-affinity TTL (ADR-0024 extension): when affinity blocks the
    dispatch (host account busy / throttled / paused) but the session has
    been idle past the affinity TTL, its resume/cache value is spent — so
    clear it and re-select on any eligible account rather than leaving the
    task stranded on its throttled host. Clearing first (session_id ->
    None) is what makes the cross-account dispatch safe: the next spawn
    starts FRESH instead of trying to resume a session that lives under the
    old account's CLAUDE_CONFIG_DIR. Affinity is still honoured while the
    host has capacity and for sessions younger than the TTL.

    ``read_only`` re-selects without clearing the session or logging, for
    a caller that only wants to know where the task would go
    (:func:`preview_selection`).
    """
    routing_state = _routing_state(queue_dir, task.id)
    session = SessionRun.of(routing_state)
    refused = routing_state.provider_refusals if routing_state is not None else ()
    affined = session.account if session is not None else None
    serves, rank = account_filters(task, settings, session=session, refused=refused)
    choice = account_dispatch_mod.choose_account(
        task=task,
        accounts=accounts_by_name,
        account_states=account_states,
        in_flight=in_flight,
        affined_account=affined,
        broken=broken,
        serves=serves,
        rank=rank,
    )
    if choice.account is None and affined is not None:
        ttl = _affinity_ttl_s(settings)
        if _session_affinity_expired(queue_dir, task.id, now=now, ttl_seconds=ttl):
            if not read_only and not _clear_session_for_fresh_dispatch(queue_dir, task.id):
                return choice
            serves, rank = account_filters(task, settings, refused=refused)
            choice = account_dispatch_mod.choose_account(
                task=task,
                accounts=accounts_by_name,
                account_states=account_states,
                in_flight=in_flight,
                affined_account=None,
                broken=broken,
                serves=serves,
                rank=rank,
            )
            if choice.account is not None and not read_only:
                logger.info(
                    "task %s: session affinity expired (idle > %.0fs on "
                    "host %r); cleared session, dispatching fresh via "
                    "account=%s",
                    task.id,
                    ttl,
                    affined,
                    choice.account,
                )
    return choice


def _affinity_ttl_s(settings: Settings) -> float:
    """``[dispatch].affinity_ttl_seconds``. ``getattr`` tolerates the
    SimpleNamespace settings stubs some tests pass."""
    return float(getattr(getattr(settings, "dispatch", None), "affinity_ttl_seconds", 5400.0))


def _refresh_in_flight(
    snapshot: SupervisorSnapshot,
    in_flight_slots: dict[str, DispatchSlot],
    held: Sequence[InFlightRecord] = (),
) -> SupervisorSnapshot:
    """Return ``snapshot`` with ``in_flight`` rebuilt from ``in_flight_slots``
    and ``held``, the parked live workers' records
    (:class:`supervisor.adoption.ParkedWorkerTracker`), sorted by task id.

    Also keeps the legacy ``in_flight_task_ids`` field in sync so v2
    consumers still see the task-id list. The two fields are
    redundant by design (see :class:`SupervisorSnapshot` docstring).
    """
    records = sorted([*to_in_flight_records(in_flight_slots), *held], key=lambda r: r.task_id)
    return snapshot.model_copy(
        update={
            "in_flight": records,
            "in_flight_task_ids": [r.task_id for r in records],
        }
    )


def _report_finished_parked(
    finished: Sequence[adoption_mod.ExitedWorkerResult],
    notify_callback: NotifyCallback | None,
    event_callback: EventCallback | None,
) -> None:
    """Report each parked worker whose run was recorded this tick, as the
    daemon reports a worker that exited during a restart."""
    for ex in finished:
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


def _report_parks(
    parks: Sequence[tuple[TaskState, str]],
    notify_callback: NotifyCallback | None,
    event_callback: EventCallback | None,
) -> None:
    """Report each live-worker park, as the daemon reports one at startup."""
    for state, why in parks:
        assert state.pid is not None  # a park records its worker
        reconcile_mod.report_park(
            reconcile_mod.ParkedWorker(state.task_id, state.pid, state.log_path, why),
            notify_callback,
            event_callback,
        )


def _start_parked_finalize(
    job: adoption_mod.ParkedFinalize,
    tracker: adoption_mod.ParkedWorkerTracker,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    in_flight_slots: dict[str, DispatchSlot],
    daemon: bool,
) -> None:
    """Record a parked worker's run on a thread that holds its task's slot,
    as a dispatch thread holds it through its post-dispatch hook."""
    thread = threading.Thread(
        target=tracker.finalize,
        args=(job, queue_dir),
        kwargs={"settings": settings, "clock": clock},
        name=f"record-parked-{job.state.task_id}",
        daemon=daemon,
    )
    thread.start()
    in_flight_slots[job.state.task_id] = DispatchSlot(
        task_id=job.state.task_id,
        account=job.account or adoption_mod.UNATTRIBUTED_ACCOUNT,
        started_at=clock.now(),
        thread=thread,
    )


def _any_account_dispatchable(
    snapshot: SupervisorSnapshot,
    accounts_by_name: dict[str, ResolvedAccount],
) -> bool:
    """Return True iff at least one configured account would let a task land.

    "Would let a task land" means the account's :class:`AccountState`:
      * exists in ``snapshot.accounts`` (so the daemon has captured it),
      * is in :data:`account_dispatch._DISPATCHABLE_STATES`
        (DISPATCHING / SLOWING_DOWN / IDLE), AND
      * is not operator-paused via ``account pause``.

    Cold start: every account is seeded NO_READING, which is not in the
    dispatchable set, so this returns False until a clean reading has
    classified at least one account. A single-account queue reads its
    account earlier in the same tick, so it dispatches on its first tick.

    Note: this gate intentionally does NOT check per-account capacity
    (max_concurrency); that's :func:`account_dispatch.choose_account`'s
    job and applies per-task. The gate's job is to short-circuit when
    NOTHING can dispatch this tick so we don't pay the candidate
    enumeration cost.
    """
    if not snapshot.accounts:
        return False
    for name in accounts_by_name:
        state = snapshot.accounts.get(name)
        if state is None:
            continue
        if state.paused:
            continue
        if state.state in _account_dispatch_mod_states():
            return True
    return False


def _account_dispatch_mod_states() -> frozenset[SupervisorState]:
    """Lazy import of ``account_dispatch._DISPATCHABLE_STATES`` to avoid
    a module-load circular and keep the source of truth in one place."""
    return account_dispatch_mod._DISPATCHABLE_STATES


def _reap_finished(
    in_flight_slots: dict[str, DispatchSlot],
    *,
    queue_dir: Path | None = None,
    clock: Clock | None = None,
    notify_callback: NotifyCallback | None = None,
    event_callback: EventCallback | None = None,
) -> None:
    """Reap dispatch threads that have exited; refuse to free leaked subprocesses.

    Defence-in-depth post-kill sanity check (Bug 5 of the 2026-06
    zombie-consolidated PR): for every slot whose dispatch thread has
    exited, we look up the subprocess pid in the just-written run record
    and ask :func:`dispatcher.probe_worker` whether it is still that run's
    worker (a pid another process was given since does not hold the slot).
    If the pid is still alive — the
    dispatcher's SIGTERM→SIGKILL escalation failed (typically a kernel
    D-state) — we log loudly, fire a one-shot operator notification,
    and DO NOT delete the slot. Holding the slot prevents the queue
    from re-dispatching to the leaked subprocess's account-slot until
    operator intervention. Re-checks on subsequent ticks remain silent
    until the pid eventually disappears, at which point the slot frees
    normally.

    ``queue_dir`` is required for the leak check; tests that call this
    helper without it (legacy positional call sites, simple finished-
    thread reaps) fall back to the historical behaviour (free the
    slot unconditionally). ``clock`` is required to stamp
    ``subprocess_leak_notified_at`` on first detection — also optional
    so existing call sites stay compiling.
    """
    finished = [tid for tid, slot in in_flight_slots.items() if not slot.thread.is_alive()]
    for tid in finished:
        slot = in_flight_slots[tid]
        with contextlib.suppress(Exception):
            slot.thread.join(timeout=0.1)

        run = _recorded_subprocess_run(queue_dir, tid) if queue_dir is not None else None
        leak_pid = run.pid if run is not None else None
        if (
            leak_pid is not None
            and run is not None
            # No log_path: the run's worker may have been pipe-backed, and a
            # leak is held on the start-time check alone, erring toward held.
            and dispatcher_mod.probe_worker(leak_pid, log_path=None, started_at=run.started_at)
            is dispatcher_mod.WorkerProbe.ALIVE
        ):
            if slot.subprocess_leak_notified_at is None:
                logger.error(
                    "SUBPROCESS_LEAK_DETECTED: task %s dispatch thread exited but "
                    "subprocess pid=%s is still alive; refusing to free the "
                    "in-flight slot until the kernel releases it (operator "
                    "intervention may be required: SIGKILL the pid manually)",
                    tid,
                    leak_pid,
                )
                if notify_callback is not None:
                    notify_callback(
                        "critical",
                        f"subprocess leak: task {tid} dispatch thread exited but "
                        f"pid={leak_pid} is still alive; in-flight slot held until "
                        f"the kernel releases it",
                    )
                if event_callback is not None:
                    event_callback(
                        "subprocess_leak_detected",
                        {"task_id": tid, "pid": leak_pid},
                    )
                if clock is not None:
                    slot.subprocess_leak_notified_at = clock.now()
            # Leave the slot in place; do NOT delete.
            continue

        del in_flight_slots[tid]
        logger.info("reaped finished dispatch thread for task %s", tid)


def _recorded_subprocess_run(queue_dir: Path, task_id: str) -> RunRecord | None:
    """Return the most recent run record for ``task_id`` when it has a pid, or ``None``.

    Reads the task's state YAML and returns ``runs[-1]``, whose ``pid`` is
    the OS pid of the subprocess most recently spawned for this task and
    whose ``started_at`` dates it. Used by the post-tick reap's
    subprocess-leak detection. Returns ``None`` when:

    * the state file is missing or unparseable (defensive — a missing
      state YAML means we have nothing to check)
    * the task is ``deferred`` (ADR-0029): a pre-dispatch hook exit-1
      deferral spawns NO subprocess and, unlike every other outcome,
      does NOT append a RunRecord (ADR-0026). So ``runs[-1]`` is a
      STALE record from an earlier *real* dispatch whose subprocess has
      long exited — and whose OS pid may since be RECYCLED by an
      unrelated process (or owned by another user, which
      :func:`dispatcher._pid_alive` reports alive on ``EPERM``).
      Reading that pid made :func:`_reap_finished` mistake the recycled
      pid for a live leaked subprocess and hold the in-flight slot
      forever, starving low-concurrency accounts (``work`` at
      ``max_concurrency=1`` sat at 0% dispatch for days). The deferring
      dispatch had no subprocess to leak, so there is nothing to guard.
    * the task has no recorded runs (first dispatch hasn't finalized
      yet)
    * the most recent run record predates the ``pid`` field (legacy
      run records carry ``pid=None`` by the schema default)
    * the run was a pre-dispatch hook failure (no subprocess ever
      spawned — that path DOES append a RunRecord, but with
      ``pid=None``, so this returns ``None`` for it too)
    """
    sp = state_path_for(queue_dir, task_id)
    if not sp.exists():
        return None
    try:
        state = load_state(sp)
    except Exception as exc:
        logger.debug(
            "subprocess-leak check: %s state load failed (%s); skipping probe",
            task_id,
            exc,
        )
        return None
    # A deferral parks the task in `deferred` without spawning a worker
    # or appending a run (ADR-0026), so `runs[-1]` here belongs to an
    # earlier dispatch, not the just-finished one. Probing its
    # (possibly recycled) pid would wrongly hold the slot (ADR-0029).
    if state.status == "deferred":
        return None
    if not state.runs or state.runs[-1].pid is None:
        return None
    return state.runs[-1]


def _target_concurrency(queue_dir: Path, settings: Settings) -> int | None:
    """The explicit queue-wide cap on in-flight tasks in force, or ``None``.

    ``[concurrency].initial_concurrency``, when set, until at least one
    task has completed in this queue; otherwise
    ``[concurrency].max_concurrency``. ``None`` when the key that applies
    is left out: then each account's own ``max_concurrency`` is the only
    limit (:func:`account_dispatch.dispatch_headroom`, ADR-0035).

    Throttling is not applied here. Each account's own cap, including
    its SLOWING_DOWN ramp target, is enforced per task by
    :func:`account_dispatch.choose_account`. This used to halve the
    ceiling whenever the top-level state was SLOWING_DOWN, which ignored
    the ramp the supervisor announced and, with several accounts,
    depended on which account had been captured last.
    """
    initial = settings.concurrency.initial_concurrency
    if initial is not None and not _has_any_completed(queue_dir):
        return max(1, initial)
    configured = settings.concurrency.max_concurrency
    return None if configured is None else max(1, configured)


def _has_any_completed(queue_dir: Path) -> bool:
    for sp in iter_state_files(queue_dir):
        try:
            state = load_state(sp)
        except Exception as exc:
            logger.warning("skipping unparseable state %s: %s", sp, exc)
            continue
        if state.status == "completed":
            return True
    return False


_WORKER_STATUSES = frozenset({"running", "possibly_hung"})
"""Statuses whose task a worker may still be running, and so may complete
whether or not its YAML is still in ``todo/``."""


class _StateIds(NamedTuple):
    """Task ids read from the state directory, in one pass over it."""

    completed: set[str]
    """Ids whose state file parses and says ``completed``."""
    may_complete: set[str]
    """Ids not completed whose task may still complete without a ``todo/``
    YAML: a worker may be running it (``running``, ``possibly_hung``), or
    its state file does not parse, so nothing can be told from it. A task
    in any other status runs again only from its ``todo/`` YAML."""
    circuit_broken: set[str]
    """Ids whose state is ``failed_circuit_breaker``: the runner does not
    dispatch them again until an operator sets the state back to
    ``pending`` by hand; ``queue force-dispatch`` refuses the status."""


def _state_task_ids(queue_dir: Path) -> _StateIds:
    """The completed task ids, those that may yet complete and the
    circuit-broken ones, in the one pass over the state files that the
    selector needs for ``completed`` anyway."""
    completed: set[str] = set()
    may_complete: set[str] = set()
    circuit_broken: set[str] = set()
    for sp in iter_state_files(queue_dir):
        try:
            state = load_state(sp)
        except Exception as exc:
            logger.warning("skipping unparseable state %s: %s", sp, exc)
            may_complete.add(sp.stem)
            continue
        if state.status == "completed":
            completed.add(state.task_id)
        elif state.status in _WORKER_STATUSES:
            may_complete.add(state.task_id)
        elif state.status == "failed_circuit_breaker":
            circuit_broken.add(state.task_id)
    return _StateIds(completed=completed, may_complete=may_complete, circuit_broken=circuit_broken)


def _affined_account_for_task(queue_dir: Path, task_id: str) -> str | None:
    """Resolve the host account for ``task_id``'s current session.

    Returns ``None`` when there is no state file, the state cannot be
    parsed, the task has no ``session_id``, or no account can be
    derived (legacy state with empty ``runs``). The dispatcher treats
    ``None`` as "no affinity constraint" — the next attempt starts
    fresh on whichever account ``choose_account`` picks.
    """
    sp = state_file_path(queue_dir, task_id)
    if not sp.exists():
        return None
    try:
        state = load_state(sp)
    except Exception:
        return None
    return state.session_host_account()


def _routing_state(queue_dir: Path, task_id: str) -> TaskState | None:
    """``task_id``'s state as routing reads it: the session it resumes
    (:meth:`SessionRun.of`) and what providers refused of it; ``None`` when it has no
    state file or the file does not load, on the same terms as
    :func:`_affined_account_for_task`."""
    sp = state_file_path(queue_dir, task_id)
    if not sp.exists():
        return None
    try:
        return load_state(sp)
    except Exception:
        return None


def _session_affinity_expired(
    queue_dir: Path,
    task_id: str,
    *,
    now: datetime,
    ttl_seconds: float,
) -> bool:
    """True iff ``task_id`` has a session idle longer than ``ttl_seconds``.

    Idleness is measured from the most recent of ``last_finished_at`` /
    ``last_heartbeat_at`` / ``last_started_at``. Returns ``False`` when
    the task has no state file, the state cannot be parsed, the task has
    no ``session_id`` (nothing to expire), or no timestamp is available.
    A non-positive ``ttl_seconds`` never expires (guards against a
    misconfigured zero disabling affinity for every task).
    """
    if ttl_seconds <= 0:
        return False
    sp = state_file_path(queue_dir, task_id)
    if not sp.exists():
        return False
    try:
        state = load_state(sp)
    except Exception:
        return False
    if state.session_id is None:
        return False
    last = state.last_finished_at or state.last_heartbeat_at or state.last_started_at
    if last is None:
        return False
    return (now - last).total_seconds() > ttl_seconds


def _clear_session_for_fresh_dispatch(queue_dir: Path, task_id: str) -> bool:
    """Clear a task's session so its next dispatch starts fresh anywhere.

    The automatic, time-gated form of ``queue restart-fresh``: drops
    ``session_id`` / ``session_account`` / ``resume_attempts`` so the
    dispatcher spawns a new session (no ``--resume``) on whichever
    account ``choose_account`` picks. The read and the write run under the
    state file's lock (:func:`queue.store.state_write_lock`).

    Returns whether the session was cleared. A lock not had (logged at
    WARNING), or a read or write that fails, leaves the affinity intact, and
    the caller keeps the task blocked this tick rather than dispatch it on
    another account with the session still on record; the next tick tries
    again.
    """
    sp = state_path_for(queue_dir, task_id)
    with try_state_write_lock(sp) as exc:
        if exc is not None:
            logger.warning(
                "task %s: could not lock its state (%s); its expired session is cleared "
                "on a later tick",
                task_id,
                exc,
            )
            return False
        try:
            state = load_state(sp)
            write_state_atomic(state.without_session(), sp)
        except Exception as write_exc:
            logger.warning(
                "task %s: could not clear its expired session (%s); it stays on its "
                "session's account",
                task_id,
                write_exc,
            )
            return False
    return True


_UnchangedWrite = Literal["written", "changed", "lock_failed"]


def _write_if_unchanged(
    queue_dir: Path,
    task_id: str,
    seen: TaskState | None,
    new: TaskState,
    what: str,
    *,
    seen_unreadable: bool = False,
) -> tuple[_UnchangedWrite, TaskState | None]:
    """Write ``new``, decided from ``seen``, while the task's state is still
    ``seen``, and return what happened with the state now on disk.

    The read and the write run under the state file's lock
    (:func:`queue.store.state_write_lock`), so no other writer's write lands
    between them. ``"changed"``: another writer wrote since ``seen`` was read
    (or the state no longer loads), and its state is left as it is, with an
    INFO line. With ``seen_unreadable`` the decision came from a file that did
    not load, and the state is unchanged while it still does not.
    ``"lock_failed"``: the lock could not be had, nothing is
    written, and a WARNING names ``what``. These are the selector's
    bookkeeping writes, which the next tick makes again. An error from the
    write itself propagates.
    """
    sp = state_path_for(queue_dir, task_id)
    with try_state_write_lock(sp) as exc:
        if exc is not None:
            logger.warning(
                "task %s: could not lock its state (%s); %s is not written this tick",
                task_id,
                exc,
                what,
            )
            return "lock_failed", seen
        recheck = recheck_state(sp, seen)
        if recheck.error is not None:
            if seen_unreadable:
                write_state_atomic(new, sp)
                return "written", new
            logger.info(
                "task %s: its state no longer loads (%s); %s is not written",
                task_id,
                recheck.error,
                what,
            )
            return "changed", None
        if seen_unreadable or not recheck.same:
            logger.info(
                "task %s: its state changed since it was read; %s is not written, and "
                "the state is left as it is now",
                task_id,
                what,
            )
            return "changed", recheck.current
        write_state_atomic(new, sp)
        return "written", new


def _is_parked_with(state: TaskState | None, reason: str) -> bool:
    """True iff ``state`` is already parked as ``deferred`` with exactly ``reason``."""
    return state is not None and state.status == "deferred" and state.deferred_reason == reason


def _park_deferred(
    queue_dir: Path,
    task_id: str,
    state: TaskState | None,
    reason: str,
    *,
    seen_unreadable: bool = False,
) -> None:
    """Park a task a selector gate is holding as ``deferred`` + ``reason``.

    Used by the selector's gates: the readiness gate (ADR-0030), the
    effort gate (ADR-0010), and the missing- and unmeetable-dependency
    gates (ADR-0036). Each writes its own reason prefix, see
    :func:`readiness.hold_reason`, :func:`effort_levels.hold_reason`,
    :func:`_missing_dependency_reason` and
    :func:`_unmeetable_dependency_reason`.

    Makes a hold VISIBLE. Without this a gate is silent: the selector
    skips the task on every tick with only a debug log, so ``queue states``
    still shows it ``pending`` and an operator investigating "why has this
    never run?" has nothing to read, and has to park the task by hand to
    leave any trace.

    Deliberately writes NO ``next_eligible_at``. A cooldown would break the
    ADR-0030 promise that a held task dispatches the first tick after its
    element appears: the `deferred` branch in :func:`_skip_category`
    falls straight through when ``next_eligible_at`` is unset, so the gates
    themselves stay the only thing holding the task and re-admission is
    immediate.

    Writes only on TRANSITION (when the persisted status/reason differ, see
    :func:`_is_parked_with`), so a queue holding hundreds of blocked tasks
    costs one write each — not one per task per tick. ``attempts`` /
    ``runs`` are untouched: a hold is not an attempt and must never feed the
    circuit breaker.

    A ``deferred`` state reaches a gate only once its own reason no longer
    holds it: ``next_eligible_at`` has passed or was never set (a reason
    written by hand without one is only a label). Its reason is then
    replaced, so the one it had is logged at INFO rather than lost.

    Written only while the state on disk is still ``state``, or, with
    ``seen_unreadable``, still does not load (:func:`_write_if_unchanged`):
    another writer's change made meanwhile stands, as does a lock that
    cannot be had, and the next tick decides again.
    """
    if _is_parked_with(state, reason):
        return  # already parked with this exact reason — no rewrite, no churn
    if state is not None and state.status == "deferred" and state.deferred_reason:
        logger.info(
            "task %s: parked: %s (replaces deferred_reason: %s)",
            task_id,
            reason,
            state.deferred_reason,
        )
    base = state if state is not None else TaskState(task_id=task_id)
    new_state = base.model_copy(
        update={
            "status": "deferred",
            "deferred_reason": reason,
            "next_eligible_at": None,
            "hold": None,
        }
    )
    sp = state_path_for(queue_dir, task_id)
    try:
        sp.parent.mkdir(parents=True, exist_ok=True)
        _write_if_unchanged(
            queue_dir, task_id, state, new_state, "its park", seen_unreadable=seen_unreadable
        )
    except Exception as exc:
        # Best-effort bookkeeping: the task is already being skipped by the
        # caller, so a failed write costs visibility, never correctness.
        logger.warning("could not park task %s as deferred (%s): %s", task_id, reason, exc)


def _unpark(
    queue_dir: Path,
    task_id: str,
    state: TaskState | None,
    owns: Callable[[str | None], bool],
) -> TaskState | None:
    """Un-park a task whose hold (and only one ``owns`` recognises) has cleared.

    Restores ``pending`` and clears the reason so the state stops claiming a
    block that no longer exists. Scoped by ``owns``, a gate's
    ``is_hold_reason``: an operator's manual park, the pre-dispatch hook's
    exit-1 deferral and the other gates' holds carry different reasons and
    are left exactly as they are — self-healing must never quietly undo a
    human's decision to hold a task.

    Written only while the state on disk is still ``state``
    (:func:`_write_if_unchanged`). Returns the state on disk, which the
    rest of the selector sees and a later gate's park is checked against:
    the un-parked one when it was written; ``state`` when there was nothing
    to clear, or the lock could not be had or the write failed (the task is
    admitted either way, as un-parking is bookkeeping, and the next tick
    un-parks it); and when another writer changed it meanwhile, that
    writer's state, which stands (``None`` when the file is gone or does
    not load).
    """
    if state is None or state.status != "deferred" or not owns(state.deferred_reason):
        return state
    new_state = state.model_copy(
        update={"status": "pending", "deferred_reason": None, "next_eligible_at": None}
    )
    try:
        outcome, current = _write_if_unchanged(queue_dir, task_id, state, new_state, "its un-park")
    except Exception as exc:
        logger.warning("could not un-park task %s: %s", task_id, exc)
        return state
    if outcome == "written":
        logger.info("task %s: un-parked, its hold has cleared: %s", task_id, state.deferred_reason)
    return current


def _servable_by(
    settings: Settings,
    *,
    queue_dir: Path,
    now: datetime,
    broken: Collection[str] = (),
) -> Callable[[Task], str | None] | None:
    """The selector's check that some account may take a task, as the ``deferred_reason``
    to park it with (:func:`backends.routing.hold_reason`).

    On a queue whose accounts all use ``claude``, a task that asks for one model and may
    go to ``anthropic`` (:func:`backends.routing.is_plain`) is checked against
    ``[effort_levels]`` alone, as before tiers.

    A session's host account counts while its affinity has not expired, as in routing
    (:func:`_route`); ``broken`` are the accounts that take no tasks.
    """
    ttl = _affinity_ttl_s(settings)
    claude_only = all_claude(settings)

    def reason(task: Task) -> str | None:
        if claude_only and is_plain(task, settings):
            request = resolve_request(task, settings)
            assert not isinstance(request, Refusal) and request.exact is not None
            exact = request.exact
            return _pair_hold_reason(exact.model, exact.effort, settings.effort_levels)
        routing_state = _routing_state(queue_dir, task.id)
        session = SessionRun.of(routing_state)
        if session is not None and _session_affinity_expired(
            queue_dir, task.id, now=now, ttl_seconds=ttl
        ):
            session = None
        return hold_reason(
            task,
            settings,
            broken=broken,
            affined=session.account if session is not None else None,
            session=session,
            refused=routing_state.provider_refusals if routing_state is not None else (),
        )

    return reason


def _pair_hold_reason(model: str, effort: str, effort_levels: dict[str, list[str]]) -> str | None:
    """The ``deferred_reason`` to park a task with whose (model, effort) pair
    ``[effort_levels]`` rejects, or ``None`` if it accepts the pair.

    See ADR-0010. The task schema cannot check ``(model, effort)`` because
    the accepted sets live in the merged settings, so the selector and the
    dispatch backstop check it here, against the settings the supervisor
    is running with.
    """
    try:
        effort_levels_mod.validate_effort(model, effort, effort_levels)
    except effort_levels_mod.UnknownEffortLevel as exc:
        return effort_levels_mod.hold_reason(exc)
    return None


def _effort_hold_reason(task: Task, effort_levels: dict[str, list[str]]) -> str | None:
    """:func:`_pair_hold_reason` for a selector given ``[effort_levels]`` and no settings:
    the task's own model, or :data:`queue.schema.DEFAULT_MODEL`. A task that asks for a
    tier is checked by its rows (:func:`backends.routing.hold_reason`), not here."""
    if task.tier is not None and not task.pin_model:
        return None
    return _pair_hold_reason(task.model or DEFAULT_MODEL, task.effort, effort_levels)


_MISSING_DEPENDENCY_PREFIX = "missing dependency: "
"""Prefix of the ``deferred_reason`` the selector writes when it parks a task
whose ``depends_on`` names a task that cannot complete (ADR-0036). Only a
hold with this prefix is cleared once the dependency exists or leaves
``depends_on``; an operator's park, a hook deferral and the other gates'
holds are not."""


def _missing_dependencies(task: Task, known_ids: Collection[str]) -> list[str]:
    """The ids in ``task.depends_on`` that are not in ``known_ids``, each
    once, in the order ``depends_on`` lists them. Such a dependency can
    never complete, so waiting for it would hold the task forever."""
    return list(dict.fromkeys(d for d in task.depends_on if d not in known_ids))


def _missing_dependency_reason(missing: Sequence[str]) -> str:
    """The ``deferred_reason`` to park a task with whose ``depends_on``
    names the ``missing`` ids."""
    tail = (
        "which has no task file in todo/ and is not completed or running"
        if len(missing) == 1
        else "which have no task file in todo/ and are not completed or running"
    )
    return f"{_MISSING_DEPENDENCY_PREFIX}depends_on names {', '.join(missing)}, {tail}"


def _is_missing_dependency_reason(reason: str | None) -> bool:
    """True iff ``reason`` is a ``deferred_reason`` :func:`_missing_dependency_reason` wrote."""
    return reason is not None and reason.startswith(_MISSING_DEPENDENCY_PREFIX)


UnmeetableCause = Literal["self", "cycle", "failed_circuit_breaker"]


_CYCLE_TASKS_NAMED = 3
"""How many of a cycle's tasks a reason names before it says how many more,
so that a reason stays short however long the cycle."""


class UnmeetableDependency(NamedTuple):
    """A ``depends_on`` id that exists but cannot complete while nothing
    changes (ADR-0036): the task itself (``self``), another task in a
    dependency cycle with it (``cycle``), or a task stopped by its circuit
    breaker (``failed_circuit_breaker``)."""

    id: str
    cause: UnmeetableCause
    cycle: tuple[str, ...] = ()
    """For ``cycle``, every task in the cycle, sorted; empty otherwise.
    Every member's dependencies share the one tuple."""

    def describe(self) -> str:
        """The id and its cause, as the hold's reason and ``queue holds`` print
        it: a cycle by its first :data:`_CYCLE_TASKS_NAMED` tasks."""
        if self.cause == "self":
            return f"{self.id} (the task itself)"
        if self.cause == "cycle":
            named = ", ".join(self.cycle[:_CYCLE_TASKS_NAMED])
            more = len(self.cycle) - _CYCLE_TASKS_NAMED
            if more > 0:
                named += f" and {more} more"
            return f"{self.id} (in a dependency cycle among {named})"
        return f"{self.id} (failed_circuit_breaker)"


_UNMEETABLE_DEPENDENCY_PREFIX = "unmeetable dependency: "
"""Prefix of the ``deferred_reason`` the selector writes when it parks a task
whose ``depends_on`` names a task that exists but cannot complete (ADR-0036).
Only a hold with this prefix is cleared once that changes."""


@dataclass(frozen=True)
class _DependencyView:
    """What the dependency gates know of the queue, built once per selector
    pass from what it already read."""

    known: set[str]
    """Ids of the tasks that exist (see :func:`_skip_category`)."""
    circuit_broken: Collection[str]
    """Ids whose state is ``failed_circuit_breaker``."""
    cycles: dict[str, _Cycle]
    """For each task in a dependency cycle, the cycle (:func:`_dependency_cycles`)."""


class _Cycle(NamedTuple):
    """One dependency cycle, shared by all its tasks."""

    members: tuple[str, ...]
    """Its tasks, sorted."""
    ids: frozenset[str]
    """The same tasks, to test membership in constant time."""


def _dependency_cycles(tasks: Sequence[Task], may_finish: Collection[str]) -> dict[str, _Cycle]:
    """For each task in a dependency cycle, the cycle, one object per cycle.

    ``may_finish`` are the tasks that have completed or may complete
    whatever they depend on: completed ones, and ones a worker may be
    running. The graph has an edge from each of ``tasks`` not in it to each
    such task its ``depends_on`` names; a task in ``may_finish`` ends every
    path through it, since a cycle through it may yet be met. A cycle is a
    strongly connected component of two or more tasks, or one task that
    depends on itself. Tarjan's algorithm finds them all in one pass,
    linear in tasks plus dependencies, run iteratively so that a long chain
    of tasks cannot exhaust the recursion limit.
    """
    graph: dict[str, list[str]] = {
        t.id: list(dict.fromkeys(t.depends_on)) for t in tasks if t.id not in may_finish
    }
    for node, deps in graph.items():
        graph[node] = [d for d in deps if d in graph]
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: dict[str, _Cycle] = {}
    for root in graph:
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work = [(root, 0)]
        while work:
            node, pos = work[-1]
            deps = graph[node]
            if pos < len(deps):
                work[-1] = (node, pos + 1)
                dep = deps[pos]
                if dep not in index:
                    index[dep] = low[dep] = len(index)
                    stack.append(dep)
                    on_stack.add(dep)
                    work.append((dep, 0))
                elif dep in on_stack:
                    low[node] = min(low[node], index[dep])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] != index[node]:
                continue
            members: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                members.append(member)
                if member == node:
                    break
            if len(members) > 1 or node in deps:
                cycle = _Cycle(tuple(sorted(members)), frozenset(members))
                for member in members:
                    cycles[member] = cycle
    return cycles


def _unmeetable_dependencies(task: Task, view: _DependencyView) -> list[UnmeetableDependency]:
    """The ids in ``task.depends_on`` that exist but cannot complete, each
    once, in the order ``depends_on`` lists them."""
    cycle = view.cycles.get(task.id)
    out: list[UnmeetableDependency] = []
    for dep in dict.fromkeys(task.depends_on):
        if dep == task.id:
            out.append(UnmeetableDependency(dep, "self"))
        elif cycle is not None and dep in cycle.ids:
            out.append(UnmeetableDependency(dep, "cycle", cycle.members))
        elif dep in view.circuit_broken:
            out.append(UnmeetableDependency(dep, "failed_circuit_breaker"))
    return out


def _unmeetable_dependency_reason(unmeetable: Sequence[UnmeetableDependency]) -> str:
    """The ``deferred_reason`` to park a task with whose ``depends_on``
    names the ``unmeetable`` dependencies."""
    names = "; ".join(u.describe() for u in unmeetable)
    return f"{_UNMEETABLE_DEPENDENCY_PREFIX}depends_on names {names}"


_UNMEETABLE_FIXES: dict[UnmeetableCause, str] = {
    "self": "drop the task's own id from its depends_on",
    "cycle": "remove one depends_on entry along the cycle",
    "failed_circuit_breaker": (
        "drop the dependency, or set status: pending in the stopped task's state file, "
        ".claude_task_runner/state/<id>.yaml, once the cause of its failures is fixed "
        "(no queue command resets a circuit breaker)"
    ),
}
"""What the WARNING tells the operator to do, per cause."""


def _unmeetable_fix_hint(unmeetable: Sequence[UnmeetableDependency]) -> str:
    """The fixes for the causes in ``unmeetable``, each once, in cause order."""
    causes = {u.cause for u in unmeetable}
    return "; or ".join(fix for cause, fix in _UNMEETABLE_FIXES.items() if cause in causes)


def _is_unmeetable_dependency_reason(reason: str | None) -> bool:
    """True iff ``reason`` is a ``deferred_reason`` :func:`_unmeetable_dependency_reason` wrote."""
    return reason is not None and reason.startswith(_UNMEETABLE_DEPENDENCY_PREFIX)


def _warn_timezone_less_retry(task_id: str, state_file: Path, retry_at: datetime) -> None:
    """Log, once per file and value, that ``task_id`` is held for ``retry_at``.

    The selector reads every state on every tick and the hold writes
    nothing, so each value is logged once per process, and again only once
    it is changed.
    """
    if not first_time("timezone_less_retry", state_file, retry_at):
        return
    logger.error(
        "holding task %s: %s: next_eligible_at %s has no timezone; write it with an "
        "offset, e.g. %s if it was meant as UTC",
        task_id,
        state_file,
        retry_at,
        retry_at.replace(tzinfo=UTC).isoformat(),
    )


def _eligible_candidates(
    queue_dir: Path,
    in_flight_slots: Collection[str],
    completed_ids: set[str],
    now: datetime | None = None,
    block_file: str | None = None,
    *,
    effort_levels: dict[str, list[str]],
    servable: Callable[[Task], str | None] | None = None,
    skips: Counter[str] | None = None,
    held: dict[str, list[Task]] | None = None,
    read_only: bool = False,
    on_park: ParkCallback | None = None,
    may_complete_ids: Collection[str] | None = None,
    circuit_broken_ids: Collection[str] | None = None,
    missing_dependencies: dict[str, list[str]] | None = None,
    unmeetable_dependencies: dict[str, list[UnmeetableDependency]] | None = None,
    admitted_states: dict[str, TaskState | None] | None = None,
) -> list[Task]:
    # ``now`` gates the re-check cooldown for `deferred` tasks; the
    # production caller (tick_dispatch) always passes ``clock.now()``.
    # When omitted (older unit tests that exercise non-deferred paths),
    # a deferred task simply isn't cooldown-gated and its
    # ``next_eligible_at`` is not read.
    #
    # ``effort_levels`` is the merged ``[effort_levels]`` table the effort
    # gate checks each task's (model, effort) against. Required, with no
    # default: a caller that forgot it must fail, not skip the check.
    #
    # ``skips``, when given, is incremented once for every task YAML in
    # ``todo/`` that is NOT returned, under the category that held it (see
    # :func:`_skip_category`). A task whose state is ``completed`` is counted
    # under ``completed`` whichever check skipped it first, so every other
    # category counts unfinished work only. The returned tasks plus the
    # counts added here equal the number of task YAMLs read. ``held``, when
    # given, gets each unfinished task not returned under its category.
    #
    # ``in_flight_slots`` is read for its task ids only (a slot map's keys).
    # ``read_only`` turns off the gates' bookkeeping (see
    # :func:`_skip_category`): the same tasks are returned and counted, and
    # no state file is written, nor ``todo/`` created.
    #
    # ``may_complete_ids`` and ``circuit_broken_ids`` are what
    # :func:`_state_task_ids` finds in the pass that also finds
    # ``completed_ids``; ``None`` for either makes that pass here. With the
    # ``todo/`` YAMLs and ``completed_ids``, the first are the tasks that
    # exist, which tells a ``depends_on`` that has not completed from one
    # that never can. Every task YAML is read before any is classified, so
    # the dependency cycles among them are found once per pass.
    # ``missing_dependencies`` and ``unmeetable_dependencies``, when given,
    # get each task held ``depends_on_missing`` or
    # ``depends_on_unmeetable`` with the dependencies that hold it.
    # ``admitted_states``, when given, gets each returned task's state as
    # the selector last saw it (``None`` for a task with none), for
    # :func:`dispatch_sort_key`.
    tally: Counter[str] = skips if skips is not None else Counter()
    out: list[Task] = []
    in_flight_ids = set(in_flight_slots)

    # Cache the open-sidecar set once per call rather than scanning the
    # sidecar directory inside every per-task branch. A task is
    # "sidecar-open" if there's at least one request-NNN.json without a
    # matching response-NNN.json.
    open_sidecar_task_ids: set[str] = {tid for tid, _seq, _path in list_open_sidecars(queue_dir)}

    # Operator-maintained dispatch block-list (ADR-0029, Part 2): task
    # ids flagged `block_dispatch: true`. Read once per call. Off (empty)
    # unless the queue set `[dispatch].dispatch_block_file`.
    blocked_ids = blocked_task_ids(queue_dir, block_file)
    if blocked_ids:
        logger.debug("dispatch block-list active: %d task(s) parked", len(blocked_ids))

    pending = iter_pending_tasks if read_only else list_pending_tasks
    paths = list(pending(queue_dir))
    if may_complete_ids is None or circuit_broken_ids is None:
        state_ids = _state_task_ids(queue_dir)
        if may_complete_ids is None:
            may_complete_ids = state_ids.may_complete
        if circuit_broken_ids is None:
            circuit_broken_ids = state_ids.circuit_broken
    loaded: list[Task | None] = []
    for path in paths:
        try:
            loaded.append(load_task(path))
        except Exception as exc:
            logger.warning("skipping unparseable task at %s: %s", path, exc)
            loaded.append(None)
    known_ids = {p.stem for p in paths}
    known_ids.update(may_complete_ids, completed_ids)
    view = _DependencyView(
        known=known_ids,
        circuit_broken=circuit_broken_ids,
        cycles=_dependency_cycles(
            [t for t in loaded if t is not None], {*completed_ids, *may_complete_ids}
        ),
    )
    for task in loaded:
        if task is None:
            tally[_SKIP_UNPARSEABLE_TASK] += 1
            continue
        category = _skip_category(
            task,
            queue_dir=queue_dir,
            in_flight_ids=in_flight_ids,
            completed_ids=completed_ids,
            open_sidecar_task_ids=open_sidecar_task_ids,
            blocked_ids=blocked_ids,
            now=now,
            effort_levels=effort_levels,
            servable=servable,
            read_only=read_only,
            on_park=on_park,
            dependencies=view,
            admitted_states=admitted_states,
        )
        if category is None:
            out.append(task)
        elif task.id in completed_ids:
            tally[_COMPLETED] += 1
        else:
            tally[category] += 1
            if held is not None:
                held.setdefault(category, []).append(task)
            if category == _SKIP_DEPENDS_ON_MISSING and missing_dependencies is not None:
                missing_dependencies[task.id] = _missing_dependencies(task, known_ids)
            if category == _SKIP_DEPENDS_ON_UNMEETABLE and unmeetable_dependencies is not None:
                unmeetable_dependencies[task.id] = _unmeetable_dependencies(task, view)
    return out


def _skip_category(
    task: Task,
    *,
    queue_dir: Path,
    in_flight_ids: set[str],
    completed_ids: set[str],
    open_sidecar_task_ids: set[str],
    blocked_ids: set[str],
    now: datetime | None,
    effort_levels: dict[str, list[str]],
    read_only: bool,
    on_park: ParkCallback | None = None,
    servable: Callable[[Task], str | None] | None = None,
    dependencies: _DependencyView,
    admitted_states: dict[str, TaskState | None] | None = None,
) -> str | None:
    """Decide whether the selector admits ``task`` this tick.

    Returns ``None`` when the task is eligible. Otherwise returns the
    category of what holds it: one of the ``_SKIP_*`` names, the name of a
    status that is never dispatched (``running``, ``possibly_hung``,
    ``completed``, ...), or :data:`_SKIP_READINESS_PREFIX` followed by the
    categories of the unmet requirements. Admission and the reason for a
    refusal come from this one decision, so the summary
    :class:`IdleDispatchLog` prints cannot disagree with what the selector
    did.

    ``dependencies.known`` are the tasks that exist: a ``todo/`` YAML, a
    completed state, or a state a worker may still complete (or that does
    not parse). A ``depends_on`` id outside them is missing, not merely
    unfinished: a task with no YAML in ``todo/`` is never dispatched again.
    Of those that exist, the task itself, a task in a dependency cycle with
    it and a circuit-broken task cannot complete either: they are
    unmeetable.

    The effort, missing-dependency, unmeetable-dependency and readiness
    gates also park a held task as ``deferred`` and un-park it once its
    hold clears (see :func:`_park_deferred`). A hold the pre-dispatch hook
    asked for (ADR-0042) is checked before them: a review hold is never
    released here, and an input hold is released once a file it named
    appears, changes or disappears (:mod:`runner.holds`).
    ``read_only`` skips that bookkeeping and its warning, for a caller that
    only wants to know what the selector would do (:func:`preview_selection`);
    the category returned is the same.

    An admitted task's state, as the gates left it, goes into
    ``admitted_states`` when given.
    """
    if task.id in blocked_ids:
        # An operator has flagged this task `block_dispatch: true`
        # (e.g. a paper awaiting a supplement). Skip it in the
        # SELECTOR — without spawning a dispatch that the
        # pre-dispatch hook would only exit-1 defer. That avoids
        # burning a dispatch+defer cycle (and, on a 1-slot account,
        # briefly re-occupying the only slot) every cooldown for a
        # task known to be blocked. The hook remains the enforcing
        # backstop for any task that slips through. (ADR-0029)
        return _SKIP_BLOCK_DISPATCH
    if task.id in in_flight_ids:
        return _SKIP_IN_FLIGHT

    # ``state`` stays in scope past this block: the effort and readiness
    # gates below need it to record / clear a hold, and they must apply to
    # a task that has no state file yet (never dispatched) exactly as they
    # do to one resuming from awaiting_sidecar, deferred, or failed.
    state: TaskState | None = None
    sp = state_file_path(queue_dir, task.id)
    if sp.exists():
        try:
            state = load_state(sp)
        except Exception as exc:
            # Unparseable state file (disk corruption, a partial
            # write from a crashed dispatcher). Do NOT treat this as
            # "not yet dispatched": that silently makes the task
            # eligible, so a *completed* task could be re-dispatched —
            # duplicate work and wasted cap. Skip the task and log so
            # the corruption is visible; an operator (or the doctor
            # check) must delete or rebuild the state file. Surfacing
            # this via doctor is tracked separately.
            logger.error("skipping task %s: unparseable state %s: %s", task.id, sp, exc)
            return _SKIP_UNPARSEABLE_STATE
        if state.status not in _DISPATCHABLE_STATUSES:
            # Special case: awaiting_sidecar tasks become
            # dispatchable AGAIN once every sidecar request has
            # a matching response file. Without this, a task
            # that stopped to ask an operator question stays
            # stuck forever — the operator's response file is
            # written but the orchestrator never re-evaluates.
            if state.status == "awaiting_sidecar" and task.id in open_sidecar_task_ids:
                # A request is still unanswered — keep the task
                # ineligible until the operator responds.
                return _SKIP_UNANSWERED_SIDECAR
            if state.status == "deferred":
                # A deferred task becomes dispatchable again once its
                # ``next_eligible_at`` passes, whoever wrote it: the
                # pre-dispatch hook (exit 1 — e.g. an input awaiting
                # operator re-acquisition or a pending trim), the
                # dispatcher for a worker it could not start
                # (``worker_start_deferred``), or an operator by hand.
                # Re-dispatch re-runs the hook and the checks: if they
                # pass it proceeds, otherwise the dispatcher re-parks it
                # with a fresh cooldown. The cooldown is what keeps a
                # still-blocked task from being re-picked every tick.
                retry_at = state.next_eligible_at
                if now is not None and retry_at is not None:
                    if retry_at.utcoffset() is None:
                        # A hand edit without an offset. Comparing it with
                        # the aware clock raises TypeError, which would stop
                        # the whole selector; guessing a zone could release
                        # the task hours early or late. Hold just this task
                        # until fixed.
                        _warn_timezone_less_retry(task.id, sp, retry_at)
                        return _SKIP_NEXT_ELIGIBLE_AT_WITHOUT_TIMEZONE
                    if now < retry_at:
                        return _SKIP_DEFERRED_COOLDOWN
                # cooldown elapsed (or unset) → fall through, re-attempt.
            elif state.status != "awaiting_sidecar":
                # Any other non-dispatchable status (running,
                # completed, failed_circuit_breaker, ...) stays
                # skipped, counted under the status's own name.
                return state.status
            # awaiting_sidecar with every request answered, OR a
            # deferred task past its cooldown: fall through to the
            # gates below.

        # A task whose recorded worker still runs is never dispatched
        # beside it, whatever its status says (a state demoted while its
        # worker ran). Parked, its worker holds its account's slot and its
        # run is recorded once it exits (supervisor.adoption.ParkedWorkerTracker).
        if (
            state.pid is not None
            and dispatcher_mod.probe_recorded_worker(state, queue_dir)
            is dispatcher_mod.WorkerProbe.ALIVE
        ):
            if not read_only:
                _park_live_worker(queue_dir, state, state, _SELECTOR_PARK, on_park)
            return _SKIP_LIVE_WORKER

    # Holds the pre-dispatch hook asked for (ADR-0042): checked without
    # running the hook or taking a slot. A review hold waits for the
    # operator's `queue release`; an input hold for a change to a file the
    # hook named, one stat per file, a hash only when a stat moved.
    if holds_mod.is_held(state):
        assert state is not None and state.hold is not None
        if state.hold.kind == "review":
            return _SKIP_REVIEW_HOLD
        change = holds_mod.input_change(state.hold)
        if not change.changed:
            if change.refreshed is not None and not read_only:
                _write_hold_refresh(queue_dir, state, change.refreshed)
            return _SKIP_INPUT_HOLD
        if not read_only:
            state = _release_input_hold(queue_dir, state, change.changed)
            if holds_mod.is_held(state):
                # Another writer put the task on a new hold while this one was
                # checked; that hold stands until the next tick checks it.
                assert state is not None and state.hold is not None
                return _SKIP_REVIEW_HOLD if state.hold.kind == "review" else _SKIP_INPUT_HOLD

    # Effort gate (ADR-0010): a task whose (model, effort) pair the merged
    # [effort_levels] rejects is never dispatched. It is parked as
    # `deferred` with an `invalid effort: ...` reason and a WARNING, and
    # un-parked the first tick after the task YAML is fixed (or the TOML
    # is, and the supervisor re-reads it on SIGHUP). The task schema
    # cannot check this: the accepted sets live in the settings.
    #
    # Like the readiness gate below, this sits AFTER the per-status
    # branching, so a completed, running or circuit-broken task is never
    # re-parked because [effort_levels] changed under it. It sits BEFORE
    # depends_on so an authoring error surfaces as soon as the task is
    # queued, not only once its dependencies finish.
    effort_reason = (
        servable(task) if servable is not None else _effort_hold_reason(task, effort_levels)
    )
    if effort_reason is not None:
        if not read_only and not _is_parked_with(state, effort_reason):
            # Once per transition, not once per tick.
            logger.warning(
                "parking task %s as deferred: %s. Fix the task's model or effort, "
                "or add the pair to [effort_levels] and send the supervisor SIGHUP",
                task.id,
                effort_reason,
            )
            _park_deferred(queue_dir, task.id, state, effort_reason)
        return _SKIP_INVALID_EFFORT
    if not read_only:
        state = _unpark(queue_dir, task.id, state, effort_levels_mod.is_hold_reason)

    # Missing-dependency gate (ADR-0036): a depends_on id with no todo/
    # YAML whose state is not completed or running (none, or one left
    # behind by a renamed or deleted task) can never complete, so waiting
    # for it would hold the task forever. Like an invalid effort it is an
    # authoring error: the task is parked `deferred` with a `missing
    # dependency: ...` reason and a WARNING, once per transition, and
    # un-parked the first tick after its depends_on is fixed or the missing
    # task is created. A task with both a missing and an unfinished
    # dependency is held as missing, since waiting cannot clear that one.
    missing = _missing_dependencies(task, dependencies.known)
    if missing:
        reason = _missing_dependency_reason(missing)
        if not read_only and not _is_parked_with(state, reason):
            logger.warning(
                "parking task %s as deferred: %s. Fix the task's depends_on, or create "
                "the missing task in todo/",
                task.id,
                reason,
            )
            _park_deferred(queue_dir, task.id, state, reason)
        return _SKIP_DEPENDS_ON_MISSING
    if not read_only:
        state = _unpark(queue_dir, task.id, state, _is_missing_dependency_reason)

    # Unmeetable-dependency gate (ADR-0036): a dependency that exists can
    # still never complete while nothing changes when it is the task
    # itself, depends back on the task through a cycle, or was stopped by
    # its circuit breaker. Same park, WARNING and un-park as above, under
    # its own reason prefix; a missing dependency is reported first. A task
    # that merely depends on a cycle member waits under depends_on: the
    # member is held here, and breaking the cycle releases both.
    unmeetable = _unmeetable_dependencies(task, dependencies)
    if unmeetable:
        reason = _unmeetable_dependency_reason(unmeetable)
        if not read_only and not _is_parked_with(state, reason):
            logger.warning(
                "parking task %s as deferred: %s. To release it, %s",
                task.id,
                reason,
                _unmeetable_fix_hint(unmeetable),
            )
            _park_deferred(queue_dir, task.id, state, reason)
        return _SKIP_DEPENDS_ON_UNMEETABLE
    if not read_only:
        state = _unpark(queue_dir, task.id, state, _is_unmeetable_dependency_reason)

    if any(d not in completed_ids for d in task.depends_on):
        return _SKIP_DEPENDS_ON

    # Mechanical readiness gates (ADR-0030): a task waiting on a file
    # (or any no-AI precondition) is kept OUT of the candidate set until
    # every element is satisfied — checked here in-process each tick, so
    # it never burns a dispatch+hook+cooldown cycle and unblocks the
    # first tick after the element appears. The open-sidecar set is
    # already computed above; share it so a `sidecar_response` gate is a
    # free set lookup. Empty `requires` (the default) → no-op.
    #
    # This sits AFTER the per-status branching on purpose, so it is the
    # last word for EVERY resume path — pending, failed, deferred past
    # its cooldown, and awaiting_sidecar whose requests have all been
    # answered. `test_orchestrator_sidecar_resume.py` enumerates those
    # statuses against an unsatisfied requirement so a future special
    # case added above cannot quietly route around the gate.
    unmet_reqs = readiness_mod.unmet_details(
        task, queue_dir, open_sidecar_task_ids=open_sidecar_task_ids
    )
    if unmet_reqs:
        descriptions = [u.description for u in unmet_reqs]
        logger.debug(
            "task %s held by %d unmet readiness requirement(s): %s",
            task.id,
            len(descriptions),
            "; ".join(descriptions),
        )
        if not read_only:
            _park_deferred(queue_dir, task.id, state, readiness_mod.hold_reason(descriptions))
        # Sorted and de-duplicated, so tasks missing the same kinds of
        # element share one category whatever order their `requires` lists.
        return _SKIP_READINESS_PREFIX + "+".join(sorted({u.category for u in unmet_reqs}))

    # Satisfied — if THIS gate is what parked the task, un-park it so the
    # state stops advertising a block that has cleared.
    if not read_only:
        state = _unpark(queue_dir, task.id, state, readiness_mod.is_hold_reason)

    if admitted_states is not None:
        admitted_states[task.id] = state
    return None


def _same_hold_on_disk(queue_dir: Path, seen: TaskState) -> tuple[bool, TaskState | None]:
    """Read ``seen``'s task state again, just before a write based on ``seen``.

    Checking a hold can take a while (a hash of a large file), and ``queue
    release`` or a dispatch thread may rewrite the state meanwhile. Returns
    whether the state on disk is still ``deferred`` on the very hold ``seen``
    carries, and that state (``None`` when the file is gone or cannot be
    read). A caller writes only when it is, so it never undoes another
    writer's change; the writes are atomic, so what is left is the moment
    between this read and the write.
    """
    sp = state_path_for(queue_dir, seen.task_id)
    try:
        current = load_state(sp) if sp.exists() else None
    except Exception as exc:
        logger.warning("task %s: cannot read its state again (%s)", seen.task_id, exc)
        return False, None
    same = current is not None and current.status == "deferred" and current.hold == seen.hold
    return same, current


def _write_hold_refresh(queue_dir: Path, state: TaskState, hold: TaskHold) -> None:
    """Record ``hold``'s new sizes and times for files whose contents did not
    change, so the next tick's check need not hash them again. Written only
    while the state on disk still carries the hold ``state`` was checked
    against (:func:`_same_hold_on_disk`), so a ``queue release`` made during
    the check stands. Best-effort: a write not made costs one more hash next
    tick, never the hold. The read again and the write run under the state
    file's lock (:func:`queue.store.state_write_lock`); without it nothing is
    written, with a WARNING."""
    sp = state_path_for(queue_dir, state.task_id)
    with try_state_write_lock(sp) as exc:
        if exc is not None:
            logger.warning(
                "task %s: could not lock its state (%s); its input hold is not refreshed this tick",
                state.task_id,
                exc,
            )
            return
        same, current = _same_hold_on_disk(queue_dir, state)
        if not same or current is None:
            logger.info(
                "task %s: its hold changed while it was checked; left as it is now",
                state.task_id,
            )
            return
        try:
            write_state_atomic(current.model_copy(update={"hold": hold}), sp)
        except Exception as write_exc:
            logger.warning(
                "could not refresh the input hold of task %s: %s", state.task_id, write_exc
            )


def _release_input_hold(queue_dir: Path, state: TaskState, changed: list[str]) -> TaskState:
    """Release ``state``'s input hold because of ``changed`` and return the
    state the rest of the selector sees.

    The release is written only while the state on disk still carries the
    hold ``state`` was checked against (:func:`_same_hold_on_disk`).
    Otherwise another writer changed it during the check, and the state it
    left is returned unwritten: released already (``queue release``), or on
    a new hold, which the caller then honours. A state that is gone or cannot
    be read is not written either; the released state is returned, and the
    task is admitted, as its dispatch writes the state again. A failed write
    also returns the released state.

    The read again and the write run under the state file's lock
    (:func:`queue.store.state_write_lock`). Without it nothing is written,
    with a WARNING, and ``state`` is returned still held: the task waits for
    the next tick, whose check finds the same change and releases it then."""
    sp = state_path_for(queue_dir, state.task_id)
    with try_state_write_lock(sp) as exc:
        if exc is not None:
            logger.warning(
                "task %s: could not lock its state (%s); its input hold is released on a "
                "later tick",
                state.task_id,
                exc,
            )
            return state
        same, current = _same_hold_on_disk(queue_dir, state)
        if not same:
            if current is not None:
                logger.info(
                    "task %s: its hold changed while it was checked; left as it is now",
                    state.task_id,
                )
                return current
            return holds_mod.released(state)
        assert current is not None
        new_state = holds_mod.released(current)
        logger.info("task %s: input hold released: %s", state.task_id, "; ".join(changed))
        try:
            write_state_atomic(new_state, sp)
        except Exception as write_exc:
            logger.warning("could not record the release of task %s: %s", state.task_id, write_exc)
        return new_state


_SELECTOR_PARK = "though its task was dispatchable"
_BACKSTOP_PARK = "when its task was about to be dispatched again"


def _park_live_worker(
    queue_dir: Path,
    seen: TaskState | None,
    live: TaskState,
    why: str,
    on_park: ParkCallback | None,
    *,
    seen_unreadable: bool = False,
) -> None:
    """Refuse to dispatch ``live``'s task: its worker still runs. Park it
    (:func:`runner.dispatcher.park_live_worker`), log a WARNING, and hand the
    park to ``on_park`` to be reported and counted.

    ``seen`` is the state read from disk that ``live`` was found from:
    ``None`` when there was no file, or, with ``seen_unreadable``, when the
    file did not load. The park is written only while the state on disk is
    still that (:func:`_write_if_unchanged`), so a record another writer made
    meanwhile stands. Either way, and without the lock, the task
    is not dispatched; the next tick looks again."""
    parked = dispatcher_mod.park_live_worker(live, why=why)
    try:
        outcome, _ = _write_if_unchanged(
            queue_dir,
            live.task_id,
            seen,
            parked,
            "its park with its worker still running",
            seen_unreadable=seen_unreadable,
        )
    except Exception as exc:
        logger.error(
            "refusing to dispatch task %s: its worker pid=%s is still running, and its "
            "park could not be written (%s)",
            live.task_id,
            live.pid,
            exc,
        )
        return
    if outcome != "written":
        return
    logger.warning(
        "refusing to dispatch task %s: its worker pid=%s is still running (log=%s); "
        "parked possibly_hung (stop_reason=%s) so it is not dispatched a second time",
        live.task_id,
        live.pid,
        live.log_path,
        parked.stop_reason,
    )
    if on_park is not None:
        on_park(parked, why)


@dataclass(frozen=True)
class SelectionPreview:
    """What the dispatch selector would do now: :func:`preview_selection`."""

    eligible: list[Task]
    """The tasks it would admit, in dispatch order."""
    eligible_statuses: dict[str, str]
    """Each admitted task's state status, ``new`` when it has no state file
    yet: an ``awaiting_sidecar`` task here has had every question answered.
    A task in ``unread_states`` has none."""
    unread_states: dict[str, str]
    """Admitted tasks whose state no longer loads when the preview reads
    its status (a hand edit since the selector read it, say), each with the
    error. A state removed since makes the task ``new`` instead. The next
    tick's selector skips a state that does not load."""
    routes: dict[str, str | None]
    """For each admitted task, the account a tick would dispatch it through
    now (:func:`_route`, session affinity and its TTL included), or ``None``
    when no account takes it now."""
    affinity_held: list[str]
    """Admitted tasks no account takes now only because their session
    belongs to an account that cannot take them; another account could.
    They wait for that account, or for the affinity TTL to lapse."""
    skips: Counter[str]
    """Every other task YAML in ``todo/``, counted under the category that
    holds it, ``completed`` included (see :func:`_eligible_candidates`)."""
    held: dict[str, list[Task]]
    """The unfinished tasks ``skips`` counts, by category; a task file that
    cannot be read has no :class:`Task` and is only counted."""
    missing_dependencies: dict[str, list[str]]
    """For each task held ``depends_on_missing``, the ids in its
    ``depends_on`` that have no ``todo/`` YAML and are not completed or
    running, in the order it lists them."""
    unmeetable_dependencies: dict[str, list[UnmeetableDependency]]
    """For each task held ``depends_on_unmeetable``, the dependencies in its
    ``depends_on`` that exist but cannot complete, in the order it lists
    them."""
    queue_cap: int | None
    """The queue-wide cap on tasks in flight now (:func:`_target_concurrency`):
    ``[concurrency].initial_concurrency`` while warming up, else
    ``[concurrency].max_concurrency``; ``None`` when neither applies."""
    warming_up: bool
    """Whether ``queue_cap`` is the warm-up cap: ``initial_concurrency`` is
    set and no task has completed yet."""


def preview_selection(
    queue_dir: Path,
    settings: Settings,
    *,
    snapshot: SupervisorSnapshot | None,
    now: datetime,
) -> SelectionPreview:
    """Run the dispatch selector once without any of its side effects.

    The same :func:`_eligible_candidates` pass a supervisor tick runs, with
    the queue's settings, its block-list and ``now``, but read-only: no task
    is parked or un-parked, no session is cleared, and no file or directory
    is written, so a status command can show what holds each task. The
    in-flight tasks and account states are ``snapshot``'s (supervisor.json);
    without one nothing is in flight and no account takes a task.

    supervisor.json also lists the parked live workers a tick holds
    (:class:`supervisor.adoption.ParkedWorkerTracker`). Their records count
    against their accounts in routing, as in the tick, but the tick's
    selector sees only its monitor threads, so it holds a parked task under
    its status (``possibly_hung``), and so does this preview.
    """
    in_flight = list(snapshot.in_flight) if snapshot is not None else []
    account_states = dict(snapshot.accounts) if snapshot is not None else {}
    skips: Counter[str] = Counter()
    held: dict[str, list[Task]] = {}
    missing: dict[str, list[str]] = {}
    unmeetable: dict[str, list[UnmeetableDependency]] = {}
    admitted: dict[str, TaskState | None] = {}
    from claude_task_runner.config.loader import resolve_accounts

    resolution = resolve_accounts(settings)
    accounts_by_name = {a.name: a for a in resolution.accounts}
    broken = {b.name: b.error for b in resolution.broken}
    state_ids = _state_task_ids(queue_dir)
    eligible = _eligible_candidates(
        queue_dir,
        _monitored_task_ids(queue_dir, in_flight),
        state_ids.completed,
        now=now,
        block_file=getattr(getattr(settings, "dispatch", None), "dispatch_block_file", None),
        effort_levels=settings.effort_levels,
        servable=_servable_by(settings, queue_dir=queue_dir, now=now, broken=broken),
        skips=skips,
        held=held,
        read_only=True,
        may_complete_ids=state_ids.may_complete,
        circuit_broken_ids=state_ids.circuit_broken,
        missing_dependencies=missing,
        unmeetable_dependencies=unmeetable,
        admitted_states=admitted,
    )
    _in_dispatch_order(eligible, admitted)

    statuses: dict[str, str] = {}
    unread: dict[str, str] = {}
    routes: dict[str, str | None] = {}
    affinity_held: list[str] = []
    for task in eligible:
        sp = state_file_path(queue_dir, task.id)
        # The selector parsed this state a moment ago; one rewritten since
        # (a hand edit) is reported with its error rather than failing the
        # whole preview.
        try:
            statuses[task.id] = load_state(sp).status if sp.exists() else "new"
        except (QueueIOError, QueueSchemaError) as exc:
            unread[task.id] = str(exc)
        choice = _route(
            task,
            queue_dir=queue_dir,
            settings=settings,
            accounts_by_name=accounts_by_name,
            account_states=account_states,
            in_flight=in_flight,
            broken=broken,
            now=now,
            read_only=True,
        )
        routes[task.id] = choice.account
        if choice.account is None and _affined_account_for_task(queue_dir, task.id):
            routing_state = _routing_state(queue_dir, task.id)
            serves, rank = account_filters(
                task,
                settings,
                refused=routing_state.provider_refusals if routing_state is not None else (),
            )
            free = account_dispatch_mod.choose_account(
                task=task,
                accounts=accounts_by_name,
                account_states=account_states,
                in_flight=in_flight,
                affined_account=None,
                broken=broken,
                serves=serves,
                rank=rank,
            )
            if free.account is not None:
                affinity_held.append(task.id)
    return SelectionPreview(
        eligible=eligible,
        eligible_statuses=statuses,
        unread_states=unread,
        routes=routes,
        affinity_held=affinity_held,
        skips=skips,
        held=held,
        missing_dependencies=missing,
        unmeetable_dependencies=unmeetable,
        queue_cap=_target_concurrency(queue_dir, settings),
        warming_up=(
            settings.concurrency.initial_concurrency is not None
            and not _has_any_completed(queue_dir)
        ),
    )


def _monitored_task_ids(queue_dir: Path, in_flight: Sequence[InFlightRecord]) -> set[str]:
    """The task ids of ``in_flight`` other than parked live workers
    (:func:`runner.dispatcher.is_parked_live_worker`): those a tick has a
    monitor thread for. A record whose state cannot be read counts as
    monitored; the selector then holds its task ``in_flight``."""
    ids: set[str] = set()
    for record in in_flight:
        try:
            parked = dispatcher_mod.is_parked_live_worker(
                load_state(state_file_path(queue_dir, record.task_id))
            )
        except (OSError, ValueError):
            parked = False
        if not parked:
            ids.add(record.task_id)
    return ids


def _backstop_hold_reason(task: Task, settings: Settings, refusal: Refusal) -> str:
    """The ``deferred_reason`` the dispatch backstop parks ``task`` with: the
    ``invalid effort:`` hold of ADR-0010 for a model the backend does not serve at the
    effort the task asks itself, else :data:`runner.effort_levels.NO_BACKEND_HOLD_PREFIX`
    with the typed refusal."""
    request = resolve_request(task, settings)
    if (
        not isinstance(request, Refusal)
        and request.exact is not None
        and refusal.code in (RefusalCode.MODEL_UNSUPPORTED, RefusalCode.EFFORT_UNSUPPORTED)
    ):
        return effort_levels_mod.HOLD_REASON_PREFIX + refusal.detail
    return effort_levels_mod.NO_BACKEND_HOLD_PREFIX + str(refusal)


def _dispatch_one_safely(
    task: Task,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    claude_executable: str,
    claude_config_dir: str,
    linux_user: str | None,
    account: str,
    spawn_gate: SpawnGate | None = None,
    allow_live_worker: bool = False,
    on_park: ParkCallback | None = None,
    on_turned_back: Callable[[str], None] | None = None,
    lease_table: LeaseTable | None = None,
    on_start_refused: Callable[[], None] | None = None,
    on_stopped: Callable[[], None] | None = None,
) -> None:
    """Thread entrypoint: :func:`_dispatch_one`, then, for a forced dispatch (one
    with ``on_stopped``), drop its request's claim on ``spawn_gate``
    (:meth:`SpawnGate.claim`) if its dispatch did not enter the gate. ``on_stopped`` files a forced request again when
    the stop refused its dispatch, before the claim goes, so the stopping
    supervisor waits for it."""
    try:
        _dispatch_one(
            task,
            queue_dir,
            settings,
            clock,
            claude_executable,
            claude_config_dir,
            linux_user,
            account,
            spawn_gate=spawn_gate,
            allow_live_worker=allow_live_worker,
            on_park=on_park,
            on_turned_back=on_turned_back,
            lease_table=lease_table,
            on_start_refused=on_start_refused,
            on_stopped=on_stopped,
        )
    finally:
        # Only a forced dispatch (the one that passes on_stopped) took a claim over;
        # another thread for the task must not drop it.
        if spawn_gate is not None and on_stopped is not None:
            spawn_gate.release_claim(task.id)


def _dispatch_one(
    task: Task,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    claude_executable: str,
    claude_config_dir: str,
    linux_user: str | None,
    account: str,
    spawn_gate: SpawnGate | None = None,
    allow_live_worker: bool = False,
    on_park: ParkCallback | None = None,
    on_turned_back: Callable[[str], None] | None = None,
    lease_table: LeaseTable | None = None,
    on_start_refused: Callable[[], None] | None = None,
    on_stopped: Callable[[], None] | None = None,
) -> None:
    """Load state, plan spawn, call dispatch, log errors (:func:`_dispatch_one_safely`).

    ``claude_config_dir`` / ``linux_user`` / ``account`` are resolved
    per-dispatch by the orchestrator via
    :func:`runner.account_dispatch.choose_account` and routed through to
    :func:`runner.dispatcher.dispatch` so the spawned ``claude``
    subprocess hits the right account's credentials (and uid).

    Re-checks the ADR-0030 readiness gate immediately before spawning. This
    is the LAST chokepoint every dispatch path funnels through — the
    orchestrator's selector and :func:`runner.force_dispatch.tick_consume`
    both spawn this exact function — so enforcing here makes "``requires``
    is checked on every dispatch decision" hold structurally rather than by
    each caller remembering to ask. It also closes the selector's inherent
    race: candidates are chosen once per tick, and a requirement can be
    withdrawn (a re-acquisition park deleting a bad trim) between selection
    and spawn.

    The ADR-0010 effort gate is re-checked here for the same reason: the
    selector parks a task whose (model, effort) pair ``[effort_levels]``
    rejects, and this makes that hold for every path that spawns this
    function, whatever the caller checked.

    First of all, a task with a worker that still runs is not dispatched:
    the recorded worker, or one no state records that writes the task's
    stream log (:func:`runner.dispatcher.live_worker_record`). The task is
    parked with that worker on record and a WARNING. Two workers in one
    worktree corrupt its branch, so this holds for every path, whatever
    produced the state. ``allow_live_worker`` (``queue force-dispatch
    --allow-live-worker``) is the operator's override. ``on_park`` receives
    the park, to be reported at the next tick.

    ``on_turned_back`` receives the task id when the pre-dispatch hook
    turns the dispatch back (:data:`runner.dispatcher.TURNED_BACK_STOP_REASONS`),
    so the supervisor can reuse the slot before its next tick (ADR-0042).

    A task whose account an agent serves (``[[agents]]``) runs on that agent's lease
    (:func:`runner.lease_dispatch.dispatch_by_lease`, ADR-0048) from ``lease_table``;
    with no table it is not dispatched.

    ``on_start_refused`` is called when the dispatch refused to start
    (:class:`runner.dispatcher.StartRefused`); a forced dispatch files its
    request again with it. A supervisor that is stopping (``spawn_gate``) refuses
    every start, here before the pre-dispatch hook runs, and in the dispatch at
    its gate if the stop comes later; ``on_stopped`` is called then instead, which
    files a forced request again without counting the refusal.
    """
    if spawn_gate is not None and spawn_gate.stopping():
        logger.info("task %s is not dispatched: the supervisor is stopping", task.id)
        if on_stopped is not None:
            on_stopped()
        return
    sp = state_path_for(queue_dir, task.id)
    seen: TaskState | None = None
    unreadable = False
    if sp.exists():
        try:
            state = seen = load_state(sp)
        except Exception:
            # An unreadable file still says which backend started the worker that
            # may be running; the state built here keeps it, and a park of that
            # worker replaces the file.
            state = TaskState(task_id=task.id, backend=salvage_backend(sp))
            unreadable = True
    else:
        state = TaskState(task_id=task.id)
    # What a park below is built from and checked against: the state on
    # disk, or the one built from an unreadable file.
    park_base = state if unreadable else seen

    if not allow_live_worker:
        live = dispatcher_mod.live_worker_record(state, queue_dir)
        if live is not None:
            _park_live_worker(
                queue_dir, seen, live, _BACKSTOP_PARK, on_park, seen_unreadable=unreadable
            )
            return

    try:
        backend = backend_of(settings, account)
    except BackendLoadError as exc:
        reason = effort_levels_mod.NO_BACKEND_HOLD_PREFIX + str(exc)
        logger.warning("refusing to dispatch task %s: %s", task.id, reason)
        _park_deferred(queue_dir, task.id, park_base, reason, seen_unreadable=unreadable)
        return
    if backend.name != "claude":
        # The caller's executable is ``[claude].executable`` (or a test's shim);
        # another backend is started from its own settings.
        claude_executable = backend.default_executable(settings)
    # The account's own backend answers for what the task asks (its model, or the
    # tier row it serves) and for the capabilities it needs: the selector's check is
    # the queue-wide one, and this backstop holds for every path that spawns this
    # function. A tiered task's session resumes on its own model (ADR-0046 section 4).
    session = SessionRun.of(state)
    served = backend_serving(
        task,
        backend,
        settings,
        pool=settings.pool_of(account),
        config_dir=claude_config_dir,
        session=session if session is not None and session.account == account else None,
        refused=state.provider_refusals,
    )
    if isinstance(served, Refusal):
        reason = _backstop_hold_reason(task, settings, served)
        logger.warning("refusing to dispatch task %s: %s", task.id, reason)
        _park_deferred(queue_dir, task.id, park_base, reason, seen_unreadable=unreadable)
        return

    unmet_reqs = readiness_mod.unmet_requirements(task, queue_dir)
    if unmet_reqs:
        logger.warning(
            "refusing to dispatch task %s: %d unmet readiness requirement(s): %s",
            task.id,
            len(unmet_reqs),
            "; ".join(unmet_reqs),
        )
        _park_deferred(
            queue_dir,
            task.id,
            park_base,
            readiness_mod.hold_reason(unmet_reqs),
            seen_unreadable=unreadable,
        )
        return

    try:
        plan = plan_next_spawn(
            task,
            state,
            settings=settings.session,
            session_exists=lambda session_id: backend.session_exists(
                session_id, claude_config_dir, linux_user
            ),
            preamble=worker_preamble(settings.dispatch),
            resume_preamble=resume_preamble(settings.dispatch),
        )
        if settings.agent_of(account) is not None:
            if lease_table is None:
                logger.error(
                    "task %s is not dispatched: account %s is served by an agent, and "
                    "this supervisor serves no lease API",
                    task.id,
                    account,
                )
                return
            outcome = lease_dispatch_mod.dispatch_by_lease(
                table=lease_table,
                task=task,
                state=state,
                plan=plan,
                queue_dir=queue_dir,
                clock=clock,
                settings_caps=settings.task_caps,
                settings_hooks=settings.hooks,
                settings_failure_classifier=settings.failure_classifier,
                settings_dispatch=settings.dispatch,
                claude_executable=claude_executable,
                claude_config_dir=claude_config_dir,
                linux_user=linux_user,
                account=account,
                backend=backend,
                backend_settings=settings,
                resolution=served.resolution,
                asked=served,
                spawn_gate=spawn_gate,
            )
        else:
            outcome = dispatcher_mod.dispatch(
                task=task,
                state=state,
                plan=plan,
                queue_dir=queue_dir,
                clock=clock,
                settings_caps=settings.task_caps,
                settings_hooks=settings.hooks,
                settings_failure_classifier=settings.failure_classifier,
                settings_dispatch=settings.dispatch,
                claude_executable=claude_executable,
                claude_config_dir=claude_config_dir,
                linux_user=linux_user,
                account=account,
                # ADR-0025: file-backed, restart-survivable workers when the
                # operator left adoption on (default). When off, dispatch
                # keeps the legacy pipe-backed behaviour bit-for-bit. ``getattr``
                # tolerates the SimpleNamespace settings stubs in some tests;
                # the real strict ``Settings`` always carries the field.
                adopt_workers=bool(
                    getattr(getattr(settings, "supervisor", None), "adopt_workers", False)
                ),
                spawn_gate=spawn_gate,
                on_park=on_park,
                backend=backend,
                backend_settings=settings,
                resolution=served.resolution,
                asked=served,
            )
    except SessionLookupError as exc:
        # Not a crash and not "no session": the task keeps its session and is looked for again
        # on the next tick, once the operator has made the account's home searchable.
        logger.error("task %s is not dispatched: %s", task.id, exc)
        return
    except dispatcher_mod.StartRefused as exc:
        # Another writer changed the state after it was read above, or its lock
        # could not be had, or it could not be read again: nothing was written,
        # so the next tick selects the task, or not, from what is on disk then.
        # A forced dispatch's request, consumed when this thread was spawned, is
        # filed again.
        logger.warning("%s", exc)
        # A refusal for a changed state is counted even during a stop.
        stopped = isinstance(exc.__cause__, StopRequested)
        callback = on_stopped if stopped else on_start_refused
        if callback is not None:
            callback()
        return
    except Exception:
        logger.exception("dispatch failed for task %s", task.id)
        return
    if (
        on_turned_back is not None
        and outcome.run_record.stop_reason in dispatcher_mod.TURNED_BACK_STOP_REASONS
    ):
        on_turned_back(task.id)
