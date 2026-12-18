"""Startup reconciliation of orphaned task state.

When a supervisor exits ungracefully (crash, OOM, SIGKILL after
``TimeoutStopSec``, or — in the bootstrap case where a supervisor
running pre-PR-11 code can't process SIGUSR1 — a forced restart),
its dispatch threads die mid-task. The ``TaskState`` YAMLs that
those threads were updating are stuck at ``status="running"`` because
the dispatcher never got to write the terminal state.

When the next supervisor starts, its in-memory ``in_flight_slots``
dict is empty (it just booted; no threads alive). So every
``"running"`` ``TaskState`` on disk is, by construction, an orphan:
nothing is actually monitoring it. Worse, the orchestrator's
``_DISPATCHABLE_STATUSES = {"pending", "failed"}`` does NOT include
``"running"`` — so the new supervisor SKIPS those tasks forever,
even though they're not really running. They're stranded.

Division of labour, so this isn't read as "``running`` tasks are
never reconciled": ``running`` TaskStates are handled by
:mod:`supervisor.reconcile_silent` (a startup pass plus a per-tick
reaper that grades each by heartbeat silence) and by this module's
:func:`reconcile_orphans` (startup only). Both turn a stuck
``running`` into ``failed``; only then does the orchestrator's
steady-state loop — which covers ``pending`` / ``failed`` via
``_DISPATCHABLE_STATUSES`` — pick the task back up.

This module's :func:`reconcile_orphans` demotes those orphan tasks
to ``"failed"`` so the orchestrator's normal re-dispatch flow picks
them up. Crucially, ``TaskState.session_id`` is preserved across the
demotion — so when the dispatcher hits
:func:`runner.session.plan_next_spawn` on the re-dispatch, it sees
a present ``session_id`` and a still-existing
``<config_dir>/projects/<dir>/<id>.jsonl`` (under the config directory of the
account that hosts the session) and plans
``claude --resume <session_id>`` with a continuation nudge.

The end-to-end recovery:

1. Supervisor dies. ``TaskState.status == "running"`` on disk.
   ``TaskState.session_id`` was already written, with the account that
   hosts it, when claude reported the session in its init event: the
   dispatch loop records it at once (``session_persist_fn``).
2. New supervisor starts. :func:`reconcile_orphans` runs early.
3. Orphan's status is demoted to ``"failed"``,
   ``stop_reason="orphaned_by_supervisor_restart"``.
4. ``snapshot.in_flight`` / ``in_flight_task_ids`` are cleared (the
   old supervisor's last-persisted in-flight list is stale), except the
   records of tasks parked with a live worker, which name the account
   each such worker runs on.
5. First tick's orchestrator sees a ``"failed"`` task that's a
   ``_DISPATCHABLE_STATUS`` — picks it up.
6. ``plan_next_spawn`` sees the persisted ``session_id`` and the
   JSONL — returns ``RESUME``.
7. Dispatcher spawns ``claude --resume <id>`` with the continuation
   nudge. The agent picks up the conversation where it left off;
   tokens for the resumed turn re-use Anthropic's cache where
   possible.

Edge cases:

* ``session_id`` never recorded (claude crashed before its init event,
  or the write failed): ``plan_next_spawn`` falls back to FRESH.
* JSONL missing (the account's ``projects`` directory was cleaned up):
  ``plan_next_spawn`` falls back to FRESH.
* The previous supervisor was actually still alive when this one
  ran (lock-file race): :mod:`pidfile` would have refused to start.
  Not our problem to detect here.
* The orphan's worker is still running (``KillMode=process`` keeps
  workers alive across a restart) and was not adopted: adoption is off,
  or the worker showed no sign of life for ``heartbeat_silence_alert_s``,
  or no state recorded its pid (it is then found by its stream log,
  :func:`runner.dispatcher.live_worker_record`).
  A ``failed`` task is dispatched again, and a second worker would then
  share the first one's worktree, so the task is parked ``possibly_hung``
  instead (:func:`park_live_worker`) and a WARNING names the pid.
  :func:`runner.dispatcher.probe_worker` decides whether the pid is
  still the worker, not a process that was given the pid after the
  worker exited.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import (
    list_state_files,
    load_state,
    state_path_for,
    try_state_write_lock,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import LIVE_WORKER_STOP_REASON, park_live_worker
from claude_task_runner.supervisor.leases import lease_is_live
from claude_task_runner.supervisor.states import SupervisorSnapshot

logger = logging.getLogger(__name__)

ORPHAN_STOP_REASON = "orphaned_by_supervisor_restart"
"""Stop reason recorded on demoted orphan tasks. Surfaces in
``account list`` / ``queue states`` so the operator can tell why a
task's previous run is marked failed (and can grep journals for
this specific phrase to find restarts that orphaned work)."""


@dataclass(frozen=True)
class ParkedWorker:
    """A task parked because its worker still runs, to report
    (:func:`report_park`)."""

    task_id: str
    pid: int
    log_path: str | None
    why: str
    """Completes "worker pid=N is still running ..."."""


_UNADOPTED = "and was not adopted"


def report_park(
    parked: ParkedWorker,
    notify_callback: Callable[[str, str], None] | None,
    event_callback: Callable[[str, dict[str, Any]], None] | None,
) -> None:
    """Tell the operator about a live-worker park: a ``warning`` notify and a
    ``live_worker_parked`` event."""
    if notify_callback is not None:
        notify_callback(
            "warning",
            f"task {parked.task_id}: worker pid={parked.pid} is still running "
            f"{parked.why}; parked possibly_hung, not dispatched again",
        )
    if event_callback is not None:
        event_callback(
            "live_worker_parked",
            {"task_id": parked.task_id, "pid": parked.pid, "log_path": parked.log_path},
        )


def reconcile_orphans(
    queue_dir: Path,
    snapshot: SupervisorSnapshot,
    *,
    adopted_ids: set[str] | None = None,
    record_exited: Callable[[TaskState], bool] | None = None,
) -> tuple[SupervisorSnapshot, list[str], list[ParkedWorker]]:
    """Demote orphan ``"running"`` TaskStates to ``"failed"``.

    Called by ``start_daemon`` once at startup, after the snapshot is
    loaded and before the first tick. Returns a tuple of:

    1. The supervisor snapshot with ``in_flight`` /
       ``in_flight_task_ids`` cleared (those records were the
       previous supervisor's view; this supervisor has its own
       empty slot map), except the records of tasks parked with a live
       worker: they name the account each one runs on, which
       ``supervisor.adoption.ParkedWorkerTracker`` keeps counting.
    2. The list of task IDs whose state was demoted.
    3. A :class:`ParkedWorker` for each running orphan whose recorded
       worker still runs. Such a task is never demoted: it is parked
       ``possibly_hung`` with :data:`LIVE_WORKER_STOP_REASON` and logged at
       WARNING, and the daemon notifies the operator.

    Writes are atomic per TaskState via
    :func:`queue.store.write_state_atomic`, and each state's read and write
    run under its lock (:func:`queue.store.state_write_lock`). A lock that
    cannot be had is logged at ERROR and the state is read and written
    without it: this pass runs once, before any dispatch, and a running
    orphan left as it is would hold its task until the silent-orphan reaper
    parks it. The snapshot is returned
    not persisted — the caller persists it once on the next normal
    tick or sooner.

    Parameters
    ----------
    queue_dir
        The queue root (the same path ``start_daemon`` receives).
    snapshot
        The just-loaded supervisor snapshot. The function returns a
        copy with stale in-flight fields cleared.
    adopted_ids
        Task ids that a prior :func:`supervisor.adoption.adopt_running_workers`
        pass re-attached to this supervisor (ADR-0025). These have a
        live worker and a monitor thread; they are ``"running"`` for a
        legitimate reason and must NOT be demoted. ``None`` / empty set
        (the default, and the only possibility when
        ``[supervisor].adopt_workers`` is off) preserves the historical
        demote-every-running-orphan behaviour.
    record_exited
        Records the run of an orphan whose worker has exited, from its stream log,
        and says whether it did (``supervisor.adoption.record_if_exited``). An orphan
        with a recorded pid and log whose worker is gone is offered to it before it is
        demoted, outside the state's lock, since recording takes that lock. A worker
        can exit after ``finalize_exited_workers`` found it running and before
        adoption looked; without this its finished run would be lost and its work
        done again. ``None`` demotes as before.
    """
    shielded = adopted_ids or set()
    orphan_ids: list[str] = []
    parked: list[ParkedWorker] = []
    for state_path in list_state_files(queue_dir):
        outcome = _locked_reconcile(queue_dir, state_path, shielded, demote=record_exited is None)
        if isinstance(outcome, _Exited):
            assert record_exited is not None  # only returned when demote is False
            if record_exited(outcome.state):
                continue
            outcome = _locked_reconcile(queue_dir, state_path, shielded, demote=True)
        if isinstance(outcome, ParkedWorker):
            parked.append(outcome)
        elif isinstance(outcome, str):
            orphan_ids.append(outcome)

    # Clear the stale in-flight list. The previous supervisor's view
    # of who-was-running-where doesn't apply to this process; our
    # own in_flight_slots will be authoritative going forward, and
    # the orchestrator refreshes the snapshot's in_flight list every
    # tick. A parked live worker's record stays: it is the only record
    # of the account the worker runs on.
    kept = [r for r in snapshot.in_flight if _is_parked(queue_dir, r.task_id)]
    new_snapshot = snapshot.model_copy(
        update={
            "in_flight": kept,
            "in_flight_task_ids": [r.task_id for r in kept],
        }
    )
    return new_snapshot, orphan_ids, parked


@dataclass(frozen=True)
class _Exited:
    """An orphan :func:`_reconcile_one` would demote whose recorded worker has
    exited and left a log: its run may be recorded from the log instead."""

    state: TaskState


def _locked_reconcile(
    queue_dir: Path, state_path: Path, shielded: set[str], *, demote: bool
) -> ParkedWorker | _Exited | str | None:
    """:func:`_reconcile_one` under the state file's lock."""
    with try_state_write_lock(state_path) as lock_exc:
        if lock_exc is not None:
            logger.error(
                "reconcile_orphans: could not lock %s (%s); reconciling it without the lock",
                state_path,
                lock_exc,
            )
        return _reconcile_one(queue_dir, state_path, shielded, demote=demote)


def _reconcile_one(
    queue_dir: Path, state_path: Path, shielded: set[str], *, demote: bool = True
) -> ParkedWorker | _Exited | str | None:
    """:func:`reconcile_orphans` for one state file: the task id when it was
    demoted, its :class:`ParkedWorker` when it was parked with its worker
    still running, ``None`` when it was left as it is. With ``demote`` false,
    an orphan whose recorded worker has exited and left a log is returned as
    :class:`_Exited`, unwritten."""
    try:
        state = load_state(state_path)
    except Exception as exc:
        logger.warning(
            "reconcile_orphans: skipping unparseable state file %s: %s",
            state_path,
            exc,
        )
        return None
    if state.status != "running":
        return None
    if state.task_id in shielded:
        # Adopted by this supervisor — a live worker + monitor thread
        # own it; demoting would orphan the worker and lose the work.
        logger.info(
            "reconcile_orphans: task %s is adopted (live worker); not demoting",
            state.task_id,
        )
        return None
    if lease_is_live(queue_dir, state):
        # No follower records this lease's run (the agent API is off, or its records
        # could not be loaded), and its agent may still run the worker: demoting would
        # let the task be dispatched again beside it.
        logger.warning(
            "reconcile_orphans: task %s runs on a lease an agent may hold, and no run "
            "follows it; left running until its lease is settled",
            state.task_id,
        )
        return None
    live = dispatcher_mod.live_worker_record(state, queue_dir)
    if live is not None:
        if not _park_unadopted(live, state_path):
            return None
        assert live.pid is not None  # live_worker_record records a pid
        return ParkedWorker(live.task_id, live.pid, live.log_path, _UNADOPTED)
    if not demote and state.pid is not None and state.log_path is not None:
        return _Exited(state)
    demoted = state.model_copy(
        update={
            "status": "failed",
            "stop_reason": ORPHAN_STOP_REASON,
            # Leave error=None — this isn't a real failure; the
            # task was working fine when the supervisor died. The
            # next dispatch via session-resume continues from where
            # the conversation left off.
            # The worker is gone: drop its pid and log so the state
            # does not point at it.
            "pid": None,
            "log_path": None,
        }
    )
    try:
        write_state_atomic(demoted, state_path)
    except Exception as exc:
        logger.error(
            "reconcile_orphans: failed to demote orphan %s at %s: %s",
            state.task_id,
            state_path,
            exc,
        )
        return None
    logger.info(
        "reconciled orphan task %s -> failed (session_id=%s, "
        "will resume via plan_next_spawn on next dispatch)",
        state.task_id,
        state.session_id,
    )
    return state.task_id


def _is_parked(queue_dir: Path, task_id: str) -> bool:
    """Whether ``task_id``'s state is parked with a live worker on record."""
    try:
        return dispatcher_mod.is_parked_live_worker(load_state(state_path_for(queue_dir, task_id)))
    except Exception:
        return False


def _park_unadopted(state: TaskState, state_path: Path) -> bool:
    """Park a running orphan whose worker still runs, with a WARNING.
    ``False`` when the state could not be written."""
    parked = park_live_worker(state, why=f"{_UNADOPTED} by this supervisor")
    try:
        write_state_atomic(parked, state_path)
    except Exception as exc:
        logger.error(
            "reconcile_orphans: failed to park task %s, whose worker pid=%s is still "
            "running, at %s: %s",
            state.task_id,
            state.pid,
            state_path,
            exc,
        )
        return False
    logger.warning(
        "reconcile_orphans: task %s's worker pid=%s is still running and was not "
        "adopted; parked possibly_hung (stop_reason=%s), not failed, so it is not "
        "dispatched a second time (log=%s)",
        state.task_id,
        state.pid,
        LIVE_WORKER_STOP_REASON,
        state.log_path,
    )
    return True


__all__ = [
    "LIVE_WORKER_STOP_REASON",
    "ORPHAN_STOP_REASON",
    "ParkedWorker",
    "park_live_worker",
    "reconcile_orphans",
    "report_park",
]
