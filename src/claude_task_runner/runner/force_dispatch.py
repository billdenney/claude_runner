"""Operator override for "dispatch this task NOW, ignore the throttle."

The supervisor's normal dispatch path is gated by the 5h / weekly
throttle bands (:func:`supervisor.state_machine.step`) and the
priority sort in :func:`runner.orchestrator.tick_dispatch`. Force-
dispatch bypasses both: a single task identified by ``task_id`` is
dispatched on the next supervisor tick (or synchronously, when the
supervisor is not running) regardless of the supervisor's current
state vertex.

Two-phase protocol so the CLI is safe to invoke against a live
supervisor (no race with the supervisor's own dispatch loop):

1. The CLI calls :func:`write_request`, dropping a JSON file at
   ``<queue>/.claude_task_runner/force_dispatch/<task_id>.req``.
2. The supervisor's tick loop calls :func:`tick_consume` BEFORE the
   throttle gate. It scans the request directory, revalidates each
   task (still in ``todo/``, still in a dispatchable status, not
   already in-flight, (model, effort) accepted, ``requires``
   satisfied), waits for a free slot (:func:`_no_free_slot`) unless the
   request was written with ``allow_over_limit=True``, and spawns exactly the same
   per-task dispatch thread the orchestrator does.

The bypass is scoped to the THROTTLE. The ADR-0030 ``requires`` gate is
still enforced on both paths: those elements are mechanical preconditions
on the run's inputs, so forcing past one only buys a worker that discovers
the missing file and exits. So is the ADR-0010 effort gate: a (model,
effort) pair ``[effort_levels]`` rejects is an authoring error to fix, not
a throttle to override.

For the "no supervisor running" case (CLI smoke tests, local
fixture-queue debugging), :func:`dispatch_synchronously` runs one
attempt in-process. There is no race because the host-wide lock
isn't held by anyone else.

Request files persist across ticks when there is no free slot
and ``allow_over_limit=False``: the supervisor declines, leaves the
file in place, and tries again on the next tick. Operators wanting
the request to evaporate on capacity-decline must remove it manually.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from claude_task_runner.atomic_file import temp_file_beside, write_atomic
from claude_task_runner.backends.base import Refusal
from claude_task_runner.backends.registry import BackendLoadError
from claude_task_runner.backends.routing import (
    SessionRun,
    account_filters,
    backend_of,
    backend_serving,
    is_effort_refusal,
    request_refusal,
)
from claude_task_runner.config.loader import AccountResolution, resolve_accounts
from claude_task_runner.queue.schema import ProviderRefusal, Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    load_task,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import readiness
from claude_task_runner.runner.account_dispatch import account_in_flight_count, dispatch_headroom
from claude_task_runner.runner.in_flight import DispatchSlot, to_in_flight_records
from claude_task_runner.runner.preamble import resume_preamble, worker_preamble
from claude_task_runner.runner.session import SessionLookupError, plan_next_spawn
from claude_task_runner.runner.spawn_gate import SpawnGate, StopRequested
from claude_task_runner.supervisor.states import InFlightRecord

if TYPE_CHECKING:
    from claude_task_runner.clock import Clock
    from claude_task_runner.config.schema import ResolvedAccount, Settings
    from claude_task_runner.runner.orchestrator import ParkCallback
    from claude_task_runner.supervisor.leases import LeaseTable

logger = logging.getLogger(__name__)


class ForceDispatchError(RuntimeError):
    """Raised when a force-dispatch precondition fails.

    Reasons: task YAML missing from ``todo/``, task already in a
    non-dispatchable status (``running``, ``awaiting_sidecar``,
    ``completed``, ``failed_circuit_breaker``), a (model, effort) pair
    ``[effort_levels]`` rejects (ADR-0010), an unmet ADR-0030
    ``requires`` element, or, in the synchronous path, ``claude`` is
    not on PATH.
    """


@dataclass(frozen=True)
class ForceDispatchRequest:
    """Parsed representation of a ``.req`` file under ``force_dispatch/``."""

    task_id: str
    requested_at: datetime
    allow_over_limit: bool = False
    allow_live_worker: bool = False
    """Dispatch even though a worker of the task still runs
    (``queue force-dispatch --allow-live-worker``)."""
    refiles: int = 0
    """How many times in a row the request was filed again after its start
    was refused (:func:`_refile`); an operator's request has none."""


FORCE_DISPATCHABLE = frozenset({None, "pending", "failed", "deferred"})
"""The statuses a task may have (``None``: no state file) to be
force-dispatched. Anything else means the supervisor (or the dispatcher)
is already operating on the task, or it is finished, and a force would
overlap. A ``deferred`` task is accepted, skipping its cooldown: that is
how an operator retries one at once after fixing what parked it, such as
a worker that could not be started."""


def unstarted_reason(queue_dir: Path, task_id: str, *, since: datetime) -> str | None:
    """Why a dispatch at or after ``since`` could not start ``task_id``'s
    worker (its ``deferred_reason``), or ``None`` when none did."""
    try:
        state = load_state_or_none(queue_dir, task_id)
    except ForceDispatchError:
        return None
    if (
        state is None
        or state.status != "deferred"
        or state.stop_reason != dispatcher_mod.UNSTARTABLE_STOP_REASON
        or state.last_finished_at is None
        or state.last_finished_at < since
    ):
        return None
    return state.deferred_reason


def force_dispatch_dir(queue_dir: Path) -> Path:
    """Resolve ``<queue>/.claude_task_runner/force_dispatch/`` (no mkdir)."""
    return queue_dir / ".claude_task_runner" / "force_dispatch"


def request_path(queue_dir: Path, task_id: str) -> Path:
    """Conventional path of a force-dispatch request file for ``task_id``."""
    return force_dispatch_dir(queue_dir) / f"{task_id}.req"


def write_request(
    queue_dir: Path,
    task_id: str,
    *,
    allow_over_limit: bool = False,
    allow_live_worker: bool = False,
    clock: Clock | None = None,
    requested_at: datetime | None = None,
    refiles: int = 0,
    exclusive: bool = False,
) -> Path:
    """Atomically write a force-dispatch request file for ``task_id``.

    Overwrites any existing request for the same task id. Creates
    parent directories as needed. Returns the file path. The supervisor
    consumes the request on its next tick (see :func:`tick_consume`).
    ``requested_at`` keeps a re-filed request's place in the order; the
    clock's now when ``None``. ``exclusive`` writes it only where no request
    is on file, and raises :class:`FileExistsError` otherwise.
    """
    from claude_task_runner.clock import RealClock

    now = requested_at if requested_at is not None else (clock or RealClock()).now()
    fd_dir = force_dispatch_dir(queue_dir)
    fd_dir.mkdir(parents=True, exist_ok=True)
    target = request_path(queue_dir, task_id)
    payload = {
        "task_id": task_id,
        "requested_at": now.isoformat(),
        "allow_over_limit": bool(allow_over_limit),
        "allow_live_worker": bool(allow_live_worker),
        "refiles": refiles,
    }
    if not exclusive:
        write_atomic(target, lambda out: json.dump(payload, out))
        return target
    with temp_file_beside(target) as tmp:
        json.dump(payload, tmp)
    tmp_path = Path(tmp.name)
    try:
        os.link(tmp_path, target)  # fails where a request is on file
    finally:
        tmp_path.unlink(missing_ok=True)
    return target


def _parse_request_file(path: Path) -> ForceDispatchRequest | None:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        # ValueError: JSONDecodeError, text that is not UTF-8, and the bare
        # one json raises for an integer past the interpreter's digit limit.
        logger.warning("force-dispatch: cannot parse request %s: %s", path, exc)
        return None
    try:
        return ForceDispatchRequest(
            task_id=str(data["task_id"]),
            requested_at=datetime.fromisoformat(str(data["requested_at"])),
            allow_over_limit=bool(data.get("allow_over_limit", False)),
            allow_live_worker=bool(data.get("allow_live_worker", False)),
            refiles=int(data.get("refiles", 0)),
        )
    except (KeyError, ValueError, TypeError) as exc:
        logger.warning("force-dispatch: malformed request %s: %s", path, exc)
        return None


def list_requests(queue_dir: Path) -> list[ForceDispatchRequest]:
    """Return parsed requests sorted oldest-first by ``requested_at``."""
    out: list[ForceDispatchRequest] = []
    fd_dir = force_dispatch_dir(queue_dir)
    if not fd_dir.exists():
        return out
    for path in sorted(fd_dir.glob("*.req")):
        req = _parse_request_file(path)
        if req is not None:
            out.append(req)
    out.sort(key=lambda r: r.requested_at)
    return out


def consume_request(queue_dir: Path, task_id: str) -> None:
    """Delete the request file for ``task_id``. Idempotent."""
    path = request_path(queue_dir, task_id)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def load_state_or_none(queue_dir: Path, task_id: str) -> TaskState | None:
    """Load the task's state YAML, or ``None`` when it legitimately doesn't exist.

    A *missing* state file is normal (the task was never dispatched) and
    returns ``None``. A *corrupt* state file is NOT treated as "no prior
    state": silently swallowing a parse error here would let a completed
    or in-flight task be re-dispatched (the status check downstream reads
    ``None`` as dispatchable). Parse/read errors are logged and re-raised
    as :class:`ForceDispatchError` so the corruption surfaces to the
    operator instead of being papered over.
    """
    state_path = state_path_for(queue_dir, task_id)
    if not state_path.exists():
        # Legitimately no prior state — the task hasn't been dispatched.
        return None
    try:
        return load_state(state_path)
    except Exception as exc:
        # The file exists but could not be read/parsed (truncated write,
        # disk corruption, schema drift). ``load_state`` wraps a vanished
        # file as ``QueueIOError(FileNotFoundError)``; a genuine TOCTOU
        # disappearance is still "no prior state".
        if not state_path.exists():
            return None
        logger.error(
            "force-dispatch %s: state YAML %s is unreadable/corrupt (%s); "
            "refusing to treat as 'no prior state'",
            task_id,
            state_path,
            exc,
        )
        raise ForceDispatchError(
            f"task {task_id} state YAML is unreadable/corrupt: {state_path} ({exc})"
        ) from exc


def live_worker_of(queue_dir: Path, task_id: str, state: TaskState | None) -> TaskState | None:
    """``task_id``'s state with its still-running worker on record, or
    ``None`` (:func:`runner.dispatcher.live_worker_record`)."""
    return dispatcher_mod.live_worker_record(state or TaskState(task_id=task_id), queue_dir)


def parked_worker_message(state: TaskState) -> str:
    """Why force-dispatch refuses a task parked with its live worker, and how
    the operator releases it. ``--allow-live-worker`` does not apply."""
    return (
        f"task {state.task_id}: its worker pid={state.pid} is still running, parked "
        f"possibly_hung ({dispatcher_mod.LIVE_WORKER_STOP_REASON}); a second worker would "
        "share its worktree. It is released, and its run recorded, when it exits or "
        f"reaches its duration cap; to release it sooner, kill -TERM -{state.pid} (its "
        "process group) and the supervisor records the run within a tick"
    )


def live_worker_message(live: TaskState) -> str:
    """Why force-dispatch refuses ``live``'s task."""
    return (
        f"task {live.task_id}: its worker pid={live.pid} is still running "
        f"(log={live.log_path}); a second worker would share its worktree. "
        "Pass --allow-live-worker to dispatch anyway"
    )


def _no_free_slot(
    accounts: list[ResolvedAccount],
    in_flight: Sequence[InFlightRecord],
    configured: int | None,
) -> bool:
    """Whether a force-dispatch without ``allow_over_limit`` must wait.

    An explicit ``[concurrency].max_concurrency`` is the gate, compared
    with every in-flight task. Without one, the request waits until some
    account has a free slot under its own ``max_concurrency``
    (:func:`runner.account_dispatch.dispatch_headroom`). Either way it is
    not the warm-up cap. :func:`_pick_account` then chooses the account.
    ``in_flight`` holds the parked live workers' records too, as the
    tick's own count does.
    """
    if configured is not None:
        return len(in_flight) >= configured
    return dispatch_headroom(accounts, in_flight, None) == 0


@dataclass(frozen=True)
class _AccountPick:
    """The account a force-dispatch goes to, or why it goes nowhere."""

    account: ResolvedAccount | None
    reason: str = ""
    drop: bool = False
    """When no account was picked: whether the request can never go through
    as it stands (drop it) rather than later (leave it for a later tick)."""


def _pick_account(
    task: Task,
    affined: str | None,
    resolution: AccountResolution,
    in_flight: Sequence[InFlightRecord] = (),
    settings: Settings | None = None,
    session: SessionRun | None = None,
    refused: Sequence[ProviderRefusal] = (),
) -> _AccountPick:
    """Session affinity, then ``task.account`` pinning, then a free account.

    An unbound request goes to the first account, in declaration order,
    with a free slot under its own ``max_concurrency`` given ``in_flight``,
    and to the first account when none has one (which only
    ``--over-limit`` or an explicit ``[concurrency].max_concurrency``
    lets through). Force bypasses throttling and pauses, not the caps.

    An account whose ``runner-account.toml`` does not load takes no tasks,
    forced or not: a request affined or pinned to one waits for the file to
    be fixed rather than going elsewhere, and with no account loaded at all
    every request waits. A session host no longer in ``[[accounts]]`` is
    dropped with the ``queue restart-fresh`` hint (ADR-0024). A pin to an
    unknown account falls through to the unbound choice.

    With ``settings`` and a queue that has an account on a backend other than
    ``claude`` (ADR-0045), an account that may not take the task (its backend does
    not serve the model or effort, the model draws on another pool, a capability the
    task needs is missing) is never picked, and an affinity or a pin that names one
    is declined with the reason; the unbound choice takes the first account that may,
    in ``[dispatch].backend_order``. Force bypasses throttling and pauses, not
    eligibility: a request for a task that the first free account's backend would
    refuse goes to one that serves it.
    """
    by_name = {acct.name: acct for acct in resolution.accounts}
    broken = {b.name: b for b in resolution.broken}
    serves, rank = (
        account_filters(task, settings, session=session, refused=refused)
        if settings is not None
        else (None, None)
    )
    if serves is not None:
        # The account the request is bound to: the session's host account, whose session
        # only it can resume, else the task's pin. A pin is ignored while an affinity holds
        # (ADR-0024), so it is not asked about then.
        bound = affined if affined is not None else task.account
        if bound in by_name and (why := serves(by_name[bound])) is not None:
            return _AccountPick(None, f"account {bound!r} cannot take this task: {why}")
    if affined is not None:
        if affined in broken:
            return _AccountPick(
                None,
                f"session host account {affined!r} takes no tasks until this is fixed: "
                f"{broken[affined].error}",
            )
        if affined not in by_name:
            return _AccountPick(
                None,
                f"session affined to {affined!r} which is not in [[accounts]]; run "
                f"`queue restart-fresh {task.id}` to clear the session and dispatch fresh",
                drop=True,
            )
        return _AccountPick(by_name[affined])
    if task.account is not None and task.account in broken:
        return _AccountPick(
            None,
            f"pinned account {task.account!r} takes no tasks until this is fixed: "
            f"{broken[task.account].error}",
        )
    if task.account is not None and task.account in by_name:
        return _AccountPick(by_name[task.account])
    if not by_name:
        return _AccountPick(None, "no account can take tasks")
    in_flight = list(in_flight)
    candidates = list(by_name.values())
    if serves is not None:
        reasons = {a.name: serves(a) for a in candidates}
        candidates = [a for a in candidates if reasons[a.name] is None]
        if not candidates:
            return _AccountPick(
                None,
                "no account can take this task: "
                + "; ".join(f"{name}: {why}" for name, why in reasons.items()),
            )
        if rank is not None:
            candidates.sort(key=rank)
    for acct in candidates:
        if account_in_flight_count(acct.name, in_flight) < acct.policy.concurrency.max_concurrency:
            return _AccountPick(acct)
    return _AccountPick(candidates[0])


def tick_consume(
    *,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    in_flight_slots: dict[str, DispatchSlot],
    claude_executable: str = "claude",
    spawn_gate: SpawnGate | None = None,
    prior_in_flight: Sequence[InFlightRecord] = (),
    on_park: ParkCallback | None = None,
    lease_table: LeaseTable | None = None,
) -> int:
    """Drain the force-dispatch request queue; return tasks actually dispatched.

    Invoked at the top of each supervisor tick, BEFORE the throttle gate
    in :func:`runner.orchestrator.tick_dispatch`. Requests whose task is
    no longer dispatchable (deleted, completed, in-flight elsewhere) are
    consumed and dropped. Requests that hit the concurrency cap are left
    in place for the next tick unless ``allow_over_limit`` was set.

    Force-dispatched tasks honour ``task.account`` pinning when set;
    otherwise they route to the first configured account that exists.
    ``spawn_gate``, ``on_park`` and ``lease_table`` go to each dispatch thread, as in
    :func:`runner.orchestrator.tick_dispatch`. Once ``spawn_gate`` says the supervisor
    is stopping, no request is consumed and the rest stay for the next supervisor.

    ``prior_in_flight`` is the in-flight list the last tick persisted
    (``SupervisorSnapshot.in_flight``). Its records for tasks with no slot
    in ``in_flight_slots`` are the parked live workers that tick held
    (:class:`supervisor.adoption.ParkedWorkerTracker`); they count against
    their accounts in the free-slot check and the account pick, so a
    force-dispatch cannot take an account past its cap by them.
    """
    requests = list_requests(queue_dir)
    if not requests:
        return 0
    held = [r for r in prior_in_flight if r.task_id not in in_flight_slots]

    resolution = resolve_accounts(settings)
    accounts = list(resolution.accounts)

    dispatched = 0
    configured = settings.concurrency.max_concurrency

    for req in requests:
        if spawn_gate is not None and spawn_gate.stopping():
            # Left in place for the next supervisor, like a request with no free slot.
            logger.info("force-dispatch: the supervisor is stopping; leaving the requests")
            break
        task_path = task_path_for(queue_dir, req.task_id)
        if not task_path.exists():
            logger.warning(
                "force-dispatch %s: task YAML missing from todo/; dropping request",
                req.task_id,
            )
            consume_request(queue_dir, req.task_id)
            continue
        try:
            task = load_task(task_path)
        except Exception as exc:
            logger.warning(
                "force-dispatch %s: task YAML unparseable (%s); dropping request",
                req.task_id,
                exc,
            )
            consume_request(queue_dir, req.task_id)
            continue

        slot = in_flight_slots.get(task.id)
        if slot is not None and (not slot.thread.is_alive() or slot.refiled.is_set()):
            # Its dispatch ended, or its start was refused and it filed this
            # request again (or a newer one stands): the request is not that
            # dispatch's, so it waits for the slot to be freed (by this tick's
            # reap, or the next once the thread has ended) instead of being
            # dropped as already in flight.
            logger.info(
                "force-dispatch %s: its last dispatch has ended; leaving request until its "
                "slot is freed",
                task.id,
            )
            continue
        if slot is not None:
            logger.info(
                "force-dispatch %s: already in-flight; consuming request",
                task.id,
            )
            consume_request(queue_dir, task.id)
            continue

        try:
            state = load_state_or_none(queue_dir, task.id)
        except ForceDispatchError as exc:
            # Corrupt state YAML: we cannot tell whether the task is
            # already running/completed, so we must NOT dispatch. Leave
            # the request in place (do not consume) so the operator can
            # repair the state and the task is retried next tick rather
            # than silently re-dispatched.
            logger.error(
                "force-dispatch %s: %s; leaving request for operator repair",
                task.id,
                exc,
            )
            continue
        status = state.status if state is not None else None
        if state is not None and dispatcher_mod.is_parked_live_worker(state):
            logger.warning("force-dispatch: %s; dropping request", parked_worker_message(state))
            consume_request(queue_dir, task.id)
            continue
        if status not in FORCE_DISPATCHABLE:
            logger.warning(
                "force-dispatch %s: status %s is not dispatchable; dropping request",
                task.id,
                status,
            )
            consume_request(queue_dir, task.id)
            continue

        # A worker of the task still runs: a second one in its worktree
        # would corrupt the branch. Force overrides the throttle, not this,
        # unless the operator asked (--allow-live-worker).
        live = live_worker_of(queue_dir, task.id, state)
        if live is not None and not req.allow_live_worker:
            logger.warning(
                "force-dispatch %s: its worker pid=%s is still running (log=%s); dropping "
                "request — pass --allow-live-worker to dispatch beside it",
                task.id,
                live.pid,
                live.log_path,
            )
            consume_request(queue_dir, task.id)
            continue

        # Effort gate (ADR-0010). A (model, effort) pair that no account's
        # backend serves (for claude, one [effort_levels] rejects) is an
        # authoring error, not a throttle, so force does not override it. Drop
        # the request like the readiness branch below; the selector parks the
        # task as `deferred` with the same message, and un-parks it once the
        # task or [effort_levels] is fixed.
        refusal = request_refusal(task, settings)
        if refusal is not None:
            logger.warning(
                "force-dispatch %s: %s; dropping request — "
                "force overrides the throttle, not the task's configuration",
                task.id,
                f"invalid effort ({refusal.detail})" if is_effort_refusal(refusal) else refusal,
            )
            consume_request(queue_dir, task.id)
            continue

        # Mechanical readiness (ADR-0030). Force-dispatch bypasses the
        # THROTTLE — that is its whole purpose — but a `requires` element is
        # not a throttle: it says the input this run reads is not on disk.
        # Forcing past it spawns a worker that can only discover the gap and
        # exit, which is exactly the dispatch/re-file loop the gate exists to
        # prevent. Drop the request (matching the not-dispatchable branch
        # above) and name the missing element, so the operator sees WHY their
        # force did not fire. Once the element appears the ordinary selector
        # admits the task on the next tick without a second force.
        unmet_reqs = readiness.unmet_requirements(task, queue_dir)
        if unmet_reqs:
            logger.warning(
                "force-dispatch %s: %d unmet readiness requirement(s) "
                "(%s); dropping request — force overrides the throttle, "
                "not a missing input",
                task.id,
                len(unmet_reqs),
                "; ".join(unmet_reqs),
            )
            consume_request(queue_dir, task.id)
            continue

        # With no account loaded there is no slot to wait for;
        # _pick_account below says so.
        in_flight = [*to_in_flight_records(in_flight_slots), *held]
        if accounts and not req.allow_over_limit and _no_free_slot(accounts, in_flight, configured):
            logger.warning(
                "force-dispatch %s: no free slot (in-flight=%d, %s); leaving request",
                task.id,
                len(in_flight),
                "every account at its own max_concurrency"
                if configured is None
                else f"[concurrency].max_concurrency={configured}",
            )
            continue

        # Pick the account. Force-dispatch deliberately bypasses
        # choose_account's eligibility filter (that's the point of
        # "force"), so a paused or throttled account still gets the
        # task — the operator opted in. Account selection precedence:
        #
        #   1. Session affinity (ADR-0024). When the task has a
        #      session_id, it MUST resume on the host account —
        #      sessions are namespaced by CLAUDE_CONFIG_DIR, so
        #      dispatching to a different account produces a 0.85s
        #      ``No conversation found with session ID`` error.
        #      ``--over-limit`` is a throttle bypass; it is NOT a
        #      bypass of this correctness invariant. If the host
        #      account is no longer configured, drop the request and
        #      tell the operator to run ``queue restart-fresh`` so
        #      the next dispatch starts a fresh session.
        #   2. Task.account pinning when present and known.
        #   3. First configured account (fallback).
        #   An account that cannot take tasks (a runner-account.toml that
        #   does not load, say) takes none, forced or not (ADR-0035): a
        #   request bound to one waits.
        affined = state.session_host_account() if state is not None else None
        pick = _pick_account(
            task,
            affined,
            resolution,
            in_flight,
            settings,
            session=SessionRun.of(state),
            refused=state.provider_refusals if state is not None else (),
        )
        if pick.account is None:
            if pick.drop:
                logger.warning("force-dispatch %s: %s; dropping request", task.id, pick.reason)
                consume_request(queue_dir, task.id)
            else:
                logger.warning("force-dispatch %s: %s; leaving request", task.id, pick.reason)
            continue
        picked = pick.account

        refiled = threading.Event()
        on_stop = functools.partial(
            _refile,
            queue_dir,
            req,
            refiled,
            settings.dispatch.force_dispatch_max_refiles,
            counted=False,
        )
        if spawn_gate is not None:
            # Held until the thread's dispatch enters the gate or settles the request,
            # so a stop meanwhile files it again instead of losing it.
            try:
                spawn_gate.claim(task.id, on_stop)
            except StopRequested:
                logger.info("force-dispatch: the supervisor is stopping; leaving the requests")
                break
        try:
            consume_request(queue_dir, task.id)
        except BaseException:
            # The request is still on file: nothing to file again, and no thread to
            # settle the claim.
            if spawn_gate is not None:
                spawn_gate.release_claim(task.id)
            raise
        try:
            _spawn_dispatch_thread(
                task=task,
                queue_dir=queue_dir,
                settings=settings,
                clock=clock,
                claude_executable=claude_executable,
                in_flight_slots=in_flight_slots,
                claude_config_dir=picked.config_dir,
                linux_user=picked.linux_user,
                account=picked.name,
                spawn_gate=spawn_gate,
                allow_live_worker=req.allow_live_worker,
                on_park=on_park,
                lease_table=lease_table,
                on_start_refused=functools.partial(
                    _refile, queue_dir, req, refiled, settings.dispatch.force_dispatch_max_refiles
                ),
                on_stopped=on_stop,
                refiled=refiled,
            )
        except BaseException:
            # No thread runs to settle the request: file it again here.
            if spawn_gate is not None:
                spawn_gate.release_claim(task.id)
            on_stop()
            raise
        dispatched += 1

    return dispatched


def _refile(
    queue_dir: Path,
    req: ForceDispatchRequest,
    refiled: threading.Event,
    max_refiles: int,
    *,
    counted: bool = True,
) -> None:
    """File ``req`` again, in its place in the order, after its dispatch refused
    to start (:class:`runner.dispatcher.StartRefused`): the request was consumed
    when the dispatch thread was spawned, and the operator's force still
    stands.

    ``refiled`` (the slot's :attr:`runner.in_flight.DispatchSlot.refiled`) is
    set first, so a force-dispatch pass that finds the request while this
    thread still runs keeps it. A request the operator filed meanwhile wins
    and is left as it is. After ``max_refiles`` re-files in a row the request
    is dropped with an ERROR: a start refused every time (a pre-dispatch hook
    that writes its own task's state, say) would run the hook every tick for
    ever. A request that cannot be written is logged at ERROR.

    ``counted`` false files it again for a stop (the supervisor stopped before the
    dispatch started, :mod:`runner.spawn_gate`): that says nothing about the task,
    so it neither counts toward ``max_refiles`` nor is dropped by it."""
    refiles = req.refiles + 1 if counted else req.refiles
    if counted and req.refiles >= max_refiles:
        logger.error(
            "force-dispatch %s: its start was refused %d time(s) in a row, as its state "
            "changed under each dispatch (a pre-dispatch hook that writes its own task's "
            "state does that); request dropped, run queue force-dispatch again once that "
            "is fixed",
            req.task_id,
            req.refiles + 1,
        )
        return
    refiled.set()
    try:
        write_request(
            queue_dir,
            req.task_id,
            allow_over_limit=req.allow_over_limit,
            allow_live_worker=req.allow_live_worker,
            requested_at=req.requested_at,
            refiles=refiles,
            exclusive=True,
        )
    except FileExistsError:
        logger.info(
            "force-dispatch %s: its start was refused; a newer request is on file and stands",
            req.task_id,
        )
        return
    except OSError as exc:
        logger.error(
            "force-dispatch %s: its start was refused and its request could not be filed "
            "again (%s); run queue force-dispatch again",
            req.task_id,
            exc,
        )
        return
    if not counted:
        logger.info(
            "force-dispatch %s: the supervisor stopped before its dispatch started; request "
            "filed again for the next supervisor",
            req.task_id,
        )
        return
    logger.info(
        "force-dispatch %s: its start was refused; request filed again (%d of %d)",
        req.task_id,
        refiles,
        max_refiles,
    )


def _spawn_dispatch_thread(
    *,
    task: Task,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    claude_executable: str,
    in_flight_slots: dict[str, DispatchSlot],
    claude_config_dir: str,
    linux_user: str | None,
    account: str,
    spawn_gate: SpawnGate | None = None,
    allow_live_worker: bool = False,
    on_park: ParkCallback | None = None,
    lease_table: LeaseTable | None = None,
    on_start_refused: Callable[[], None] | None = None,
    on_stopped: Callable[[], None] | None = None,
    refiled: threading.Event | None = None,
) -> None:
    """Spawn the same shape of dispatch thread the orchestrator does.
    ``on_start_refused`` goes to the thread
    (:func:`runner.orchestrator._dispatch_one_safely`), and ``refiled``, the
    event it sets, to the slot (:attr:`runner.in_flight.DispatchSlot.refiled`)."""
    # Local import to avoid a circular dependency at module-load time:
    # orchestrator imports nothing from force_dispatch, but we import
    # the orchestrator's private dispatch worker to keep the spawn /
    # dispatch / reap shape identical.
    from claude_task_runner.runner.orchestrator import _dispatch_one_safely

    thread = threading.Thread(
        target=_dispatch_one_safely,
        args=(
            task,
            queue_dir,
            settings,
            clock,
            claude_executable,
            claude_config_dir,
            linux_user,
            account,
        ),
        kwargs={
            "spawn_gate": spawn_gate,
            "allow_live_worker": allow_live_worker,
            "on_park": on_park,
            "lease_table": lease_table,
            "on_start_refused": on_start_refused,
            "on_stopped": on_stopped,
        },
        name=f"force-dispatch-{task.id}",
        # ADR-0025: match the orchestrator's thread lifetime — daemon when
        # adoption is on so a fast stop need not join the (file-backed,
        # restart-survivable) worker; non-daemon otherwise so the
        # graceful-drain stop joins it as before. A lease's worker runs on
        # its agent, and the next supervisor follows the lease (ADR-0048).
        daemon=bool(getattr(getattr(settings, "supervisor", None), "adopt_workers", False))
        or settings.agent_of(account) is not None,
    )
    thread.start()
    in_flight_slots[task.id] = DispatchSlot(
        task_id=task.id,
        account=account,
        started_at=clock.now(),
        thread=thread,
        refiled=refiled if refiled is not None else threading.Event(),
    )
    logger.info(
        "force-dispatched task %s via account=%s (in_flight=%d)",
        task.id,
        account,
        len(in_flight_slots),
    )


def dispatch_synchronously(
    *,
    task_id: str,
    queue_dir: Path,
    settings: Settings,
    clock: Clock,
    claude_executable: str = "claude",
    allow_live_worker: bool = False,
) -> TaskState:
    """Run one dispatch attempt for ``task_id`` in-process; return final state.

    Used by the CLI when no supervisor is running. There is no race
    because the host-wide lock isn't held by anyone else, and we don't
    write a request file at all. The pre-dispatch hook runs (same as a
    normal dispatch). Throttle gates are skipped — that is the whole
    point of force-dispatch.
    """
    queue_runtime_dir(queue_dir)
    task_path = task_path_for(queue_dir, task_id)
    if not task_path.exists():
        raise ForceDispatchError(f"task YAML not in todo/: {task_path}")
    try:
        task = load_task(task_path)
    except Exception as exc:
        raise ForceDispatchError(f"cannot parse task {task_id}: {exc}") from exc

    state = load_state_or_none(queue_dir, task.id) or TaskState(task_id=task.id)
    if dispatcher_mod.is_parked_live_worker(state):
        raise ForceDispatchError(parked_worker_message(state))
    if state.status not in FORCE_DISPATCHABLE:
        raise ForceDispatchError(f"task {task.id} status={state.status!r} is not dispatchable")
    live = live_worker_of(queue_dir, task.id, state)
    if live is not None and not allow_live_worker:
        raise ForceDispatchError(live_worker_message(live))

    # ADR-0010, same reasoning as tick_consume: force overrides the throttle,
    # not a (model, effort) pair no account's backend serves.
    refusal = request_refusal(task, settings)
    if refusal is not None:
        if is_effort_refusal(refusal):
            raise ForceDispatchError(f"task {task.id} has an invalid effort: {refusal.detail}")
        raise ForceDispatchError(f"task {task.id}: {refusal}")

    # ADR-0030, same reasoning as tick_consume: force overrides the throttle,
    # not a missing input. Raising (rather than dispatching into a guaranteed
    # no-op run) tells the CLI operator exactly which element to place.
    unmet_reqs = readiness.unmet_requirements(task, queue_dir)
    if unmet_reqs:
        raise ForceDispatchError(
            f"task {task.id} has {len(unmet_reqs)} unmet readiness "
            f"requirement(s): {'; '.join(unmet_reqs)}"
        )

    # ADR-0024: session affinity wins over task.account pinning when
    # both are set. A session opened on account X is invisible to
    # claude running with account Y's CLAUDE_CONFIG_DIR, so this is
    # a correctness gate, not a policy choice.
    session = SessionRun.of(state)
    pick = _pick_account(
        task,
        state.session_host_account(),
        resolve_accounts(settings),
        settings=settings,
        session=session,
        refused=state.provider_refusals,
    )
    if pick.account is None:
        raise ForceDispatchError(f"task {task.id}: {pick.reason}")
    picked = pick.account

    try:
        backend = backend_of(settings, picked.name)
    except BackendLoadError as exc:
        raise ForceDispatchError(f"task {task.id}: {exc}") from exc
    if backend.name != "claude":
        # The caller's executable is ``[claude].executable`` (or a test's shim);
        # another backend is started from its own settings.
        claude_executable = backend.default_executable(settings)
    served = backend_serving(
        task,
        backend,
        settings,
        pool=picked.pool,
        config_dir=picked.config_dir,
        session=session if session is not None and session.account == picked.name else None,
        refused=state.provider_refusals,
    )
    if isinstance(served, Refusal):
        raise ForceDispatchError(f"task {task.id}: {served}")

    try:
        plan = plan_next_spawn(
            task,
            state,
            settings=settings.session,
            session_exists=lambda session_id: backend.session_exists(
                session_id, picked.config_dir, picked.linux_user
            ),
            preamble=worker_preamble(settings.dispatch),
            resume_preamble=resume_preamble(settings.dispatch),
        )
    except SessionLookupError as exc:
        raise ForceDispatchError(f"task {task.id}: {exc}") from exc
    outcome = dispatcher_mod.dispatch(
        task=task,
        state=state,
        plan=plan,
        queue_dir=queue_dir,
        clock=clock,
        settings_caps=settings.task_caps,
        settings_hooks=settings.hooks,
        settings_failure_classifier=settings.failure_classifier,
        # As the supervisor's dispatch thread passes it: without it a forced dispatch has no
        # ADR-0033 terminal-close auto-gating and no --add-dir auto-detection from the prompt.
        settings_dispatch=settings.dispatch,
        claude_executable=claude_executable,
        claude_config_dir=picked.config_dir,
        linux_user=picked.linux_user,
        account=picked.name,
        backend=backend,
        backend_settings=settings,
        resolution=served.resolution,
        asked=served,
    )
    return outcome.new_state
