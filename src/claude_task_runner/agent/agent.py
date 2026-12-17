"""The agent process (ADR-0048 sections 1, 2, 6 and 7).

One agent serves the accounts its settings name. :meth:`Agent.tick` makes one pass:

1. **hello**, when not connected, and again after a ``lease`` call got no answer (a
   grant whose answer was lost is then listed): the supervisor lists every lease it holds for the
   agent's accounts, and each is settled before new work is asked for: a worker whose
   unit still runs is renewed; one that exited while the agent was down has its result
   reported; one that is gone with a usable workspace is restarted; one whose workspace
   is gone is released. A lease in the journal the supervisor no longer lists is stale:
   its worker is stopped and its workspace removed. A lease already running here is
   left as it is.
2. **grants** taken by the poller (:meth:`Agent.poll_once`, on its own thread) are
   started as worker units, each with a deadline timer.
3. **exits**: a worker whose unit is no longer active is reported (its exit status and
   last output), then its branch is pushed on a freshly acknowledged renewal and the
   push reported, which ends the lease.
4. **renewal**, every ``renew_interval_s``: every lease in one request, carrying the
   workers' output since the last one. Each acknowledgement moves the lease's deadline
   (``lease_ttl_s - kill_margin_s`` after the renewal was sent) and its timer;
   ``stale_lease`` stops the worker and removes the workspace; ``cap_reached`` and
   ``stop`` stop the worker, whose result is then reported. With no acknowledgement
   the deadline stands, and at it the agent stops the worker (the timer does so too,
   without the agent).

A worker that cannot be stopped is given back as ``terminate_failed``: the supervisor
holds its task, and the agent keeps the worker's slot and its journal entry, renews
nothing for it, and reports it gone (``worker_gone``) once its unit is no longer
active, across a restart of the agent too. Its workspace is left in place.
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from claude_task_runner.agent.client import AgentApiError, AgentLinkError
from claude_task_runner.agent.config import AgentConfig
from claude_task_runner.agent.journal import Journal, JournalEntry, boot_clock, boot_id
from claude_task_runner.agent.protocol import (
    Ack,
    ErrorCode,
    Grant,
    HelloReply,
    HelloRequest,
    LeaseReply,
    LeaseRequest,
    PushRequest,
    ReleaseReason,
    ReleaseRequest,
    RenewItem,
    RenewReply,
    RenewRequest,
    RenewStatus,
    RestartReply,
    RestartRequest,
    ResultRequest,
    Route,
    StopCause,
    WorkerState,
)
from claude_task_runner.agent.push import PushOutcome, push_workspace
from claude_task_runner.agent.units import (
    STDERR_FILE,
    STDOUT_FILE,
    TerminateFailed,
    UnitError,
    WorkerUnits,
    deadline_unit,
    unit_name,
)
from claude_task_runner.as_user import AsUserError, Runner, run_as_user

logger = logging.getLogger(__name__)

_Reply = TypeVar("_Reply", bound=BaseModel)

MAX_EVENT_BYTES = 4 * 1024 * 1024
"""The most worker output one renewal carries for one lease; the rest goes next time."""


class Link(Protocol):
    """What the agent needs of :class:`agent.client.AgentClient`."""

    def call(
        self,
        route: Route,
        request: BaseModel,
        reply_model: type[_Reply],
        *,
        timeout_s: float | None = None,
    ) -> _Reply: ...


PushFn = Callable[..., PushOutcome]


@dataclass
class _Held:
    entry: JournalEntry
    env: dict[str, str] = field(default_factory=dict)
    argv: list[str] = field(default_factory=list)
    offset: int = 0
    """How far the worker's stdout has been read."""
    pending: list[str] = field(default_factory=list)
    """Output read and not yet acknowledged by the supervisor."""

    @property
    def task_id(self) -> str:
        return self.entry.task_id


class Agent:
    """See the module docstring. Everything outside the process is injected."""

    def __init__(
        self,
        config: AgentConfig,
        link: Link,
        units: WorkerUnits,
        journal: Journal,
        *,
        push: PushFn = push_workspace,
        run_worker: Runner | None = None,
        clock: Callable[[], float] = boot_clock,
        boot: str | None = None,
    ) -> None:
        self._config = config
        self._link = link
        self._units = units
        self._journal = journal
        self._push = push
        self._run_worker = run_worker
        self._clock = clock
        self._boot = boot if boot is not None else boot_id()
        self._held: dict[str, _Held] = {}
        self._grants: queue.Queue[tuple[Grant, float]] = queue.Queue()
        """Grants the poller took, each with when its request was sent."""
        self._lock = threading.Lock()
        self._hello: HelloReply | None = None
        self._last_renew: float | None = None
        self._hello_again = threading.Event()
        """Set by the poller when a ``lease`` call got no answer: the supervisor may
        have granted a lease the agent never heard of, and only a hello lists it."""

    # -- the loop ---------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._hello is not None

    def free_slots(self) -> int:
        with self._lock:
            return self._config.slots - len(self._held) - self._grants.qsize()

    def poll_once(self) -> None:
        """Ask for work once (a long poll) when there is a free slot; for the poller."""
        if not self.connected or self._hello_again.is_set() or self.free_slots() < 1:
            return
        sent_at = self._clock()
        try:
            reply = self._link.call(
                Route.LEASE,
                LeaseRequest(free_slots=self.free_slots()),
                LeaseReply,
                timeout_s=self._timings.lease_poll_s + 30,
            )
        except AgentApiError as exc:
            if exc.code is ErrorCode.UNSETTLED:
                return
            raise
        except AgentLinkError:
            # A grant whose answer was lost would otherwise hold its task until its TTL
            # ran out; the next tick's hello lists it, and settling it starts its worker.
            self._hello_again.set()
            raise
        if reply.grant is not None:
            self._grants.put((reply.grant, sent_at))

    def tick(self) -> None:
        """One pass of the loop; see the module docstring."""
        if not self.connected or self._hello_again.is_set():
            self._say_hello()
            self._hello_again.clear()
        while True:
            try:
                grant, sent_at = self._grants.get_nowait()
            except queue.Empty:
                break
            self._start(grant, restarted=False, sent_at=sent_at)
        for held in list(self._held.values()):
            self._check_exit(held)
        if self._last_renew is None or (
            self._clock() - self._last_renew >= self._timings.renew_interval_s
        ):
            self._renew_all()
        self._enforce_deadlines()

    @property
    def _timings(self) -> HelloReply:
        if self._hello is None:
            raise RuntimeError("the agent has not said hello")
        return self._hello

    # -- hello and settling -----------------------------------------------------------

    def _say_hello(self) -> None:
        self._journal.ensure()
        reply = self._link.call(
            Route.HELLO,
            HelloRequest(
                agent=self._config.name, accounts=self._served(), slots=self._config.slots
            ),
            HelloReply,
        )
        self._hello = reply
        journaled = {entry.task_id: entry for entry in self._journal.entries()}
        listed = {grant.task_id for grant in reply.leases}
        for task_id, entry in journaled.items():
            if entry.unstoppable:
                # Held by the supervisor until it is reported gone (_check_gone).
                self._held.setdefault(task_id, _Held(entry=entry))
            elif task_id not in listed:
                self._drop_stale(entry, "the supervisor no longer lists it")
        for grant in reply.leases:
            held = self._held.get(grant.task_id)
            if held is not None and held.entry.token == grant.token:
                continue  # running here already; its next renewal settles it
            self._settle(grant, journaled.get(grant.task_id))

    def _served(self) -> list[str]:
        return list(self._config.accounts)

    def _settle(self, grant: Grant, entry: JournalEntry | None) -> None:
        if entry is None or entry.token != grant.token:
            entry = self._entry_for(grant)
        held = _Held(entry=entry, env=dict(grant.env), argv=list(grant.argv))
        self._held[grant.task_id] = held
        if entry.resulted:
            self._report_push(held)
            return
        try:
            active = self._units.is_active(entry.unit)
        except UnitError as exc:
            logger.error("task %s: cannot ask about its worker (%s); renewing", grant.task_id, exc)
            active = True
        if active:
            logger.info("task %s: its worker still runs; renewing its lease", grant.task_id)
            return
        if self._units.exit_code(Path(entry.run_dir)) is not None:
            return  # the exit check reports its result
        if Path(entry.cwd).is_dir():
            self._restart(held)
        else:
            self._release(held, "workspace_unusable", f"{entry.cwd} is not there")

    def _entry_for(self, grant: Grant) -> JournalEntry:
        unit = unit_name(grant.task_id, grant.attempt, grant.restarts)
        return JournalEntry(
            task_id=grant.task_id,
            token=grant.token,
            attempt=grant.attempt,
            restarts=grant.restarts,
            account=grant.account,
            cwd=grant.cwd,
            session_id=grant.session_id,
            unit=unit,
            run_dir=str(self._config.runs_dir / unit),
            start_sha=grant.start_sha,
        )

    def _drop_stale(self, entry: JournalEntry, why: str) -> None:
        logger.warning("task %s: its lease is stale (%s); stopping its worker", entry.task_id, why)
        try:
            self._units.stop(entry.unit)
            if entry.deadline_timer:
                self._units.clear_deadline(entry.deadline_timer)
        except UnitError as exc:
            logger.error("task %s: could not stop its stale worker: %s", entry.task_id, exc)
        self._remove_workspace(entry.cwd)
        self._journal.remove(entry.task_id)
        self._held.pop(entry.task_id, None)

    def _remove_workspace(self, cwd: str) -> None:
        root = self._config.workspace_root.resolve()
        target = Path(cwd).resolve()
        if target == root or root not in target.parents:
            logger.error("workspace %s is not under %s; it is left in place", cwd, root)
            return
        try:
            done = run_as_user(
                self._config.worker_user,
                ["rm", "-rf", "--one-file-system", "--", str(target)],
                run=self._run_worker,
            )
        except AsUserError as exc:
            logger.error("could not remove workspace %s: %s", target, exc)
            return
        if done.returncode != 0:
            logger.error("could not remove workspace %s: %s", target, done.stderr.strip())

    # -- starting and restarting ------------------------------------------------------

    def _start(self, grant: Grant, *, restarted: bool, sent_at: float) -> None:
        """Start the worker of ``grant``. The supervisor timed the lease from its receipt of
        the request sent at ``sent_at``, so the deadline counts from then."""
        entry = self._entry_for(grant)
        held = self._held.get(grant.task_id)
        if held is None or not restarted:
            held = _Held(entry=entry, env=dict(grant.env), argv=list(grant.argv))
        else:
            held.entry, held.env, held.argv = entry, dict(grant.env), list(grant.argv)
        held.offset = 0
        self._held[grant.task_id] = held
        try:
            self._as_worker(["mkdir", "-p", "-m", "2750", entry.run_dir])
            self._units.start(
                entry.unit,
                argv=grant.argv,
                env=grant.env,
                cwd=grant.cwd,
                run_dir=Path(entry.run_dir),
            )
        except (UnitError, AsUserError, OSError) as exc:
            logger.error("task %s: its worker could not start: %s", grant.task_id, exc)
            reason: ReleaseReason = "restart_failed"
            self._release(held, reason, str(exc))
            return
        self._acked(held, sent_at)
        logger.info("task %s: worker %s started", grant.task_id, entry.unit)

    def _restart(self, held: _Held) -> None:
        entry = held.entry
        request_id = entry.restart_request or uuid.uuid4().hex
        self._journal.write(entry.with_(restart_request=request_id))
        sent_at = self._clock()
        try:
            reply = self._link.call(
                Route.RESTART,
                RestartRequest(task_id=entry.task_id, token=entry.token, request_id=request_id),
                RestartReply,
            )
        except AgentApiError as exc:
            logger.warning("task %s: restart refused: %s", entry.task_id, exc)
            self._journal.remove(entry.task_id)
            self._held.pop(entry.task_id, None)
            return
        # An unclean stop can leave git's index lock behind; the worker resumes on the tree
        # as it was left.
        try:
            self._as_worker(["rm", "-f", "--", str(Path(entry.cwd) / ".git" / "index.lock")])
        except AsUserError as exc:
            logger.warning("task %s: could not clear a stale index lock: %s", entry.task_id, exc)
        self._start(reply.grant, restarted=True, sent_at=sent_at)

    def _as_worker(self, argv: list[str]) -> None:
        done = run_as_user(self._config.worker_user, argv, run=self._run_worker)
        if done.returncode != 0:
            raise AsUserError(f"{argv[0]} exited {done.returncode}: {done.stderr.strip()}")

    def _release(self, held: _Held, reason: ReleaseReason, detail: str) -> None:
        entry = held.entry
        try:
            self._link.call(
                Route.RELEASE,
                ReleaseRequest(
                    task_id=entry.task_id, token=entry.token, reason=reason, detail=detail
                ),
                Ack,
            )
        except (AgentApiError, AgentLinkError) as exc:
            logger.error("task %s: could not release its lease: %s", entry.task_id, exc)
        if reason != "terminate_failed":
            self._journal.remove(entry.task_id)
            self._held.pop(entry.task_id, None)

    # -- renewing ---------------------------------------------------------------------

    def _read_output(self, held: _Held) -> None:
        path = Path(held.entry.run_dir) / STDOUT_FILE
        try:
            with open(path, "rb") as fh:
                fh.seek(held.offset)
                data = fh.read(MAX_EVENT_BYTES)
        except OSError:
            return
        complete = data.rpartition(b"\n")[0]
        if not complete and len(data) < MAX_EVENT_BYTES:
            return
        chunk = complete if complete else data
        held.offset += len(chunk) + (1 if complete else 0)
        held.pending.extend(chunk.decode("utf-8", errors="replace").split("\n"))

    def _renew_all(self) -> None:
        items: list[RenewItem] = []
        sent: dict[str, int] = {}
        for held in self._held.values():
            if held.entry.unstoppable:
                continue
            if held.entry.resulted:
                worker: WorkerState = "exited"
            else:
                self._read_output(held)
                worker = "running"
            sent[held.task_id] = len(held.pending)
            items.append(
                RenewItem(
                    task_id=held.task_id,
                    token=held.entry.token,
                    worker=worker,
                    events=list(held.pending),
                )
            )
        sent_at = self._clock()
        self._last_renew = sent_at
        if not items:
            return
        try:
            reply = self._link.call(Route.RENEW, RenewRequest(leases=items), RenewReply)
        except (AgentApiError, AgentLinkError) as exc:
            logger.warning("renewal not acknowledged: %s", exc)
            return
        for task_id, answer in reply.leases.items():
            renewed = self._held.get(task_id)
            if renewed is None:
                continue
            if answer.status is RenewStatus.STALE_LEASE:
                self._drop_stale(renewed.entry, answer.detail or "stale_lease")
                continue
            del renewed.pending[: sent[task_id]]
            self._acked(renewed, sent_at)
            if answer.status in (RenewStatus.CAP_REACHED, RenewStatus.STOP):
                cause: StopCause = (
                    "cap_reached" if answer.status is RenewStatus.CAP_REACHED else "stop"
                )
                self._stop(renewed, cause)

    def _acked(self, held: _Held, sent_at: float) -> None:
        timings = self._timings
        entry = held.entry.with_(acked_at=sent_at, acked_boot=self._boot)
        if not entry.resulted:
            left = entry.deadline_left(
                timings.lease_ttl_s, timings.kill_margin_s, now=self._clock(), boot=self._boot
            )
            timer = deadline_unit(entry.unit, int(sent_at * 1000))
            try:
                self._units.set_deadline(
                    entry.unit, left, timer=timer, previous=entry.deadline_timer
                )
                entry = entry.with_(deadline_timer=timer)
            except UnitError as exc:
                logger.error("task %s: could not move its deadline timer: %s", entry.task_id, exc)
        held.entry = entry
        self._journal.write(entry)

    def _stop(self, held: _Held, cause: StopCause) -> None:
        try:
            self._units.stop(held.entry.unit)
        except TerminateFailed as exc:
            logger.error("task %s: %s", held.task_id, exc)
            held.entry = held.entry.with_(unstoppable=True)
            self._journal.write(held.entry)
            self._release(held, "terminate_failed", str(exc))
            return
        except UnitError as exc:
            logger.error("task %s: could not stop its worker: %s", held.task_id, exc)
            return
        held.entry = held.entry.with_(stopped_by=cause)
        self._journal.write(held.entry)

    def _enforce_deadlines(self) -> None:
        timings = self._timings
        for held in list(self._held.values()):
            entry = held.entry
            if entry.resulted or entry.unstoppable or entry.stopped_by != "none":
                continue
            left = entry.deadline_left(
                timings.lease_ttl_s, timings.kill_margin_s, now=self._clock(), boot=self._boot
            )
            if entry.acked_at is not None and left <= 0:
                logger.warning("task %s: its deadline passed; stopping its worker", entry.task_id)
                self._stop(held, "deadline")

    # -- results and pushes -----------------------------------------------------------

    def _check_exit(self, held: _Held) -> None:
        entry = held.entry
        if entry.unstoppable:
            self._check_gone(held)
            return
        if entry.resulted:
            return
        try:
            if self._units.is_active(entry.unit):
                return
        except UnitError as exc:
            logger.error("task %s: cannot ask about its worker: %s", entry.task_id, exc)
            return
        self._read_output(held)
        exit_code = self._units.exit_code(Path(entry.run_dir))
        stopped_by: Any = entry.stopped_by
        try:
            self._link.call(
                Route.RESULT,
                ResultRequest(
                    task_id=entry.task_id,
                    token=entry.token,
                    exit_code=-1 if exit_code is None else exit_code,
                    stopped_by=stopped_by,
                    stderr_tail=self._stderr_tail(entry),
                    events=list(held.pending),
                ),
                Ack,
            )
        except AgentApiError as exc:
            if exc.code is ErrorCode.STALE_LEASE:
                self._drop_stale(entry, exc.detail)
            else:
                logger.error("task %s: its result was refused: %s", entry.task_id, exc)
            return
        except AgentLinkError as exc:
            logger.warning("task %s: its result is not delivered yet: %s", entry.task_id, exc)
            return
        held.pending.clear()
        if entry.deadline_timer:
            try:
                self._units.clear_deadline(entry.deadline_timer)
            except UnitError as exc:
                logger.warning("task %s: deadline timer left: %s", entry.task_id, exc)
        held.entry = entry.with_(exit_code=exit_code, resulted=True, deadline_timer=None)
        self._journal.write(held.entry)
        self._report_push(held)

    def _check_gone(self, held: _Held) -> None:
        """Report a worker that could not be stopped once its unit is no longer active.
        The entry stays until the supervisor has the report, or refuses it (its operator
        released the task, or it holds no such lease)."""
        entry = held.entry
        try:
            if self._units.is_active(entry.unit):
                return
        except UnitError as exc:
            logger.error("task %s: cannot ask about its worker: %s", entry.task_id, exc)
            return
        try:
            self._link.call(
                Route.RELEASE,
                ReleaseRequest(task_id=entry.task_id, token=entry.token, reason="worker_gone"),
                Ack,
            )
        except AgentLinkError as exc:
            logger.warning("task %s: its worker is gone; not reported yet: %s", entry.task_id, exc)
            return
        except AgentApiError as exc:
            logger.warning(
                "task %s: the report that its worker is gone was refused: %s", entry.task_id, exc
            )
        else:
            logger.info("task %s: the worker that could not be stopped is gone", entry.task_id)
        if entry.deadline_timer:
            try:
                self._units.clear_deadline(entry.deadline_timer)
            except UnitError as exc:
                logger.error("task %s: could not remove its deadline timer: %s", entry.task_id, exc)
        self._journal.remove(entry.task_id)
        self._held.pop(entry.task_id, None)

    def _stderr_tail(self, entry: JournalEntry) -> str:
        try:
            data = (Path(entry.run_dir) / STDERR_FILE).read_bytes()
        except OSError:
            return ""
        return data[-500:].decode("utf-8", errors="replace")

    def _report_push(self, held: _Held) -> None:
        entry = held.entry
        outcome = self._pushed(held)
        try:
            self._link.call(
                Route.PUSH,
                PushRequest(
                    task_id=entry.task_id,
                    token=entry.token,
                    status=outcome.status,
                    branch=outcome.branch,
                    commit=outcome.commit,
                    detail=outcome.detail,
                ),
                Ack,
            )
        except AgentLinkError as exc:
            logger.warning("task %s: its push report is not delivered yet: %s", entry.task_id, exc)
            return
        except AgentApiError as exc:
            logger.error("task %s: its push report was refused: %s", entry.task_id, exc)
        self._journal.remove(entry.task_id)
        self._held.pop(entry.task_id, None)

    def _pushed(self, held: _Held) -> PushOutcome:
        entry = held.entry
        if entry.stopped_by in ("deadline", "stale_lease"):
            return PushOutcome("skipped", detail=f"the worker was stopped by {entry.stopped_by}")
        # A push starts only on a renewal acknowledged within the last renewal interval.
        self._renew_all()
        current = self._held.get(entry.task_id)
        if current is None:
            return PushOutcome("skipped", detail="the lease is stale")
        held = current
        timings = self._timings

        def may_push() -> bool:
            acked = held.entry.acked_at
            now = self._clock()
            return (
                acked is not None
                and held.entry.acked_boot == self._boot
                and now - acked <= timings.renew_interval_s
                and held.entry.deadline_left(
                    timings.lease_ttl_s, timings.kill_margin_s, now=now, boot=self._boot
                )
                > 0
            )

        if not may_push():
            return PushOutcome("skipped", detail="no renewal acknowledged in time")
        return self._push(
            worker_user=self._config.worker_user,
            cwd=entry.cwd,
            run_dir=Path(entry.run_dir),
            mirrors_dir=self._config.journal_dir / "mirrors",
            settings=self._config.push,
            task_id=entry.task_id,
            start_sha=entry.start_sha,
            may_push=may_push,
            run_worker=self._run_worker,
        )


TICK_S = 2.0
"""How often the agent's loop looks at its workers and renewal clock."""

RETRY_S = 10.0
"""How long the agent waits after the supervisor could not be reached."""


def run_agent(agent: Agent, stop: threading.Event) -> None:
    """Run ``agent`` until ``stop`` is set: the loop on this thread, the long poll for
    work on another, so a poll never delays a renewal."""

    def poller() -> None:
        while not stop.is_set():
            try:
                agent.poll_once()
            except (AgentApiError, AgentLinkError) as exc:
                logger.warning("asking for work failed: %s", exc)
                stop.wait(RETRY_S)
                continue
            if not agent.connected or agent.free_slots() < 1:
                stop.wait(TICK_S)

    thread = threading.Thread(target=poller, name="agent-poller", daemon=True)
    thread.start()
    while not stop.is_set():
        try:
            agent.tick()
        except (AgentApiError, AgentLinkError) as exc:
            logger.warning("the supervisor could not be reached: %s", exc)
            stop.wait(RETRY_S)
            continue
        stop.wait(TICK_S)
    thread.join(timeout=5)
