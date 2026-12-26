"""The agent process (ADR-0048 sections 1, 2, 6 and 7).

One agent serves the accounts its settings name. :meth:`Agent.tick` makes one pass:

1. **grants** taken by the poller (:meth:`Agent.poll_once`, on its own thread) are
   started as worker units, before any hello: a hello lists a grant the poller has
   queued, and settling it would start its worker a second time. Each one's deadline
   timer is armed and its journal entry written before the worker starts: a worker
   never runs without a timer.
2. **hello**, when not connected, and again after a ``lease`` call got no answer (a
   grant whose answer was lost is then listed) or after ``unsettled`` outlived a
   renewal: the supervisor lists every lease it holds for the agent's accounts, and
   each is settled before new work is asked for. A worker whose unit still runs is
   renewed; one that exited while the agent was down has its result reported; one that
   is gone with a usable workspace is restarted (a restart whose answer was lost is
   asked again with its request id, which the supervisor answers with the same new
   token); one whose workspace is gone is released. A lease in the journal the
   supervisor no longer lists is stale: its worker is stopped and its workspace
   removed. A lease already running here is left as it is. The agent counts as
   connected only once every listed lease is settled; a restart or a report that got
   no answer is asked again on the next tick. A worker the agent stopped before it
   went down has its result reported, not a restart asked for.
3. **exits**: a worker whose unit is no longer active has its output read to the end
   and its result reported (its exit status and last output). Its branch is then pushed
   on a freshly acknowledged renewal, on a thread of its own so that renewals of the
   other leases go on, and the push reported, which ends the lease. The push's outcome
   is journaled before it is reported, so a report that gets no answer is sent again
   and the branch is never pushed twice.
4. **renewal**, every ``renew_interval_s``: every lease in one request, carrying the
   workers' output since the last one (at most :data:`MAX_EVENT_BYTES` a lease, so
   output waits in its file while the supervisor cannot be reached). Each
   acknowledgement moves the lease's deadline (``lease_ttl_s - kill_margin_s`` after
   the renewal was sent) and its timer: a new timer is armed and journaled first, and
   the previous one stopped after; one that could not be stopped is tried again each
   tick. ``stale_lease`` stops the worker and removes the workspace; ``cap_reached``
   and ``stop`` stop the worker, whose result is then reported. With no
   acknowledgement the deadline stands, and at it the agent stops the worker (the timer
   does so too, without the agent).

A worker that cannot be stopped is given back as ``terminate_failed``: the supervisor
holds its task, and the agent keeps the worker's slot and its journal entry, renews
nothing for it, and reports it gone (``worker_gone``) once its unit is no longer
active, across a restart of the agent too. Its workspace is left in place. A stale
lease whose worker cannot be stopped is kept the same way.

The files of a worker's run directory are read as :mod:`agent.worker_files` reads them:
regular files of the worker user's only, never through a link or a FIFO.
"""

from __future__ import annotations

import dataclasses
import logging
import pwd
import queue
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel

from claude_task_runner.agent.client import AgentApiError, AgentLinkError
from claude_task_runner.agent.config import AgentConfig
from claude_task_runner.agent.journal import Journal, JournalEntry, boot_clock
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
from claude_task_runner.agent.worker_files import (
    WorkerFileError,
    read_worker_file,
    worker_file_size,
)
from claude_task_runner.as_user import AsUserError, Runner, can, run_as_user, run_as_user_ok
from claude_task_runner.clock import boot_id
from claude_task_runner.runner.worker_tmpdir import remove_worker_tmpdir

logger = logging.getLogger(__name__)

_Reply = TypeVar("_Reply", bound=BaseModel)

MAX_EVENT_BYTES = 4 * 1024 * 1024
"""The most worker output one lease holds unacknowledged, and so one renewal carries
for it; the rest waits in the worker's file."""

STDERR_TAIL_BYTES = 500

_FINAL_REFUSALS = frozenset({ErrorCode.STALE_LEASE, ErrorCode.REFUSED, ErrorCode.NOT_YOURS})
"""Refusals of a restart or a result that end the lease; any other is asked again."""


class AgentStartError(RuntimeError):
    """The agent cannot run on this host: it cannot read the boot's id, or its worker
    user does not exist."""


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
Spawn = Callable[[Callable[[], None]], None]


def _thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="agent-push", daemon=True).start()


@dataclass
class _PushJob:
    """A push running off the main loop."""

    done: threading.Event = field(default_factory=threading.Event)
    outcome: PushOutcome | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    """Set when the lease is dropped or given back: the push has no time left."""


@dataclass
class _Held:
    entry: JournalEntry
    env: dict[str, str] = field(default_factory=dict)
    argv: list[str] = field(default_factory=list)
    offset: int = 0
    """How far the worker's stdout has been read."""
    pending: list[str] = field(default_factory=list)
    """Output read and not yet acknowledged by the supervisor."""
    resume: bool = False
    """The worker is gone and the lease waits for its restart (or its release)."""
    push_job: _PushJob | None = None

    @property
    def task_id(self) -> str:
        return self.entry.task_id

    def pending_bytes(self) -> int:
        return sum(len(line) + 1 for line in self.pending)


def _worker_uid(user: str) -> int:
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError as exc:
        raise AgentStartError(f"worker_user {user!r} is not a user on this host") from exc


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
        worker_uid: int | None = None,
        spawn: Spawn = _thread,
    ) -> None:
        """Raises :class:`AgentStartError` when the boot's id cannot be read (every
        deadline would count as passed) or the worker user does not exist."""
        self._config = config
        self._link = link
        self._units = units
        self._journal = journal
        self._push = push
        self._run_worker = run_worker
        self._clock = clock
        self._boot = boot if boot is not None else (boot_id() or "")
        if not self._boot:
            raise AgentStartError(
                "this host's boot id (/proc/sys/kernel/random/boot_id) cannot be read"
            )
        self._worker_uid = worker_uid if worker_uid is not None else _worker_uid(config.worker_user)
        self._spawn = spawn
        self._held: dict[str, _Held] = {}
        self._grants: queue.Queue[tuple[Grant, float]] = queue.Queue()
        """Grants the poller took, each with when its answer arrived."""
        self._lock = threading.Lock()
        self._polling = 0
        """``lease`` calls in flight, each counted against the slots until answered."""
        self._timings_reply: HelloReply | None = None
        self._connected = False
        self._renewed_since_hello = False
        self._last_renew: float | None = None
        self._hello_again = threading.Event()
        """Set by the poller when a ``lease`` call got no answer, or ``unsettled``
        outlived a renewal: only a hello lists the leases the agent does not know of."""
        self._renew_now = threading.Event()

    # -- the loop ---------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._connected

    def free_slots(self) -> int:
        with self._lock:
            return self._free_slots()

    def _free_slots(self) -> int:
        return self._config.slots - len(self._held) - self._grants.qsize() - self._polling

    def poll_once(self) -> bool:
        """Ask for work once (a long poll) when there is a free slot; for the poller.
        ``True`` when a grant came, so the poller asks again at once."""
        with self._lock:
            if not self._connected or self._hello_again.is_set() or self._free_slots() < 1:
                return False
            free = self._free_slots()
            self._polling += 1
        try:
            try:
                reply = self._link.call(
                    Route.LEASE,
                    LeaseRequest(free_slots=free),
                    LeaseReply,
                    timeout_s=self._timings.lease_poll_s + 30,
                )
            except AgentApiError as exc:
                if exc.code is ErrorCode.UNSETTLED:
                    self._on_unsettled()
                    return False
                raise
            except AgentLinkError:
                # A grant whose answer was lost would otherwise hold its task until its
                # TTL ran out; the next tick's hello lists it, and settling it starts it.
                self._hello_again.set()
                raise
            if reply.grant is None:
                return False
            # The supervisor timed the lease from its grant, at the end of the long
            # poll, not from when the request was sent.
            self._grants.put((reply.grant, self._clock()))
            return True
        finally:
            with self._lock:
                self._polling -= 1

    def _on_unsettled(self) -> None:
        """A lease the supervisor waits for this agent to settle: a renewal settles the
        leases held here, and when one has been acknowledged since the hello the lease
        is one this agent does not know of, so it says hello again."""
        if self._renewed_since_hello:
            self._hello_again.set()
        else:
            self._renew_now.set()

    def tick(self) -> None:
        """One pass of the loop; see the module docstring."""
        while True:
            try:
                grant, received_at = self._grants.get_nowait()
            except queue.Empty:
                break
            self._start(grant, restarted=False, timed_from=received_at)
        if not self.connected or self._hello_again.is_set():
            self._hello_again.clear()
            try:
                self._say_hello()
            except BaseException:
                self._hello_again.set()
                raise
        for held in list(self._held.values()):
            if held.resume:
                self._resume(held)
            elif held.entry.resulted:
                self._advance_push(held)
            else:
                self._check_exit(held)
        for held in list(self._held.values()):
            self._clear_stale_timers(held)
        if (
            self._renew_now.is_set()
            or self._last_renew is None
            or self._clock() - self._last_renew >= self._timings.renew_interval_s
        ):
            self._renew_now.clear()
            self._renew_all()
        self._enforce_deadlines()

    @property
    def _timings(self) -> HelloReply:
        if self._timings_reply is None:
            raise RuntimeError("the agent has not said hello")
        return self._timings_reply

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
        self._timings_reply = reply
        self._connected = False
        self._renewed_since_hello = False
        journaled = {entry.task_id: entry for entry in self._journal.entries()}
        listed = {grant.task_id for grant in [*reply.leases, *reply.unstoppable]}
        for grant in reply.unstoppable:
            self._keep_unstoppable(grant, journaled.get(grant.task_id))
            journaled.pop(grant.task_id, None)
        for task_id, entry in journaled.items():
            if entry.unstoppable:
                # Held by the supervisor until it is reported gone (_check_gone).
                self._held.setdefault(task_id, _Held(entry=entry))
            elif task_id not in listed:
                self._drop_stale(entry, "the supervisor no longer lists it")
        for grant in reply.leases:
            held = self._held.get(grant.task_id)
            if held is not None and (held.entry.token == grant.token or held.resume):
                continue  # held here already: its renewal or its restart settles it
            self._settle(grant, journaled.get(grant.task_id))
        self._connected = True

    def _keep_unstoppable(self, grant: Grant, entry: JournalEntry | None) -> None:
        """Hold a lease the supervisor lists as one whose worker could not be stopped,
        and report the worker gone when it is (:meth:`_check_gone`). With its journal
        entry lost, the grant names the unit and the token to report with."""
        if entry is None or entry.token != grant.token:
            entry = self._entry_for(grant)
        if not entry.unstoppable:
            entry = entry.with_(unstoppable=True)
            self._journal.write(entry)
        self._held[grant.task_id] = _Held(entry=entry)

    def _served(self) -> list[str]:
        return list(self._config.accounts)

    def _settle(self, grant: Grant, entry: JournalEntry | None) -> None:
        if entry is not None and entry.unstoppable:
            self._held.setdefault(grant.task_id, _Held(entry=entry))
            return
        if entry is not None and entry.token != grant.token and entry.restart_request:
            # The supervisor restarted the lease and its answer was lost: asked again with
            # the old token and the same request id, it answers with the same grant.
            held = _Held(entry=entry, env=dict(grant.env), argv=list(grant.argv), resume=True)
            self._held[grant.task_id] = held
            self._restart(held)
            return
        if entry is None or entry.token != grant.token:
            entry = self._entry_for(grant)
        held = _Held(entry=entry, env=dict(grant.env), argv=list(grant.argv))
        self._held[grant.task_id] = held
        if entry.resulted:
            self._advance_push(held)
            return
        try:
            active = self._units.is_active(entry.unit)
        except UnitError as exc:
            logger.error("task %s: cannot ask about its worker (%s); renewing", grant.task_id, exc)
            active = True
        if active:
            logger.info("task %s: its worker still runs; renewing its lease", grant.task_id)
            return
        if self._exit_code(entry) is not None or entry.stopped_by != "none":
            # The exit check reports its result: it exited, or the agent stopped it (a
            # restart would be refused for the stop the supervisor asked for).
            return
        self._resume(held)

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
        self._cancel_push(entry.task_id)
        try:
            self._units.stop(entry.unit)
        except UnitError as exc:
            # It may still run: keep its workspace and its slot, and report it gone when
            # it is (_check_gone), as for a worker given back as terminate_failed.
            logger.error("task %s: could not stop its stale worker: %s", entry.task_id, exc)
            kept = entry.with_(unstoppable=True)
            self._journal.write(kept)
            self._held[entry.task_id] = _Held(entry=kept)
            return
        held = self._held.get(entry.task_id) or _Held(entry=entry)
        self._clear_timers(held)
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

    def _start(self, grant: Grant, *, restarted: bool, timed_from: float) -> None:
        """Start the worker of ``grant``, its deadline counted from ``timed_from``. The
        supervisor timed the lease from the grant: a poll's answer arrives just after it
        (the kill margin covers the time on the wire), and a restart is granted after its
        request is sent. The deadline timer is armed and the journal written first: a
        timer that cannot be armed releases the lease with its worker never started. A
        restart carries the old worker's timers on, to be stopped."""
        entry = self._entry_for(grant)
        held = self._held.get(grant.task_id)
        if held is None or not restarted:
            held = _Held(entry=entry, env=dict(grant.env), argv=list(grant.argv))
        else:
            old = held.entry
            left = old.stale_timers + ((old.deadline_timer,) if old.deadline_timer else ())
            entry = entry.with_(stale_timers=left)
            held.entry, held.env, held.argv = entry, dict(grant.env), list(grant.argv)
            held.resume = False
        held.offset = 0
        self._held[grant.task_id] = held
        entry = entry.with_(acked_at=timed_from, acked_boot=self._boot)
        timer = deadline_unit(entry.unit, int(timed_from * 1000))
        try:
            self._as_worker(["mkdir", "-p", "-m", "2750", entry.run_dir])
            if tmpdir := grant.env.get("TMPDIR"):
                self._as_worker(["mkdir", "-p", "-m", "700", tmpdir])
            self._units.arm_deadline(entry.unit, self._left(entry), timer=timer)
        except (UnitError, AsUserError, OSError) as exc:
            logger.error("task %s: its worker could not be prepared: %s", grant.task_id, exc)
            self._release(held, "restart_failed", str(exc))
            return
        held.entry = entry.with_(deadline_timer=timer)
        self._journal.write(held.entry)
        try:
            self._units.start(
                entry.unit,
                argv=grant.argv,
                env=grant.env,
                cwd=grant.cwd,
                run_dir=Path(entry.run_dir),
            )
        except (UnitError, AsUserError, OSError) as exc:
            logger.error("task %s: its worker could not start: %s", grant.task_id, exc)
            self._clear_timers(held)
            self._release(held, "restart_failed", str(exc))
            return
        logger.info("task %s: worker %s started", grant.task_id, entry.unit)

    def _resume(self, held: _Held) -> None:
        """Restart a gone worker whose workspace is there, or release its lease when the
        workspace is gone. Asked again next tick when it cannot be told."""
        held.resume = True
        cwd = held.entry.cwd
        there = can(self._config.worker_user, "-d", cwd, run=self._run_worker)
        if there is None:
            logger.error(
                "task %s: cannot ask whether its workspace %s is there; asking again",
                held.task_id,
                cwd,
            )
            return
        if not there:
            self._release(held, "workspace_unusable", f"{cwd} is not there")
            return
        self._restart(held)

    def _restart(self, held: _Held) -> None:
        held.resume = True
        entry = held.entry
        if entry.restart_request is None:
            entry = entry.with_(restart_request=uuid.uuid4().hex)
            held.entry = entry
            self._journal.write(entry)
        assert entry.restart_request is not None
        sent_at = self._clock()
        try:
            reply = self._link.call(
                Route.RESTART,
                RestartRequest(
                    task_id=entry.task_id, token=entry.token, request_id=entry.restart_request
                ),
                RestartReply,
            )
        except AgentLinkError as exc:
            logger.warning(
                "task %s: its restart got no answer; asking again: %s", entry.task_id, exc
            )
            return
        except AgentApiError as exc:
            if exc.code not in _FINAL_REFUSALS:
                logger.error("task %s: its restart failed; asking again: %s", entry.task_id, exc)
                return
            logger.warning("task %s: restart refused: %s", entry.task_id, exc)
            self._cancel_push(entry.task_id)
            self._journal.remove(entry.task_id)
            self._held.pop(entry.task_id, None)
            return
        # An unclean stop can leave git's index lock behind; the worker resumes on the tree
        # as it was left.
        try:
            self._as_worker(["rm", "-f", "--", str(Path(entry.cwd) / ".git" / "index.lock")])
        except AsUserError as exc:
            logger.warning("task %s: could not clear a stale index lock: %s", entry.task_id, exc)
        self._start(reply.grant, restarted=True, timed_from=sent_at)

    def _as_worker(self, argv: list[str]) -> None:
        run_as_user_ok(self._config.worker_user, argv, run=self._run_worker)

    def _release(self, held: _Held, reason: ReleaseReason, detail: str) -> None:
        entry = held.entry
        self._cancel_push(entry.task_id)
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
            self._remove_tmpdir(held)
            self._journal.remove(entry.task_id)
            self._held.pop(entry.task_id, None)

    def _remove_tmpdir(self, held: _Held) -> None:
        """Remove the worker's per-task disk tmpdir when the grant carried one."""
        if tmpdir := held.env.get("TMPDIR"):
            remove_worker_tmpdir(self._config.worker_user, Path(tmpdir), run=self._run_worker)

    def _cancel_push(self, task_id: str) -> None:
        """End the push of a lease the agent no longer holds: it has no time left."""
        held = self._held.get(task_id)
        if held is not None and held.push_job is not None:
            held.push_job.cancelled.set()

    # -- timers -----------------------------------------------------------------------

    def _left(self, entry: JournalEntry) -> float:
        timings = self._timings
        return entry.deadline_left(
            timings.lease_ttl_s, timings.kill_margin_s, now=self._clock(), boot=self._boot
        )

    def _clear_timers(self, held: _Held) -> None:
        """Stop the lease's deadline timer and any left from before; one that cannot be
        stopped stays journaled and is tried again each tick."""
        entry = held.entry
        stale = list(entry.stale_timers)
        if entry.deadline_timer:
            stale.append(entry.deadline_timer)
        held.entry = entry.with_(deadline_timer=None, stale_timers=tuple(stale))
        self._clear_stale_timers(held)

    def _clear_stale_timers(self, held: _Held) -> None:
        entry = held.entry
        if not entry.stale_timers:
            return
        left: list[str] = []
        for timer in entry.stale_timers:
            try:
                self._units.clear_deadline(timer)
            except UnitError as exc:
                logger.warning("task %s: deadline timer %s left: %s", entry.task_id, timer, exc)
                left.append(timer)
        held.entry = entry.with_(stale_timers=tuple(left))
        if self._journal.path(entry.task_id).exists():
            self._journal.write(held.entry)

    # -- renewing ---------------------------------------------------------------------

    def _read_output(self, held: _Held, *, final: bool = False) -> bool:
        """Read the worker's new complete lines into ``pending``, up to
        :data:`MAX_EVENT_BYTES` unacknowledged; ``final`` (the worker has exited) reads
        an unterminated last line too. ``True`` when the whole file has been read."""
        room = MAX_EVENT_BYTES - held.pending_bytes()
        if room <= 0:
            return False
        try:
            data = read_worker_file(
                Path(held.entry.run_dir),
                STDOUT_FILE,
                owner_uid=self._worker_uid,
                offset=held.offset,
                limit=room,
            )
        except WorkerFileError as exc:
            logger.error("task %s: its output is not read: %s", held.task_id, exc)
            return True
        except OSError as exc:
            logger.warning("task %s: its output cannot be read yet: %s", held.task_id, exc)
            return not final
        if not data:
            return True
        at_end = len(data) < room
        if final and at_end:
            chunk, used = data.removesuffix(b"\n"), len(data)
        elif b"\n" in data:
            chunk = data.rpartition(b"\n")[0]
            used = len(chunk) + 1
        elif not at_end:
            chunk, used = data, len(data)  # one line longer than the room: sent in parts
        else:
            return False
        held.offset += used
        held.pending.extend(chunk.decode("utf-8", errors="replace").split("\n"))
        return final and at_end

    def _renew_all(self) -> None:
        items: list[RenewItem] = []
        sent: dict[str, int] = {}
        for held in self._held.values():
            if held.entry.unstoppable or held.resume:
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
        self._renewed_since_hello = True
        for task_id, answer in reply.leases.items():
            renewed = self._held.get(task_id)
            if renewed is None or task_id not in sent:
                continue
            if answer.status is RenewStatus.STALE_LEASE:
                self._drop_stale(renewed.entry, answer.detail or "stale_lease")
                continue
            del renewed.pending[: sent.get(task_id, 0)]
            self._acked(renewed, sent_at)
            if answer.status in (RenewStatus.CAP_REACHED, RenewStatus.STOP):
                cause: StopCause = (
                    "cap_reached" if answer.status is RenewStatus.CAP_REACHED else "stop"
                )
                if not renewed.entry.resulted and renewed.entry.stopped_by == "none":
                    self._stop(renewed, cause)

    def _acked(self, held: _Held, sent_at: float) -> None:
        """Move the lease's deadline to the acknowledged renewal sent at ``sent_at``: a
        new timer is armed and journaled before the previous one is stopped, so the
        journal always names the timer that runs. A timer that cannot be armed leaves the
        earlier one, which stops the worker sooner, never later."""
        entry = held.entry.with_(acked_at=sent_at, acked_boot=self._boot)
        if not entry.resulted and entry.stopped_by == "none":
            timer = deadline_unit(entry.unit, int(sent_at * 1000))
            if timer != entry.deadline_timer:
                try:
                    self._units.arm_deadline(entry.unit, self._left(entry), timer=timer)
                except UnitError as exc:
                    logger.error(
                        "task %s: could not move its deadline timer: %s", entry.task_id, exc
                    )
                else:
                    previous = (entry.deadline_timer,) if entry.deadline_timer else ()
                    entry = entry.with_(
                        deadline_timer=timer, stale_timers=entry.stale_timers + previous
                    )
        held.entry = entry
        self._journal.write(entry)
        self._clear_stale_timers(held)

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
        for held in list(self._held.values()):
            entry = held.entry
            if entry.resulted or entry.unstoppable or held.resume or entry.stopped_by != "none":
                continue
            if entry.acked_at is not None and self._left(entry) <= 0:
                logger.warning("task %s: its deadline passed; stopping its worker", entry.task_id)
                self._stop(held, "deadline")

    # -- results and pushes -----------------------------------------------------------

    def _exit_code(self, entry: JournalEntry) -> int | None:
        try:
            return self._units.exit_code(Path(entry.run_dir), owner_uid=self._worker_uid)
        except WorkerFileError as exc:
            logger.error("task %s: its exit status is not read: %s", entry.task_id, exc)
            return None

    def _check_exit(self, held: _Held) -> None:
        entry = held.entry
        if entry.unstoppable:
            self._check_gone(held)
            return
        try:
            if self._units.is_active(entry.unit):
                return
        except UnitError as exc:
            logger.error("task %s: cannot ask about its worker: %s", entry.task_id, exc)
            return
        if not self._read_output(held, final=True):
            return  # the rest of its output goes with the next renewals first
        exit_code = self._exit_code(entry)
        stopped_by: StopCause = entry.stopped_by  # type: ignore[assignment]
        if (
            stopped_by == "none"
            and exit_code is None
            and entry.acked_at is not None
            and self._left(entry) <= 0
        ):
            stopped_by = "deadline"  # its timer stopped it while the agent was not looking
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
            elif exc.code in _FINAL_REFUSALS:
                # Sent again it would be refused again: the lease is no longer this
                # agent's to report. Its worker has exited; its workspace is left.
                logger.error("task %s: its result was refused: %s", entry.task_id, exc)
                self._clear_timers(held)
                self._remove_tmpdir(held)
                self._journal.remove(entry.task_id)
                self._held.pop(entry.task_id, None)
            else:
                logger.error("task %s: its result failed; sending again: %s", entry.task_id, exc)
            return
        except AgentLinkError as exc:
            logger.warning("task %s: its result is not delivered yet: %s", entry.task_id, exc)
            return
        held.pending.clear()
        held.entry = entry.with_(exit_code=exit_code, resulted=True, stopped_by=stopped_by)
        self._clear_timers(held)
        self._journal.write(held.entry)
        self._advance_push(held)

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
        self._clear_timers(held)
        self._remove_tmpdir(held)
        self._journal.remove(entry.task_id)
        self._held.pop(entry.task_id, None)

    def _stderr_tail(self, entry: JournalEntry) -> str:
        run_dir = Path(entry.run_dir)
        try:
            size = worker_file_size(run_dir, STDERR_FILE, owner_uid=self._worker_uid)
            if size is None:
                return ""
            data = read_worker_file(
                run_dir,
                STDERR_FILE,
                owner_uid=self._worker_uid,
                offset=max(0, size - STDERR_TAIL_BYTES),
                limit=STDERR_TAIL_BYTES,
            )
        except WorkerFileError as exc:
            logger.error("task %s: its stderr is not read: %s", entry.task_id, exc)
            return ""
        except OSError:
            return ""
        return (data or b"").decode("utf-8", errors="replace")

    def _advance_push(self, held: _Held) -> None:
        """Take a resulted lease one step on: start its push, collect a push that has
        finished, or report a push whose outcome is journaled."""
        entry = held.entry
        if entry.push is None:
            job = held.push_job
            if job is None:
                self._begin_push(held)
                return
            if not job.done.is_set():
                return
            outcome = job.outcome or PushOutcome("failed", detail="the push thread failed")
            held.push_job = None
            self._record_push(held, outcome)
        self._report_push(held)

    def _record_push(self, held: _Held, outcome: PushOutcome) -> None:
        held.entry = held.entry.with_(push=dataclasses.asdict(outcome))
        self._journal.write(held.entry)

    def _begin_push(self, held: _Held) -> None:
        entry = held.entry
        if entry.stopped_by == "deadline":
            self._record_push(
                held, PushOutcome("skipped", detail="the worker was stopped by deadline")
            )
            self._report_push(held)
            return
        # A push starts only on a renewal acknowledged within the last renewal interval.
        self._renew_all()
        current = self._held.get(entry.task_id)
        if current is None:
            return  # the lease was stale; dropped
        held = current
        timings = self._timings
        acked = held.entry.acked_at
        fresh = (
            acked is not None
            and held.entry.acked_boot == self._boot
            and self._clock() - acked <= timings.renew_interval_s
            and self._left(held.entry) > 0
        )
        if not fresh:
            # Not journaled: the next tick tries again on its own renewal.
            logger.warning("task %s: no renewal acknowledged in time to push", entry.task_id)
            return
        job = _PushJob()
        held.push_job = job

        def run() -> None:
            try:
                job.outcome = self._push(
                    worker_user=self._config.worker_user,
                    cwd=entry.cwd,
                    run_dir=Path(entry.run_dir),
                    mirrors_dir=self._config.journal_dir / "mirrors",
                    settings=self._config.push,
                    task_id=entry.task_id,
                    start_sha=entry.start_sha,
                    # The deadline moves on with each renewal while the push runs.
                    time_left=lambda: 0.0 if job.cancelled.is_set() else self._left(held.entry),
                    worker_uid=self._worker_uid,
                    run_worker=self._run_worker,
                )
            except Exception as exc:
                logger.exception("task %s: the push failed", entry.task_id)
                job.outcome = PushOutcome("failed", detail=f"the push raised: {exc}")
            finally:
                job.done.set()

        self._spawn(run)
        if job.done.is_set():
            self._advance_push(held)

    def _report_push(self, held: _Held) -> None:
        entry = held.entry
        assert entry.push is not None
        outcome = PushOutcome(**entry.push)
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
        self._remove_tmpdir(held)
        self._journal.remove(entry.task_id)
        self._held.pop(entry.task_id, None)


TICK_S = 2.0
"""How often the agent's loop looks at its workers and renewal clock."""

RETRY_S = 10.0
"""How long the agent waits after the supervisor could not be reached."""


def run_agent(agent: Agent, stop: threading.Event) -> None:
    """Run ``agent`` until ``stop`` is set: the loop on this thread, the long poll for
    work on another, so a poll never delays a renewal."""

    def poller() -> None:
        while not stop.is_set():
            if not agent.connected or agent.free_slots() < 1:
                stop.wait(TICK_S)
                continue
            try:
                took = agent.poll_once()
            except (AgentApiError, AgentLinkError) as exc:
                logger.warning("asking for work failed: %s", exc)
                stop.wait(RETRY_S)
                continue
            if not took:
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
