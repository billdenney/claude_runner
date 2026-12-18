"""The supervisor's lease table (ADR-0048 sections 2 and 7).

A task dispatched to an account that an agent serves is *offered*; the agent that
serves the account takes it on a **lease**: the task, its attempt, a token unique to
the grant, and a TTL. The table is the one place that decides what an agent's message
about a lease may do:

* **Renewal.** A renewal with the current token restarts the TTL from the supervisor's
  own receipt (its monotonic clock: neither side compares the other's clock).
* **Expiry and the regrant grace.** A lease not renewed for ``lease_ttl_s`` expires at
  that moment, whichever request notices it. Its task is not offered again until
  ``regrant_grace_s`` after its expiry, which covers a stop that took longer than the
  agent's kill margin.
* **Fencing.** Every message about a lease carries its token; anything but the current
  one is :attr:`~agent.protocol.ErrorCode.STALE_LEASE`, logged with what was refused.
* **Restart.** Only while the lease is current by the supervisor's clock, only when the
  account may take a task now (``admit``) and no stop of the worker is pending, at most
  ``max_restarts`` times an attempt, and idempotent by request id: a retry gets the same
  new token, once that token is written.
* **Repeats.** A result or push report sent again with the same token, after the first
  was recorded and its answer lost, is answered as the first was.
* **hello.** An agent that says hello is told every lease held for its accounts and is
  given no new work until it has settled each (renewed, restarted, released or
  reported). It is then granted offers for the accounts it named, while it holds fewer
  leases, counting those of workers it could not stop, than the slots it named.
* **A worker that could not be stopped** holds its task: nothing is offered for it until
  the agent reports the worker gone. hello lists such leases apart, so an agent that
  lost its journal still learns the token to report the worker gone with.

The dispatch thread of an attempt follows its lease through :meth:`LeaseTable.next_event`
and asks for the worker to be stopped with :meth:`LeaseTable.request_stop`; what the
agent sends arrives there as :class:`LeaseEvent` values. A lease nobody follows keeps at
most :data:`MAX_QUEUED_LINES` of its worker's lines.

**On disk.** Every change of a lease, each renewal included, is written to
``<queue>/.claude_task_runner/leases/<task_id>.json`` under the task's state lock
(:func:`queue.store.state_write_lock`). The write runs after the table's own lock is
released, so a slow disk or a held state lock never stalls other agents' requests, and
a sequence number keeps an older record from overwriting a newer one. A caller must
never call the table while it holds a task's state lock: the table's write would wait
for it. The grant, restart, release, result and push of a lease are answered only once
written; when the write fails the change is undone and the request fails with
:class:`LeaseWriteError`, so the agent retries it. A renewal is answered before it is
written (:meth:`LeaseTable.flush`, which the API runs after the reply), so the state
locks of many leases cannot hold an agent's renewal past its timeout. A renewal or an
expiry that cannot be written stands in memory, with an ERROR.

A restarted supervisor reloads the records (:meth:`LeaseTable.load`). A lease whose
last renewal, by the wall clock, is older than ``lease_ttl_s - kill_margin_s`` has lost
its worker to the agent's deadline, so it is expired; any other held lease gets a fresh
TTL from the restart, since nothing could have been granted again while the supervisor
was down. A record that cannot be read stops the load (:class:`LeaseFileError`).
"""

from __future__ import annotations

import dataclasses
import functools
import hmac
import itertools
import json
import logging
import secrets
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

from claude_task_runner.agent.protocol import (
    ErrorCode,
    Grant,
    HelloReply,
    HelloRequest,
    PushRequest,
    ReleaseRequest,
    RenewAnswer,
    RenewReply,
    RenewRequest,
    RenewStatus,
    RestartRequest,
    ResultRequest,
)
from claude_task_runner.clock import Clock
from claude_task_runner.config.schema import AgentApiSettings, AgentEntry
from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    state_write_lock,
    write_json_atomic,
)

logger = logging.getLogger(__name__)

STOP_CHECK_INTERVAL_S = 0.25
"""How often :meth:`LeaseTable.wait_taken` looks at whether the supervisor is stopping."""

LEASES_DIR = "leases"
"""Under the queue's runtime directory: one ``<task_id>.json`` per lease on record."""

LEASE_FILE_VERSION = 1

MAX_QUEUED_LINES = 100_000
"""The most worker lines a lease keeps for its follower. Past it, new lines are dropped
with a WARNING: a followed lease is read every tick and never comes near it."""


class LeaseError(Exception):
    """A lease message the table refuses, with the protocol's error code."""

    def __init__(self, code: ErrorCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail


class LeaseWriteError(RuntimeError):
    """A change to a lease could not be written, so it was undone. Not a refusal: the
    agent retries the request."""


class LeaseFileError(RuntimeError):
    """A lease record that cannot be read; :meth:`LeaseTable.load` loads nothing."""


class LeaseBusy(RuntimeError):
    """A task that cannot be offered now: a lease for it still lives, is in its regrant
    grace, or holds a worker that could not be stopped."""


class Phase(StrEnum):
    OFFERED = "offered"
    """Waiting for its agent to take it."""
    HELD = "held"
    """Granted; the agent renews it while its worker runs."""
    RESULTED = "resulted"
    """The worker's result is in; the agent renews it until it reports the push."""
    DONE = "done"
    """The push is reported: the lease has ended. Its record, with the result and the
    push report, stays until the follower has recorded the run (:meth:`LeaseTable.forget`),
    so a supervisor that restarts first replays both to a new follower."""
    RELEASED = "released"
    """Given back by the agent, withdrawn, or refused a restart: the task is free."""
    EXPIRED = "expired"
    """Not renewed in time; the task is free once the regrant grace has passed."""
    UNSTOPPABLE = "unstoppable"
    """Its worker could not be stopped: the task is held until that is settled."""


_LIVE = frozenset({Phase.HELD, Phase.RESULTED})
"""The phases in which an agent's messages about the lease are accepted."""

_ENDED = frozenset({Phase.DONE, Phase.RELEASED})
"""The phases that free the task at once."""

_SLOTTED = _LIVE | {Phase.UNSTOPPABLE}
"""The phases whose worker may still run, and so fills one of its agent's slots."""


class EventKind(StrEnum):
    TAKEN = "taken"
    LINES = "lines"
    RESULT = "result"
    PUSH = "push"
    RESTARTED = "restarted"
    RELEASED = "released"
    EXPIRED = "expired"


@dataclass(frozen=True)
class LeaseEvent:
    """Something the agent did with a lease, for the dispatch thread that follows it."""

    kind: EventKind
    lines: tuple[str, ...] = ()
    result: ResultRequest | None = None
    push: PushRequest | None = None
    detail: str = ""


@dataclass(frozen=True)
class Offer:
    """What the dispatch thread puts on offer: the grant without its token."""

    task_id: str
    attempt: int
    account: str
    linux_user: str
    argv: list[str]
    env: dict[str, str]
    cwd: str
    session_id: str | None = None
    start_sha: str | None = None


@dataclass
class _Lease:
    offer: Offer
    agent: str
    phase: Phase
    token: str | None = None
    restarts: int = 0
    restart_requests: dict[str, str] = field(default_factory=dict)
    expires_at: float | None = None
    """Monotonic; while HELD or RESULTED."""
    free_at: float | None = None
    """Monotonic; while EXPIRED: when the task may be offered again."""
    renewed_at: datetime | None = None
    """Wall clock: the grant, or the last renewal; written, for a restart's check."""
    stop: RenewAnswer | None = None
    reason: str = ""
    result: ResultRequest | None = None
    """The worker's result, kept so a restarted supervisor's follower has it."""
    push: PushRequest | None = None
    """The agent's push report, kept for the same reason."""
    writing: int = 0
    """Writes of this lease in flight; another change to it waits for them."""
    offered_at: float = 0.0
    events: deque[LeaseEvent] = field(default_factory=deque)
    queued_lines: int = 0
    dropped_lines: int = 0

    def grant(self) -> Grant:
        assert self.token is not None
        o = self.offer
        return Grant(
            task_id=o.task_id,
            attempt=o.attempt,
            token=self.token,
            account=o.account,
            linux_user=o.linux_user,
            argv=o.argv,
            env=o.env,
            cwd=o.cwd,
            session_id=o.session_id,
            start_sha=o.start_sha,
            restarts=self.restarts,
        )


_UNSAVED = frozenset(
    {"offer", "agent", "offered_at", "events", "queued_lines", "dropped_lines", "stop", "writing"}
)
"""The fields a failed write leaves as they are: the lease's identity and its queue, and
what is not written (a stop asked for meanwhile, the writes in flight)."""


def _snapshot(lease: _Lease) -> _Lease:
    return dataclasses.replace(lease, restart_requests=dict(lease.restart_requests))


def _restore(lease: _Lease, saved: _Lease) -> None:
    for f in dataclasses.fields(_Lease):
        if f.name not in _UNSAVED:
            setattr(lease, f.name, getattr(saved, f.name))


@dataclass(frozen=True)
class _Pending:
    """A record to write once the table's lock is released."""

    task_id: str
    seq: int
    record: dict[str, Any] | None
    """``None`` removes the file."""


def leases_dir(queue_dir: Path) -> Path:
    return queue_runtime_dir(queue_dir) / LEASES_DIR


def lease_path(queue_dir: Path, task_id: str) -> Path:
    return leases_dir(queue_dir) / f"{task_id}.json"


def lease_is_live(queue_dir: Path, state: TaskState) -> bool:
    """Whether the running attempt of ``state`` is a lease's whose run is still to be
    recorded: the state is ``running`` with no pid of its own, and the task's lease on
    record is for that attempt and not released (held, resulted, done and not yet
    recorded, expired, or held for a worker that could not be stopped).

    The reapers leave such a task alone: its dispatch thread, or the follower a restarted
    supervisor starts for it, records its run. A lease file of another attempt, or
    beside a local worker's pid, is stale and exempts nothing. A file that cannot be
    read may be a live lease, so it counts as one, with an ERROR.
    """
    if state.status != "running" or state.pid is not None:
        return False
    data = _lease_on_disk(queue_dir, state.task_id)
    if data is None or data is _UNREADABLE:
        return data is _UNREADABLE
    if data.get("attempt") != state.attempts:
        return False
    return data.get("phase") != Phase.RELEASED.value


def lease_on_record(queue_dir: Path, task_id: str) -> bool:
    """Whether a lease of ``task_id`` that is not released is on record, of any attempt:
    for a task whose state cannot be read, so its attempt cannot be compared. A file that
    cannot be read counts as one, with an ERROR."""
    data = _lease_on_disk(queue_dir, task_id)
    if data is None or data is _UNREADABLE:
        return data is _UNREADABLE
    return data.get("phase") != Phase.RELEASED.value


_UNREADABLE: dict[str, Any] = {}
"""What :func:`_lease_on_disk` returns for a lease file it cannot read."""


def _lease_on_disk(queue_dir: Path, task_id: str) -> dict[str, Any] | None:
    """The lease record of ``task_id`` as written; ``None`` when there is none, and
    :data:`_UNREADABLE` (logged at ERROR) when the file cannot be read as one."""
    path = lease_path(queue_dir, task_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.error("task %s: its lease file %s cannot be read (%s)", task_id, path, exc)
        return _UNREADABLE
    if not isinstance(data, dict):
        logger.error("task %s: its lease file %s holds no lease", task_id, path)
        return _UNREADABLE
    return data


def _new_token() -> str:
    return secrets.token_urlsafe(24)


def _same_token(current: str | None, sent: str) -> bool:
    """Whether ``sent`` is the lease's ``current`` token, compared in constant time."""
    return current is not None and hmac.compare_digest(current.encode(), sent.encode())


def _kept(result: ResultRequest) -> ResultRequest:
    """``result`` as the lease keeps it: without the worker's lines, which the follower
    has as they came."""
    return result.model_copy(update={"events": []})


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _flushing(
    method: Callable[Concatenate[LeaseTable, _P], _R],
) -> Callable[Concatenate[LeaseTable, _P], _R]:
    """Write what the method left to write (renewals, expiries) once it is done."""

    def run(self: LeaseTable, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return method(self, *args, **kwargs)
        finally:
            self._flush()

    functools.update_wrapper(run, method)
    return run


class LeaseTable:
    """The leases of every agent, thread-safe; see the module docstring."""

    def __init__(
        self,
        settings: AgentApiSettings,
        agents: Sequence[AgentEntry],
        account_agent: Callable[[str], str | None],
        clock: Clock,
        *,
        queue_dir: Path | None = None,
        admit: Callable[[str], str | None] = lambda _account: None,
    ) -> None:
        """``account_agent`` names the agent that serves an account (``None``: none).
        ``admit`` answers whether an account may take a task now: ``None`` when it may,
        else why not (paused, throttled, at its cap); it is called with the table's lock
        held, so it must not wait on anything that waits on the table. ``queue_dir``
        ``None`` keeps nothing on disk."""
        self._settings = settings
        self._agents = {a.name: a for a in agents}
        self._account_agent = account_agent
        self._clock = clock
        self._queue_dir = queue_dir
        self._admit = admit
        # A plain lock, not reentrant: _record releases it for the write and relies on
        # that freeing it.
        self._cond = threading.Condition(threading.Lock())
        self._leases: dict[str, _Lease] = {}
        self._unsettled: dict[str, set[str]] = {}
        """Per agent that said hello: the leases it has not settled yet."""
        self._hello: dict[str, HelloRequest] = {}
        """Per agent: its last hello, whose accounts and slots bound what it is granted."""
        self._seq = itertools.count(1)
        self._dirty: set[str] = set()
        """Leases changed by a renewal or an expiry, to write after the lock is released."""
        self._written: dict[str, int] = {}
        """Per task: the sequence number of its last record written; only under its
        state lock."""
        self._closed = False
        """Set by :meth:`close`: takes return no grant."""

    # -- the dispatch thread's side -------------------------------------------------

    def unavailable(self, account: str) -> str | None:
        """Why no agent can take an attempt on ``account`` now, or ``None`` when one
        may: no agent serves the account, or its agent has not said hello to this
        supervisor."""
        agent = self._account_agent(account)
        if agent is None:
            return f"no agent serves account {account!r}"
        with self._cond:
            if agent not in self._unsettled:
                return f"agent {agent!r}, which serves account {account!r}, has not connected"
        return None

    @_flushing
    def offer(self, offer: Offer) -> None:
        """Put ``offer`` up for its account's agent. Raises :class:`LeaseBusy` when the
        task may not be offered now, and :class:`LeaseError` when no agent serves the
        account."""
        agent = self._account_agent(offer.account)
        if agent is None:
            raise LeaseError(ErrorCode.REFUSED, f"no agent serves account {offer.account!r}")
        with self._cond:
            self._expire_due()
            current = self._leases.get(offer.task_id)
            if current is not None:
                self._check_free(current)
            self._leases[offer.task_id] = _Lease(
                offer=offer, agent=agent, phase=Phase.OFFERED, offered_at=self._now()
            )
            self._cond.notify_all()

    def _check_free(self, lease: _Lease) -> None:
        task_id = lease.offer.task_id
        if lease.phase in _ENDED:
            return
        if lease.phase is Phase.EXPIRED:
            assert lease.free_at is not None
            wait = lease.free_at - self._now()
            if wait <= 0:
                return
            raise LeaseBusy(
                f"task {task_id}'s lease expired; it may be granted again in {wait:.0f} s"
            )
        if lease.phase is Phase.UNSTOPPABLE:
            raise LeaseBusy(
                f"task {task_id}'s worker could not be stopped on agent {lease.agent!r}: it "
                "is held until the agent reports it gone"
            )
        raise LeaseBusy(f"task {task_id} has a lease in phase {lease.phase.value}")

    @_flushing
    def wait_taken(self, task_id: str, stopping: Callable[[], bool] | None = None) -> bool:
        """Wait up to ``[agent_api] offer_timeout_s`` for ``task_id``'s offer to be taken.

        ``False`` when no agent took it: the offer is withdrawn, and the caller defers
        the task. ``True`` once it is taken (its ``taken`` event stays for the follower).

        ``stopping`` (the supervisor's :meth:`runner.spawn_gate.SpawnGate.stopping`) is
        read every :data:`STOP_CHECK_INTERVAL_S`: once it is true, an offer no agent has
        taken yet is withdrawn at once and ``False`` returned, so no agent takes it after
        the supervisor has gone. It is set by a signal handler, which cannot wake this
        wait, hence the polling.
        """
        with self._cond:
            deadline = self._now() + self._settings.offer_timeout_s
            while True:
                self._expire_due()
                lease = self._leases.get(task_id)
                if lease is None:
                    return False
                if lease.phase is not Phase.OFFERED:
                    return True
                if stopping is not None and stopping():
                    del self._leases[task_id]
                    logger.info(
                        "task %s: the supervisor is stopping; its offer to agent %s is withdrawn",
                        task_id,
                        lease.agent,
                    )
                    return False
                remaining = deadline - self._now()
                if remaining <= 0:
                    del self._leases[task_id]
                    logger.warning(
                        "task %s: agent %s did not take its offer within %g s; withdrawn",
                        task_id,
                        lease.agent,
                        self._settings.offer_timeout_s,
                    )
                    return False
                self._wait(remaining if stopping is None else min(remaining, STOP_CHECK_INTERVAL_S))

    @_flushing
    def next_event(self, task_id: str, timeout_s: float) -> LeaseEvent | None:
        """The next event of ``task_id``'s lease, waiting ``timeout_s`` at most."""
        with self._cond:
            deadline = self._now() + timeout_s
            while True:
                self._expire_due()
                lease = self._leases.get(task_id)
                if lease is not None and lease.events:
                    event = lease.events.popleft()
                    lease.queued_lines -= len(event.lines)
                    return event
                remaining = deadline - self._now()
                if remaining <= 0:
                    return None
                self._wait(remaining)

    @_flushing
    def request_stop(self, task_id: str, status: RenewStatus, detail: str) -> None:
        """Answer the lease's next renewal with ``status`` (``cap_reached`` or ``stop``).
        The stop stands until the lease ends, across a supervisor restart too, and a
        pending one refuses a restart."""
        if status not in (RenewStatus.CAP_REACHED, RenewStatus.STOP):
            raise ValueError(f"not a stop: {status}")
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is not None and lease.phase in _LIVE:
                lease.stop = RenewAnswer(status=status, detail=detail)
                self._dirty.add(task_id)

    def offer_of(self, task_id: str) -> Offer | None:
        """What ``task_id``'s lease was offered with: its account, user and attempt."""
        with self._cond:
            lease = self._leases.get(task_id)
            return None if lease is None else lease.offer

    @_flushing
    def phase(self, task_id: str) -> Phase | None:
        with self._cond:
            self._expire_due()
            lease = self._leases.get(task_id)
            return None if lease is None else lease.phase

    def withdraw_offer(self, task_id: str) -> bool:
        """Withdraw ``task_id``'s offer if no agent has taken it yet, and say whether
        it did. ``False`` when there is no offer (none was made, or it is gone) or an
        agent took it first."""
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is None or lease.phase is not Phase.OFFERED:
                return False
            del self._leases[task_id]
            self._cond.notify_all()
            return True

    def forget(self, task_id: str) -> None:
        """Drop an ended lease (done or released) and its file. A lease in its grace or
        held for an unstoppable worker stays."""
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is None or lease.phase not in _ENDED:
                return
            del self._leases[task_id]
            pending = _Pending(task_id, next(self._seq), None)
        if self._queue_dir is None:
            return
        try:
            self._write(pending)
        except LeaseWriteError as exc:
            logger.error("task %s: could not remove its lease file (%s)", task_id, exc)

    # -- the agent's side -------------------------------------------------------------

    @_flushing
    def hello(self, agent: str, request: HelloRequest) -> HelloReply:
        """Every lease held for ``agent``'s accounts, which it must settle first."""
        entry = self._entry(agent)
        unknown = sorted(set(request.accounts) - set(self._served(entry, request.accounts)))
        if unknown:
            raise LeaseError(
                ErrorCode.NOT_YOURS, f"agent {agent!r} does not serve {', '.join(unknown)}"
            )
        with self._cond:
            self._expire_due()
            mine = [lease for lease in self._leases.values() if lease.agent == agent]
            held = [lease for lease in mine if lease.phase in _LIVE]
            self._unsettled[agent] = {lease.offer.task_id for lease in held}
            self._hello[agent] = request
            grants = [lease.grant() for lease in held]
            # Not to settle: the agent reports each gone when its unit is.
            unstoppable = [lease.grant() for lease in mine if lease.phase is Phase.UNSTOPPABLE]
        logger.info(
            "agent %s said hello: %d slot(s), %d lease(s) to settle, %d worker(s) it could "
            "not stop",
            agent,
            request.slots,
            len(grants),
            len(unstoppable),
        )
        return HelloReply(
            renew_interval_s=self._settings.renew_interval_s,
            lease_ttl_s=self._settings.lease_ttl_s,
            kill_margin_s=self._settings.kill_margin_s,
            lease_poll_s=self._settings.lease_poll_s,
            leases=grants,
            unstoppable=unstoppable,
        )

    @_flushing
    def take(self, agent: str, wait_s: float) -> Grant | None:
        """Grant ``agent`` the oldest offer for the accounts it named in its hello,
        waiting ``wait_s`` at most. While the agent holds as many leases as the slots it
        named (counting the workers it could not stop), it is granted nothing until one
        ends: an agent that counts its slots otherwise only polls, as for no offer.
        ``None`` at once after :meth:`close`."""
        self._entry(agent)
        with self._cond:
            hello = self._hello.get(agent)
            unsettled = self._unsettled.get(agent)
            if hello is None or unsettled is None:
                raise LeaseError(ErrorCode.UNSETTLED, "say hello first")
            if unsettled:
                raise LeaseError(
                    ErrorCode.UNSETTLED,
                    f"settle these leases first: {', '.join(sorted(unsettled))}",
                )
            accounts = set(hello.accounts)
            deadline = self._now() + wait_s
            while True:
                if self._closed:
                    return None
                self._expire_due()
                held = sum(
                    1
                    for lease in self._leases.values()
                    if lease.agent == agent and lease.phase in _SLOTTED
                )
                offers = [
                    lease
                    for lease in self._leases.values()
                    if held < hello.slots
                    and lease.agent == agent
                    and lease.phase is Phase.OFFERED
                    and lease.offer.account in accounts
                ]
                if offers:
                    lease = min(offers, key=lambda one: one.offered_at)
                    saved = _snapshot(lease)
                    lease.phase = Phase.HELD
                    lease.token = _new_token()
                    lease.expires_at = self._now() + self._settings.lease_ttl_s
                    lease.renewed_at = self._clock.now()
                    self._record(lease, saved)
                    lease.events.append(LeaseEvent(EventKind.TAKEN))
                    self._cond.notify_all()
                    logger.info(
                        "task %s attempt %d granted to agent %s on account %s",
                        lease.offer.task_id,
                        lease.offer.attempt,
                        agent,
                        lease.offer.account,
                    )
                    return lease.grant()
                remaining = deadline - self._now()
                if remaining <= 0:
                    return None
                self._wait(remaining)

    def renew(self, agent: str, request: RenewRequest) -> RenewReply:
        """Renew each lease named, and forward its worker's lines to its follower.

        The renewals are written by the next :meth:`flush`, which the caller runs once
        it has answered."""
        self._entry(agent)
        answers: dict[str, RenewAnswer] = {}
        with self._cond:
            self._expire_due()
            for item in request.leases:
                try:
                    lease = self._live(agent, item.task_id, item.token, "renewal")
                except LeaseError as exc:
                    answers[item.task_id] = RenewAnswer(
                        status=RenewStatus.STALE_LEASE, detail=exc.detail
                    )
                    continue
                lease.expires_at = self._now() + self._settings.lease_ttl_s
                lease.renewed_at = self._clock.now()
                self._dirty.add(item.task_id)
                self._settle(agent, item.task_id)
                self._queue_lines(lease, item.events)
                answers[item.task_id] = lease.stop or RenewAnswer(status=RenewStatus.OK)
            self._cond.notify_all()
        return RenewReply(leases=answers)

    @_flushing
    def restart(self, agent: str, request: RestartRequest) -> Grant:
        """A new token for the same attempt, whose worker is gone (ADR-0048 section 7)."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._quiet(request.task_id)
            if lease is not None and request.request_id in lease.restart_requests:
                issued = lease.restart_requests[request.request_id]
                if (
                    lease.phase is Phase.HELD
                    and _same_token(lease.token, issued)
                    and lease.agent == agent
                ):
                    return lease.grant()
            lease = self._live(agent, request.task_id, request.token, "restart")
            if lease.phase is not Phase.HELD:
                raise LeaseError(ErrorCode.REFUSED, "the worker's result is already in")
            refusal: str | None = None
            if lease.stop is not None:
                refusal = (
                    f"the supervisor asked for the worker to stop ({lease.stop.status.value}"
                    + (f": {lease.stop.detail}" if lease.stop.detail else "")
                    + ")"
                )
            elif lease.restarts >= self._settings.max_restarts:
                refusal = (
                    f"the attempt was restarted {lease.restarts} time(s), "
                    "the most [agent_api] max_restarts allows"
                )
            else:
                refusal = self._admit(lease.offer.account)
            if refusal is not None:
                self._end(lease, Phase.RELEASED, f"restart refused: {refusal}")
                self._ended(lease, LeaseEvent(EventKind.RELEASED, detail=lease.reason))
                self._dirty.add(request.task_id)
                raise LeaseError(ErrorCode.REFUSED, lease.reason)
            saved = _snapshot(lease)
            lease.token = _new_token()
            lease.restarts += 1
            lease.restart_requests[request.request_id] = lease.token
            lease.expires_at = self._now() + self._settings.lease_ttl_s
            lease.renewed_at = self._clock.now()
            self._record(lease, saved)
            self._settle(agent, request.task_id)
            lease.events.append(LeaseEvent(EventKind.RESTARTED, detail=f"restart {lease.restarts}"))
            self._cond.notify_all()
            logger.info(
                "task %s attempt %d restarted on agent %s (restart %d)",
                request.task_id,
                lease.offer.attempt,
                agent,
                lease.restarts,
            )
            return lease.grant()

    @_flushing
    def release(self, agent: str, request: ReleaseRequest) -> None:
        """The agent gives the lease back, or reports its unstoppable worker gone."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._quiet(request.task_id)
            if (
                lease is not None
                and lease.phase is Phase.UNSTOPPABLE
                and lease.agent == agent
                and _same_token(lease.token, request.token)
                and request.reason == "worker_gone"
            ):
                saved = _snapshot(lease)
                self._end(lease, Phase.RELEASED, "the worker that could not be stopped is gone")
                self._record(lease, saved)
                self._ended(lease, LeaseEvent(EventKind.RELEASED, detail=lease.reason))
                return
            lease = self._live(agent, request.task_id, request.token, "release")
            text = request.reason + (f": {request.detail}" if request.detail else "")
            saved = _snapshot(lease)
            if request.reason != "terminate_failed":
                self._end(lease, Phase.RELEASED, text)
                self._record(lease, saved)
                self._ended(lease, LeaseEvent(EventKind.RELEASED, detail=text))
                return
            lease.phase = Phase.UNSTOPPABLE
            lease.reason = text
            lease.expires_at = None
            self._record(lease, saved)
            self._settle(agent, request.task_id)
            lease.events.append(LeaseEvent(EventKind.RELEASED, detail=text))
            self._cond.notify_all()
            logger.error(
                "task %s: agent %s could not stop its worker; the task is held (%s)",
                request.task_id,
                agent,
                text,
            )

    @_flushing
    def result(self, agent: str, request: ResultRequest) -> None:
        """The worker's outcome; the lease lives on until the push is reported. The same
        result sent again once it is recorded is answered as the first was."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._quiet(request.task_id)
            if (
                self._repeated(agent, lease, request.token, {Phase.RESULTED, Phase.DONE})
                and lease is not None
                and lease.result == _kept(request)
            ):
                logger.info("task %s: agent %s sent its result again", request.task_id, agent)
                return
            lease = self._live(agent, request.task_id, request.token, "result")
            if lease.phase is not Phase.HELD:
                raise LeaseError(ErrorCode.REFUSED, "the result is already in")
            saved = _snapshot(lease)
            lease.phase = Phase.RESULTED
            lease.result = _kept(request)
            lease.expires_at = self._now() + self._settings.lease_ttl_s
            lease.renewed_at = self._clock.now()
            self._record(lease, saved)
            self._settle(agent, request.task_id)
            self._queue_lines(lease, request.events)
            lease.events.append(LeaseEvent(EventKind.RESULT, result=request))
            self._cond.notify_all()

    @_flushing
    def push(self, agent: str, request: PushRequest) -> None:
        """The agent's push report, after the result: the lease ends. The same report
        sent again once it is recorded is answered as the first was."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._quiet(request.task_id)
            if (
                self._repeated(agent, lease, request.token, {Phase.DONE})
                and lease is not None
                and lease.push == request
            ):
                logger.info("task %s: agent %s sent its push report again", request.task_id, agent)
                return
            lease = self._live(agent, request.task_id, request.token, "push")
            if lease.phase is not Phase.RESULTED:
                raise LeaseError(ErrorCode.REFUSED, "a push is reported after the result")
            saved = _snapshot(lease)
            self._end(lease, Phase.DONE, f"push {request.status}")
            lease.push = request
            self._record(lease, saved)
            self._ended(lease, LeaseEvent(EventKind.PUSH, push=request))

    # -- loading ----------------------------------------------------------------------

    @_flushing
    def load(self) -> list[str]:
        """Reload the leases on record after a restart; returns the task ids loaded.

        A held lease whose last renewal is older than ``lease_ttl_s - kill_margin_s``
        is loaded expired; any other gets a fresh TTL. An expired one is free
        ``regrant_grace_s`` after it expired. A done lease whose task is still
        ``running`` in the lease's attempt is loaded with its result and push report
        queued for a new follower; one whose run is recorded is removed, and one whose
        task state cannot be read is left on disk, unloaded, with an ERROR. The records
        of released leases, and of offers no agent took, are removed. Raises
        :class:`LeaseFileError`, loading nothing, when a record cannot be read.
        """
        if self._queue_dir is None:
            return []
        directory = leases_dir(self._queue_dir)
        if not directory.is_dir():
            return []
        records: list[tuple[Path, _Lease]] = []
        bad: list[str] = []
        for path in sorted(directory.glob("*.json")):
            try:
                records.append((path, _from_record(json.loads(path.read_text(encoding="utf-8")))))
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                bad.append(f"{path} ({exc})")
        if bad:
            raise LeaseFileError(
                "lease record(s) cannot be read: "
                + "; ".join(bad)
                + ". Each may hold a worker that still runs: check its agent, then move "
                "the file out of the leases directory"
            )
        for path, lease in records:
            if path.stem != lease.offer.task_id:
                raise LeaseFileError(f"lease record {path} is for task {lease.offer.task_id}")
        recording = {
            lease.offer.task_id: self._still_recording(lease)
            for _path, lease in records
            if lease.phase is Phase.DONE
        }
        loaded: list[str] = []
        removed: list[_Pending] = []
        with self._cond:
            for _path, lease in records:
                task_id = lease.offer.task_id
                if lease.phase is Phase.DONE and recording[task_id] is None:
                    continue
                if (
                    lease.phase is Phase.RELEASED
                    or lease.phase is Phase.OFFERED
                    or (lease.phase is Phase.DONE and not recording[task_id])
                ):
                    removed.append(_Pending(task_id, next(self._seq), None))
                    continue
                self._reload(lease)
                self._leases[task_id] = lease
                self._dirty.add(task_id)
                loaded.append(task_id)
        for pending in removed:
            try:
                self._write(pending)
            except LeaseWriteError as exc:
                logger.error("could not remove ended lease %s (%s)", pending.task_id, exc)
        return loaded

    def _still_recording(self, lease: _Lease) -> bool | None:
        """Whether the run of a done lease's attempt is still to be recorded: its task
        is ``running`` in that attempt. ``None`` when the task's state cannot be read."""
        assert self._queue_dir is not None
        task_id = lease.offer.task_id
        try:
            state = load_state(state_path_for(self._queue_dir, task_id))
        except Exception as exc:
            logger.error(
                "task %s: its lease is done, and its state cannot be read (%s); the lease "
                "record is left as it is",
                task_id,
                exc,
            )
            return None
        return state.status == "running" and state.attempts == lease.offer.attempt

    def _reload(self, lease: _Lease) -> None:
        settings = self._settings
        if lease.phase is Phase.DONE:
            # Its follower stopped before recording the run: a new one replays the end.
            if lease.result is not None:
                lease.events.append(LeaseEvent(EventKind.RESULT, result=lease.result))
            if lease.push is not None:
                lease.events.append(LeaseEvent(EventKind.PUSH, push=lease.push))
            else:
                lease.events.append(
                    LeaseEvent(EventKind.RELEASED, detail="done; its push report was not kept")
                )
            return
        since = (
            None
            if lease.renewed_at is None
            else (self._clock.now() - lease.renewed_at).total_seconds()
        )
        if lease.phase in _LIVE:
            if since is not None and since <= settings.lease_ttl_s - settings.kill_margin_s:
                lease.expires_at = self._now() + settings.lease_ttl_s
                lease.renewed_at = self._clock.now()
                if lease.result is not None:
                    # The result's lines are in the stdout log already, as the
                    # follower before the restart wrote them on receipt.
                    lease.events.append(LeaseEvent(EventKind.RESULT, result=lease.result))
                return
            lease.phase = Phase.EXPIRED
            lease.reason = (
                "no renewal on record" if since is None else f"no renewal for {since:.0f} s"
            ) + " across a supervisor restart"
            lease.events.append(LeaseEvent(EventKind.EXPIRED, detail=lease.reason))
            logger.warning("task %s's lease expired: %s", lease.offer.task_id, lease.reason)
        if lease.phase is Phase.EXPIRED:
            # Free regrant_grace_s after the expiry, at renewed_at + lease_ttl_s; with no
            # renewal on record, a whole grace from now.
            after_expiry = 0.0 if since is None else since - settings.lease_ttl_s
            lease.free_at = self._now() + max(0.0, settings.regrant_grace_s - after_expiry)

    @_flushing
    def held(self) -> list[tuple[str, Phase]]:
        """The task ids and phases of every lease in the table."""
        with self._cond:
            self._expire_due()
            return [(tid, lease.phase) for tid, lease in self._leases.items()]

    def flush(self) -> None:
        """Write the leases that renewals and expiries changed; a failure is logged."""
        self._flush()

    def close(self) -> None:
        """Wake every waiting :meth:`take`, which grants nothing from now on: the API is
        stopping."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    # -- internals --------------------------------------------------------------------

    def _quiet(self, task_id: str) -> _Lease | None:
        """``task_id``'s lease once no write of it is in flight: a change, or a repeat
        answered as before, never acts on one that may yet be undone."""
        while True:
            lease = self._leases.get(task_id)
            if lease is None or not lease.writing:
                return lease
            self._cond.wait()

    @staticmethod
    def _repeated(agent: str, lease: _Lease | None, token: str, phases: set[Phase]) -> bool:
        """Whether a message with ``token`` repeats one ``lease`` recorded, now in
        ``phases``."""
        return (
            lease is not None
            and lease.phase in phases
            and lease.agent == agent
            and _same_token(lease.token, token)
        )

    def _now(self) -> float:
        return self._clock.monotonic()

    def _wait(self, remaining: float) -> None:
        """Wait on the table, waking no later than the next lease's expiry."""
        now = self._now()
        due = [
            lease.expires_at - now
            for lease in self._leases.values()
            if lease.phase in _LIVE and lease.expires_at is not None
        ]
        self._cond.wait(max(0.0, min([remaining, *due])))

    def _entry(self, agent: str) -> AgentEntry:
        entry = self._agents.get(agent)
        if entry is None:
            raise LeaseError(ErrorCode.NOT_YOURS, f"no agent {agent!r}")
        return entry

    def _served(self, entry: AgentEntry, accounts: Sequence[str]) -> list[str]:
        return [acct for acct in accounts if self._account_agent(acct) == entry.name]

    def _live(self, agent: str, task_id: str, token: str, what: str) -> _Lease:
        lease = self._leases.get(task_id)
        if lease is None or lease.phase not in _LIVE:
            state = "no lease" if lease is None else f"its lease is {lease.phase.value}"
            self._refuse(agent, task_id, what, state)
        assert lease is not None
        if lease.agent != agent:
            raise LeaseError(
                ErrorCode.NOT_YOURS, f"task {task_id}'s lease is not agent {agent!r}'s"
            )
        if not _same_token(lease.token, token):
            self._refuse(agent, task_id, what, "the token is not the lease's current one")
        return lease

    @staticmethod
    def _refuse(agent: str, task_id: str, what: str, why: str) -> None:
        logger.warning("refused agent %s's %s for task %s: %s", agent, what, task_id, why)
        raise LeaseError(ErrorCode.STALE_LEASE, f"task {task_id}: {why}")

    def _settle(self, agent: str, task_id: str) -> None:
        unsettled = self._unsettled.get(agent)
        if unsettled is not None:
            unsettled.discard(task_id)

    def _queue_lines(self, lease: _Lease, lines: Sequence[str]) -> None:
        if not lines:
            return
        if lease.queued_lines + len(lines) > MAX_QUEUED_LINES:
            if lease.dropped_lines == 0:
                logger.warning(
                    "task %s: %d worker lines wait for a follower; later lines are dropped",
                    lease.offer.task_id,
                    lease.queued_lines,
                )
            lease.dropped_lines += len(lines)
            return
        lease.queued_lines += len(lines)
        lease.events.append(LeaseEvent(EventKind.LINES, lines=tuple(lines)))

    @staticmethod
    def _end(lease: _Lease, phase: Phase, reason: str) -> None:
        """End ``lease`` in memory; the caller records it, then calls :meth:`_ended`."""
        lease.phase = phase
        lease.reason = reason
        lease.expires_at = None

    def _ended(self, lease: _Lease, event: LeaseEvent) -> None:
        """Announce an end that is recorded: no agent need settle the lease, and its
        follower gets ``event``."""
        for unsettled in self._unsettled.values():
            unsettled.discard(lease.offer.task_id)
        lease.events.append(event)
        if lease.phase is not Phase.DONE:
            logger.info("task %s's lease ended: %s", lease.offer.task_id, lease.reason)
        self._cond.notify_all()

    def _expire_due(self) -> None:
        now = self._now()
        for lease in self._leases.values():
            if lease.phase in _LIVE and lease.expires_at is not None and now >= lease.expires_at:
                lease.phase = Phase.EXPIRED
                lease.free_at = lease.expires_at + self._settings.regrant_grace_s
                lease.expires_at = None
                lease.reason = f"no renewal for {self._settings.lease_ttl_s:g} s"
                for unsettled in self._unsettled.values():
                    unsettled.discard(lease.offer.task_id)
                lease.events.append(LeaseEvent(EventKind.EXPIRED, detail=lease.reason))
                logger.warning(
                    "task %s's lease on agent %s expired: %s",
                    lease.offer.task_id,
                    lease.agent,
                    lease.reason,
                )
                self._dirty.add(lease.offer.task_id)
                self._cond.notify_all()

    def _record(self, lease: _Lease, saved: _Lease) -> None:
        """Write ``lease`` with the table's lock released for the write, which the
        caller holds. When the write fails, undo the change back to ``saved`` (unless
        another request changed the lease meanwhile) and raise :class:`LeaseWriteError`."""
        if self._queue_dir is None:
            return
        pending = _Pending(lease.offer.task_id, next(self._seq), _to_record(lease))
        lease.writing += 1
        failed = False
        self._cond.release()
        try:
            self._write(pending)
        except LeaseWriteError:
            failed = True
            raise
        finally:
            self._cond.acquire()
            lease.writing -= 1
            if (
                failed
                and self._leases.get(pending.task_id) is lease
                and self._unchanged_since(lease, pending)
            ):
                _restore(lease, saved)
            self._cond.notify_all()

    def _unchanged_since(self, lease: _Lease, pending: _Pending) -> bool:
        """Whether nothing but a stop changed ``lease`` since ``pending`` was taken: a
        stop asked for meanwhile is not part of the change being undone."""
        assert pending.record is not None
        now = _to_record(lease)
        return {**pending.record, "stop": None} == {**now, "stop": None}

    def _flush(self) -> None:
        """Write the leases a renewal or an expiry changed. A failure is logged: the
        change stands in memory, and the next renewal writes again."""
        if self._queue_dir is None:
            with self._cond:
                self._dirty.clear()
            return
        with self._cond:
            pending = [
                _Pending(task_id, next(self._seq), _to_record(self._leases[task_id]))
                for task_id in sorted(self._dirty)
                if task_id in self._leases
            ]
            self._dirty.clear()
        for one in pending:
            try:
                self._write(one)
            except LeaseWriteError as exc:
                logger.error("task %s: could not record its lease (%s)", one.task_id, exc)

    def _write(self, pending: _Pending) -> None:
        """Write or remove a lease record under its task's state lock, unless a newer
        record is already written. Raises :class:`LeaseWriteError`."""
        assert self._queue_dir is not None
        path = lease_path(self._queue_dir, pending.task_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with state_write_lock(state_path_for(self._queue_dir, pending.task_id)):
                if self._written.get(pending.task_id, 0) > pending.seq:
                    return
                if pending.record is None:
                    path.unlink(missing_ok=True)
                else:
                    write_json_atomic(path, pending.record)
                self._written[pending.task_id] = pending.seq
        except OSError as exc:
            raise LeaseWriteError(
                f"task {pending.task_id}: its lease record {path} cannot be written: {exc}"
            ) from exc


def _to_record(lease: _Lease) -> dict[str, Any]:
    o = lease.offer
    return {
        "version": LEASE_FILE_VERSION,
        "task_id": o.task_id,
        "attempt": o.attempt,
        "account": o.account,
        "linux_user": o.linux_user,
        "argv": o.argv,
        "env": o.env,
        "cwd": o.cwd,
        "session_id": o.session_id,
        "start_sha": o.start_sha,
        "agent": lease.agent,
        "phase": lease.phase.value,
        "token": lease.token,
        "restarts": lease.restarts,
        "restart_requests": lease.restart_requests,
        "renewed_at": None if lease.renewed_at is None else lease.renewed_at.isoformat(),
        "reason": lease.reason,
        "result": None if lease.result is None else lease.result.model_dump(mode="json"),
        "push": None if lease.push is None else lease.push.model_dump(mode="json"),
        "stop": None if lease.stop is None else lease.stop.model_dump(mode="json"),
    }


def _from_record(data: dict[str, Any]) -> _Lease:
    if data.get("version") != LEASE_FILE_VERSION:
        raise ValueError(f"unknown lease file version {data.get('version')!r}")
    offer = Offer(
        task_id=str(data["task_id"]),
        attempt=int(data["attempt"]),
        account=str(data["account"]),
        linux_user=str(data["linux_user"]),
        argv=[str(a) for a in data["argv"]],
        env={str(k): str(v) for k, v in data["env"].items()},
        cwd=str(data["cwd"]),
        session_id=data["session_id"],
        start_sha=data["start_sha"],
    )
    renewed = data["renewed_at"]
    renewed_at = None if renewed is None else datetime.fromisoformat(str(renewed))
    if renewed_at is not None and renewed_at.tzinfo is None:
        raise ValueError(f"renewed_at {renewed!r} has no time zone")
    lease = _Lease(
        offer=offer,
        agent=str(data["agent"]),
        phase=Phase(data["phase"]),
        token=data["token"],
        restarts=int(data["restarts"]),
        restart_requests={str(k): str(v) for k, v in data["restart_requests"].items()},
        renewed_at=renewed_at,
        reason=str(data["reason"]),
        result=None if data.get("result") is None else ResultRequest.model_validate(data["result"]),
        push=None if data.get("push") is None else PushRequest.model_validate(data["push"]),
        stop=None if data.get("stop") is None else RenewAnswer.model_validate(data["stop"]),
    )
    return lease
