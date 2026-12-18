"""Dispatch through a worker agent's lease (ADR-0048).

An account that an agent serves (``[[agents]]``) has its workers run by that agent, as
the account's own user, on a lease from the supervisor's :class:`LeaseTable`. The
attempt is prepared as :func:`runner.dispatcher.dispatch` prepares one (the account's
checks, the pre-dispatch hook, the HEAD snapshot and the worker's command line) and
recorded as it records one (the run, the guard check, the output-evidence gates, the
post-dispatch hook). In between, the dispatch thread puts the attempt on offer, and
once the agent has taken it, follows the lease:

* the worker's stream lines, which the agent sends with each renewal, are appended to
  the attempt's stdout log and read by the dispatch loop, which meets the caps on them
  as it does for a worker of its own; a cap asks the agent to stop the worker
  (``cap_reached`` in the answer to its next renewal);
* the worker's result, then the agent's push report, end the lease; the push's commit
  counts as pushed in the output-evidence gate, since the agent pushed it from a copy
  of the workspace;
* a lease that ends with no result (given back, or expired) fails the run as
  :data:`runner.dispatcher.LEASE_ENDED_STOP_REASON`.

A supervisor that restarts reloads its leases (:meth:`LeaseTable.load`) and follows
each one still live with :func:`follow_lease`, from the stdout log so far.

No worker of the lease path has a pid on record: the reapers and adoption leave a task
whose lease is live alone (:func:`supervisor.leases.lease_is_live`).
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from claude_task_runner.agent.protocol import PushRequest, RenewStatus, ResultRequest
from claude_task_runner.backends.base import Backend, ModelResolution
from claude_task_runner.clock import Clock
from claude_task_runner.config.schema import (
    DispatchSettings,
    FailureClassifierSettings,
    HookSettings,
    Settings,
    TaskCapsSettings,
)
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import state_path_for
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import (
    _ADOPT_PLAN,
    DispatchOutcome,
    StartRefused,
    _ask,
    _attempt_log_paths,
    _CapKill,
    _defer_unstartable,
    _dispatch_loop,
    _DispatcherAliveMonitor,
    _enter_spawn_gate,
    _finish_attempt,
    _git_user,
    _log_backlog,
    _prepare_attempt,
    _put_back,
    _reparse_stdout_file,
    _running_state,
    _RunningWrites,
    _stderr_path_for_stdout_log,
    _UnstartableContext,
    _write_start_state,
)
from claude_task_runner.runner.session import SpawnPlan
from claude_task_runner.runner.spawn_gate import SpawnGate, StopRequested
from claude_task_runner.runner.stream import StreamSummary
from claude_task_runner.supervisor.leases import (
    EventKind,
    LeaseBusy,
    LeaseError,
    LeaseEvent,
    LeaseTable,
    Offer,
    Phase,
)

if TYPE_CHECKING:
    from claude_task_runner.backends.routing import Serving

logger = logging.getLogger(__name__)

_COMMIT_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
"""A full SHA-1 or SHA-256 object name, as the agent reports the commit it pushed."""

_STOPPED_BY_AGENT = {
    "deadline": "the agent stopped the worker at its deadline",
    "stale_lease": "the agent stopped the worker: its lease was no longer current",
    "stop": "the agent stopped the worker at the supervisor's request",
}
"""A result's ``stopped_by`` that ends the worker without an outcome of its own."""


@dataclass
class _Ending:
    """What the lease's events said about how the attempt ended."""

    result: ResultRequest | None = None
    push: PushRequest | None = None
    ended: str | None = None
    """Why the lease ended with no push report (given back, expired), or ``None``."""

    @property
    def finished(self) -> bool:
        return self.push is not None or self.ended is not None


class _LeaseLines:
    """The worker's stream lines as the lease's events bring them, appended to the
    attempt's stdout log as they come; a ``None`` (a tick) when none came for
    :data:`runner.dispatcher._CAP_TICK_S`."""

    def __init__(
        self, table: LeaseTable, task_id: str, log: IO[bytes] | None, tick_s: float
    ) -> None:
        """``log`` is ``None`` when the stdout log could not be opened: lines are then
        counted and dropped."""
        self._table = table
        self._task_id = task_id
        self._log = log
        self._tick_s = tick_s
        self.ending = _Ending()
        self.dropped = 0

    def stream(self) -> Iterator[str | None]:
        """Lines until the worker's result is in or the lease ends."""
        while self.ending.result is None and not self.ending.finished:
            event = self._table.next_event(self._task_id, self._tick_s)
            if event is None:
                yield None
                continue
            yield from self._take(event)

    def drain(self) -> None:
        """Wait for the push report, or the end of the lease, keeping what comes in the
        log. The lease's TTL bounds the wait: an agent that stops renewing lets it
        expire."""
        while not self.ending.finished:
            event = self._table.next_event(self._task_id, self._tick_s)
            if event is not None:
                for _line in self._take(event):
                    pass

    def _take(self, event: LeaseEvent) -> list[str]:
        kind = event.kind
        if kind is EventKind.LINES:
            self._write(event.lines)
            return list(event.lines)
        if kind is EventKind.RESULT:
            self.ending.result = event.result
        elif kind is EventKind.PUSH:
            self.ending.push = event.push
        elif kind in (EventKind.RELEASED, EventKind.EXPIRED):
            self.ending.ended = f"its lease {kind.value}: {event.detail}"
        else:
            logger.info("task %s: lease %s %s", self._task_id, kind.value, event.detail)
        return []

    def _write(self, lines: tuple[str, ...]) -> None:
        if self._log is None:
            self.dropped += len(lines)
            return
        data = "".join(line + "\n" for line in lines).encode("utf-8", errors="replace")
        self._log.write(data)
        self._log.flush()


@dataclass(frozen=True)
class _Attempt:
    """An attempt on a lease, as its follower needs it."""

    task: Task
    plan: SpawnPlan
    state: TaskState
    started_at: datetime
    pre_sha: str | None
    git_user: str | None
    stdout_log: Path
    account: str
    linux_user: str
    source_working_dir: Path | None
    """The task's own ``working_dir``, when ``task`` carries its backend's workspace in
    its place (the post-dispatch hook's ``TASK_SOURCE_WORKING_DIR``)."""


def dispatch_by_lease(
    *,
    table: LeaseTable,
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    queue_dir: Path,
    clock: Clock,
    settings_caps: TaskCapsSettings,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None,
    settings_dispatch: DispatchSettings | None,
    claude_executable: str,
    claude_config_dir: str,
    linux_user: str | None,
    account: str,
    backend: Backend,
    backend_settings: Settings | None,
    resolution: ModelResolution | None = None,
    asked: Serving | None = None,
    spawn_gate: SpawnGate | None = None,
) -> DispatchOutcome:
    """Run one attempt of ``task`` on the lease of the agent that serves ``account``.

    ``asked`` and ``resolution`` are as :func:`runner.dispatcher.dispatch` takes them:
    the attempt asks for the tier's row, else the task's own model, and its running
    state, run record and session record what it asked for.

    Writes the running state with the attempt's stdout log and no pid, offers the
    attempt, and follows its lease to the end (see the module docstring). The task is
    deferred, with no attempt counted, when the attempt cannot be offered (the account
    has no ``linux_user``, the attempt no directory (no workspace of its backend's and
    no ``working_dir``), no agent serves the account or its agent has not connected,
    which are checked before the pre-dispatch hook runs;
    or an earlier lease of the task still lives or is in its regrant grace) or when no
    agent takes it within ``[agent_api] offer_timeout_s``.

    ``spawn_gate`` is the supervisor's (:mod:`runner.spawn_gate`): the attempt holds it
    from before its running write until an agent takes the offer or does not, and a
    stopping supervisor's gate refuses the attempt before anything is written
    (:class:`runner.dispatcher.StartRefused`).

    The running state is written before the offer, so a supervisor that stops while the
    attempt is on offer leaves the task ``running`` with no lease on record (an offer is
    not recorded, and one reloaded is dropped). The reapers then recover it as an attempt
    whose worker never started, and that attempt counts.
    """
    early = (
        f"account {account} has no linux_user: an agent runs its workers as that user"
        if not linux_user
        else table.unavailable(account)
    )
    if early is not None:
        return _defer_unstartable(
            _UnstartableContext(
                task=task,
                state=state,
                plan=plan,
                queue_dir=queue_dir,
                clock=clock,
                persist_state=True,
                settings_failure_classifier=settings_failure_classifier,
                account=account,
            ),
            early,
        )
    assert linux_user is not None
    ask = _ask(task, asked, resolution, backend)
    prepared = _prepare_attempt(
        task=task,
        state=state,
        plan=plan,
        queue_dir=queue_dir,
        clock=clock,
        settings_hooks=settings_hooks,
        settings_failure_classifier=settings_failure_classifier,
        settings_dispatch=settings_dispatch,
        claude_executable=claude_executable,
        claude_config_dir=claude_config_dir,
        linux_user=linux_user,
        account=account,
        persist_state=True,
        backend=backend,
        backend_settings=backend_settings,
        resolution=ask.resolution,
        for_agent=True,
        model=ask.model,
    )
    if isinstance(prepared, DispatchOutcome):
        return prepared
    # The agent runs the worker where the dispatch puts it: the backend's workspace for
    # the task (``[backends.agy].workspace_template``), else its working_dir, which
    # _prepare_attempt requires.
    task = prepared.task
    assert task.working_dir is not None

    started_at = clock.now()
    running = _running_state(
        state,
        started_at=started_at,
        pre_sha=prepared.pre_sha,
        backend=backend,
        ask=ask,
        workspace=prepared.workspace,
    )
    stdout_log, _stderr_log = _attempt_log_paths(queue_dir, task.id, running.attempts)
    running = running.model_copy(update={"log_path": str(stdout_log)})
    state_path = state_path_for(queue_dir, task.id)
    # Refused (StartRefused, nothing written or offered) when the supervisor is stopping
    # (runner.spawn_gate), or when another writer changed the state after the dispatch
    # read it. The attempt holds the gate from here until its offer is settled, and an
    # offer still untaken when the stop comes is withdrawn.
    _enter_spawn_gate(spawn_gate, task.id)
    written: _RunningWrites | None = None
    alive_monitor: _DispatcherAliveMonitor | None = None
    offered = False
    taken = False
    try:
        _write_start_state(state, running, state_path)
        written = writes = _RunningWrites(running, state_path, account=account)
        alive_monitor = _DispatcherAliveMonitor(
            persist_fn=writes.alive,
            clock=clock,
            interval_s=settings_caps.dispatcher_alive_write_interval_s,
            task_id=task.id,
        )
        alive_monitor.start()
        offer = Offer(
            task_id=task.id,
            attempt=running.attempts,
            account=account,
            linux_user=linux_user,
            argv=prepared.argv,
            env=dict(prepared.spawn_env or {}),
            cwd=str(task.working_dir),
            session_id=state.session_id,
            start_sha=prepared.pre_sha,
        )
        offered = True  # from here an offer may stand, until it is settled
        try:
            table.offer(offer)
        except (LeaseBusy, LeaseError) as exc:
            alive_monitor.stop()
            taken = True  # settled: the deferral below records it
            return _defer_unstartable(prepared.unstartable, str(exc), on_disk=writes.close())
        taken_now = (
            table.wait_taken(task.id)
            if spawn_gate is None
            else table.wait_taken(task.id, stopping=spawn_gate.stopping)
        )
        if not taken_now:
            alive_monitor.stop()
            if spawn_gate is not None and spawn_gate.stopping():
                # Settled below, by the state put back as the dispatch found it.
                raise StartRefused(
                    f"the supervisor is stopping; task {task.id}'s offer was withdrawn "
                    "before an agent took it; its state is put back as it was"
                ) from StopRequested(f"the supervisor is stopping; task {task.id} not started")
            taken = True
            return _defer_unstartable(
                prepared.unstartable,
                f"no agent took the attempt on account {account}",
                on_disk=writes.close(),
            )
        taken = True
    except BaseException:
        if not taken:
            if alive_monitor is not None:
                alive_monitor.stop()
            # An offer still standing is withdrawn, so no agent takes it for a task
            # that is not running; one an agent took meanwhile runs, and its running
            # state stays for the reapers.
            if offered and not table.withdraw_offer(task.id) and table.phase(task.id):
                raise
            if written is not None:
                _put_back(state, written.close(), state_path)
        raise
    finally:
        if spawn_gate is not None:
            spawn_gate.leave(task.id)
    assert alive_monitor is not None  # set before the offer was taken
    try:
        logger.info(
            "[dispatch] task_id=%s model=%s effort=%s attempt=%d on a lease of account %s",
            task.id,
            ask.model,
            ask.effort,
            running.attempts,
            account,
        )
        attempt = _Attempt(
            task=task,
            plan=plan,
            state=running,
            started_at=started_at,
            pre_sha=prepared.pre_sha,
            git_user=prepared.git_user,
            stdout_log=stdout_log,
            account=account,
            linux_user=linux_user,
            source_working_dir=prepared.source_working_dir,
        )
        return _follow(
            table=table,
            attempt=attempt,
            writes=writes,
            alive_monitor=alive_monitor,
            backlog=(),
            ended=None,
            queue_dir=queue_dir,
            clock=clock,
            settings_caps=settings_caps,
            settings_hooks=settings_hooks,
            settings_failure_classifier=settings_failure_classifier,
            settings_dispatch=settings_dispatch,
            claude_config_dir=claude_config_dir,
            backend=backend,
            backend_settings=backend_settings,
        )
    finally:
        alive_monitor.stop()


def follow_lease(
    *,
    table: LeaseTable,
    task: Task,
    state: TaskState,
    queue_dir: Path,
    clock: Clock,
    settings_caps: TaskCapsSettings,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None,
    settings_dispatch: DispatchSettings | None,
    claude_config_dir: str,
    linux_user: str,
    account: str,
    backend: Backend,
    backend_settings: Settings | None,
) -> DispatchOutcome:
    """Follow the live lease of a task a supervisor before this one dispatched, from its
    stdout log so far (``state.log_path``), and record its run when the lease ends.

    The log so far fills the summary and meets the per-event caps, but is no
    heartbeat, as for an adopted worker (:func:`runner.dispatcher.adopt_worker`). A
    lease that expired or holds a worker that could not be stopped has nothing more to
    say: the run is recorded from the log at once, failed as
    :data:`runner.dispatcher.LEASE_ENDED_STOP_REASON`.
    """
    # A lease that is done or released has its events queued for this follower, since
    # it was held or resulted when it was loaded; one that expired at the restart, or
    # holds a worker that could not be stopped, will send nothing more.
    phase = table.phase(task.id)
    ended = (
        f"its lease was {phase.value if phase else 'gone'} at a restart"
        if phase in (None, Phase.EXPIRED, Phase.UNSTOPPABLE)
        else None
    )
    if state.log_path is None or state.last_started_at is None:
        # Not written by dispatch_by_lease, which names both before it offers; follow
        # from the attempt's own log path and from now rather than leave the run
        # unrecorded.
        derived, _stderr = _attempt_log_paths(queue_dir, task.id, state.attempts)
        logger.error(
            "task %s: its running state names no %s; following its lease from %s",
            task.id,
            "stdout log" if state.log_path is None else "start time",
            derived if state.log_path is None else "now",
        )
        state = state.model_copy(
            update={
                "log_path": state.log_path or str(derived),
                "last_started_at": state.last_started_at or clock.now(),
            }
        )
    assert state.log_path is not None and state.last_started_at is not None
    stdout_log = Path(state.log_path)
    backlog, _end = _log_backlog(stdout_log)
    attempt = _Attempt(
        # Its worker runs where its attempt was started (TaskState.workspace).
        task=state.in_its_workspace(task),
        plan=_ADOPT_PLAN,
        state=state,
        started_at=state.last_started_at,
        pre_sha=state.pre_dispatch_sha,
        git_user=_git_user(backend, linux_user),
        stdout_log=stdout_log,
        account=account,
        linux_user=linux_user,
        source_working_dir=task.working_dir,
    )
    writes = _RunningWrites(state, state_path_for(queue_dir, task.id), account=account)
    alive_monitor = _DispatcherAliveMonitor(
        persist_fn=writes.alive,
        clock=clock,
        interval_s=settings_caps.dispatcher_alive_write_interval_s,
        task_id=task.id,
    )
    alive_monitor.start()
    logger.info(
        "[follow] task_id=%s attempt=%d on its lease after a restart", task.id, state.attempts
    )
    try:
        return _follow(
            table=table,
            attempt=attempt,
            writes=writes,
            alive_monitor=alive_monitor,
            backlog=backlog,
            ended=ended,
            queue_dir=queue_dir,
            clock=clock,
            settings_caps=settings_caps,
            settings_hooks=settings_hooks,
            settings_failure_classifier=settings_failure_classifier,
            settings_dispatch=settings_dispatch,
            claude_config_dir=claude_config_dir,
            backend=backend,
            backend_settings=backend_settings,
        )
    finally:
        alive_monitor.stop()


_LIVE_PHASES = (Phase.HELD, Phase.RESULTED)


def _follow(*, table: LeaseTable, attempt: _Attempt, **rest: Any) -> DispatchOutcome:
    """Follow the lease and record the run (:func:`_follow_attempt`). Whatever goes
    wrong, the lease is not left behind: on a failure its agent is asked to stop the
    worker, the lease is waited out (its TTL bounds the wait), and the failure is raised
    for the dispatch thread to log; an ended lease is forgotten either way, so the
    reapers can recover a run that was not recorded."""
    task_id = attempt.task.id
    try:
        return _follow_attempt(table=table, attempt=attempt, **rest)
    except Exception as exc:
        logger.error("task %s: following its lease failed (%s); stopping its worker", task_id, exc)
        table.request_stop(task_id, RenewStatus.STOP, f"the supervisor's follower failed: {exc}")
        _wait_out(table, task_id)
        raise
    finally:
        table.forget(task_id)


def _wait_out(table: LeaseTable, task_id: str) -> None:
    """Wait for ``task_id``'s lease to leave its live phases, its events discarded."""
    try:
        while table.phase(task_id) in _LIVE_PHASES:
            table.next_event(task_id, dispatcher_mod._CAP_TICK_S)
    except Exception:
        logger.exception("task %s: waiting out its lease failed", task_id)


def _follow_attempt(
    *,
    table: LeaseTable,
    attempt: _Attempt,
    writes: _RunningWrites,
    alive_monitor: _DispatcherAliveMonitor,
    backlog: list[bytes] | tuple[()],
    ended: str | None,
    queue_dir: Path,
    clock: Clock,
    settings_caps: TaskCapsSettings,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None,
    settings_dispatch: DispatchSettings | None,
    claude_config_dir: str,
    backend: Backend,
    backend_settings: Settings | None,
) -> DispatchOutcome:
    task = attempt.task
    cap_kill = _CapKill()

    def _stop_for_cap() -> None:
        violation = cap_kill.violation
        detail = "a cap was reached" if violation is None else f"the {violation.which} cap"
        table.request_stop(task.id, RenewStatus.CAP_REACHED, detail)

    loop_error: Exception | None = None
    try:
        log: IO[bytes] | None = open(attempt.stdout_log, "ab")  # noqa: SIM115
    except OSError as exc:
        logger.error(
            "task %s: its stdout log %s cannot be opened (%s); stopping its worker",
            task.id,
            attempt.stdout_log,
            exc,
        )
        loop_error = exc
        log = None
        table.request_stop(task.id, RenewStatus.STOP, f"its stdout log cannot be opened: {exc}")
    with log if log is not None else contextlib.nullcontext():
        lines = _LeaseLines(table, task.id, log, dispatcher_mod._CAP_TICK_S)
        lines.ending.ended = ended
        try:
            if log is not None:
                _dispatch_loop(
                    lines=lines.stream(),
                    terminate=_stop_for_cap,
                    settings_caps=settings_caps,
                    clock=clock,
                    task=task,
                    started_at=attempt.started_at,
                    heartbeat_persist_fn=writes.heartbeat,
                    summary=StreamSummary(),
                    cap_kill=cap_kill,
                    session_persist_fn=writes.session,
                    backlog=backlog,
                    parse=backend.parse_lines,
                )
        except Exception as exc:
            # The agent runs the worker, so nothing here can leave it unwatched: ask the
            # agent to stop it, and record the run when the lease ends.
            logger.error(
                "task %s: its dispatch loop raised (%s); stopping its worker", task.id, exc
            )
            loop_error = exc
            table.request_stop(task.id, RenewStatus.STOP, f"the supervisor's loop failed: {exc}")
        lines.drain()
    alive_monitor.worker_exited()
    ending = lines.ending
    if lines.dropped:
        logger.error(
            "task %s: %d worker line(s) were dropped with no stdout log to keep them",
            task.id,
            lines.dropped,
        )

    summary = _reparse_stdout_file(attempt.stdout_log, backend.parse_lines)
    result = ending.result
    stderr_tail = result.stderr_tail if result is not None else ""
    _write_stderr(attempt.stdout_log, stderr_tail)

    lease_end: str | None = ending.ended
    if result is not None and result.stopped_by in _STOPPED_BY_AGENT:
        lease_end = _STOPPED_BY_AGENT[result.stopped_by]
    if result is None and lease_end is None:
        lease_end = "its lease ended with no result"

    pushed: str | None = None
    push = ending.push
    if push is not None:
        if push.status == "pushed" and push.commit and _COMMIT_RE.fullmatch(push.commit):
            pushed = push.commit
            logger.info("task %s: the agent pushed %s to %s", task.id, push.commit, push.branch)
        elif push.status in ("failed", "skipped"):
            logger.warning("task %s: the agent's push %s: %s", task.id, push.status, push.detail)

    outcome = _finish_attempt(
        task=task,
        plan=attempt.plan,
        new_state=writes.state,
        started_at=attempt.started_at,
        finished_at=clock.now(),
        summary=summary,
        cap_violation=cap_kill.violation,
        exit_code=result.exit_code if result is not None else -1,
        stderr_tail=stderr_tail,
        pid=None,
        stopped_for=loop_error,
        backend=backend,
        claude_config_dir=claude_config_dir,
        account=attempt.account,
        backend_settings=backend_settings,
        queue_dir=queue_dir,
        settings_failure_classifier=settings_failure_classifier,
        settings_dispatch=settings_dispatch,
        settings_hooks=settings_hooks,
        git_user=attempt.git_user,
        linux_user=attempt.linux_user,
        clock=clock,
        pre_sha=attempt.pre_sha,
        alive_monitor=alive_monitor,
        pushed=pushed,
        lease_end=lease_end,
        source_working_dir=attempt.source_working_dir,
    )
    return outcome


def _write_stderr(stdout_log: Path, tail: str) -> None:
    """Keep the worker's stderr tail beside its stdout log, as a worker of the
    supervisor's own leaves its stderr there."""
    if not tail:
        return
    try:
        _stderr_path_for_stdout_log(stdout_log).write_text(tail, encoding="utf-8")
    except OSError as exc:
        logger.warning("could not keep the stderr tail beside %s (%s)", stdout_log, exc)
