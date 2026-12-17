"""The supervisor's lease table (ADR-0048 sections 2 and 7).

A task dispatched to an account that an agent serves is *offered*; the agent that
serves the account takes it on a **lease**: the task, its attempt, a token unique to
the grant, and a TTL. The table is the one place that decides what an agent's message
about a lease may do:

* **Renewal.** A renewal with the current token restarts the TTL from the supervisor's
  own receipt (its monotonic clock: neither side compares the other's clock).
* **Expiry and the regrant grace.** A lease not renewed for ``lease_ttl_s`` expires.
  Its task is not offered again until ``regrant_grace_s`` after that, which covers a
  stop that took longer than the agent's kill margin.
* **Fencing.** Every message about a lease carries its token; anything but the current
  one is :attr:`~agent.protocol.ErrorCode.STALE_LEASE`, logged with what was refused.
* **Restart.** Only while the lease is current by the supervisor's clock, only when the
  account may take a task now (``admit``), at most ``max_restarts`` times an attempt,
  and idempotent by request id: a retry gets the same new token.
* **hello.** An agent that says hello is told every lease held for its accounts and is
  given no new work until it has settled each (renewed, restarted, released or
  reported).
* **A worker that could not be stopped** holds its task: nothing is offered for it until
  the agent reports the worker gone or the operator releases it.

The dispatch thread of an attempt follows its lease through :meth:`LeaseTable.next_event`
and asks for the worker to be stopped with :meth:`LeaseTable.request_stop`; what the
agent sends arrives there as :class:`LeaseEvent` values.

The grant, restart, release, result and push of a lease are written to
``<queue>/.claude_task_runner/leases/<task_id>.json`` under the task's state lock
(:func:`queue.store.state_write_lock`), so a restarted supervisor reloads them
(:meth:`LeaseTable.load`) and gives every lease it holds a fresh TTL from its restart:
nothing could have been granted again while it was down. A renewal changes only the
in-memory expiry and is not written.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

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
from claude_task_runner.queue.store import (
    queue_runtime_dir,
    state_path_for,
    state_write_lock,
    write_json_atomic,
)

logger = logging.getLogger(__name__)

LEASES_DIR = "leases"
"""Under the queue's runtime directory: one ``<task_id>.json`` per lease on record."""

LEASE_FILE_VERSION = 1


class LeaseError(Exception):
    """A lease message the table refuses, with the protocol's error code."""

    def __init__(self, code: ErrorCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail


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
    """The push is reported: the lease has ended."""
    RELEASED = "released"
    """Given back by the agent, withdrawn, or refused a restart: the task is free."""
    EXPIRED = "expired"
    """Not renewed in time; the task is free once the regrant grace has passed."""
    UNSTOPPABLE = "unstoppable"
    """Its worker could not be stopped: the task is held until that is settled."""


_LIVE = frozenset({Phase.HELD, Phase.RESULTED})
"""The phases in which an agent's messages about the lease are accepted."""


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
    stop: RenewAnswer | None = None
    reason: str = ""
    result: ResultRequest | None = None
    """The worker's result, kept so a restarted supervisor's follower has it."""
    offered_at: float = 0.0
    events: deque[LeaseEvent] = field(default_factory=deque)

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


def leases_dir(queue_dir: Path) -> Path:
    return queue_runtime_dir(queue_dir) / LEASES_DIR


def lease_path(queue_dir: Path, task_id: str) -> Path:
    return leases_dir(queue_dir) / f"{task_id}.json"


def lease_is_live(queue_dir: Path, task_id: str) -> bool:
    """Whether ``task_id`` has a lease on record that an agent may still act on: held,
    resulted, expired in its grace, or held for a worker that could not be stopped.

    The reapers leave such a task alone: its dispatch thread, or the follower a restarted
    supervisor starts for it, records its run. A file that cannot be read may be a live
    lease, so it counts as one, with an ERROR.
    """
    path = lease_path(queue_dir, task_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        logger.error("task %s: its lease file %s cannot be read (%s)", task_id, path, exc)
        return True
    phase = data.get("phase") if isinstance(data, dict) else None
    return phase not in (Phase.DONE.value, Phase.RELEASED.value)


def _new_token() -> str:
    return secrets.token_urlsafe(24)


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
        held, so it must not wait on anything that waits on the table. ``queue_dir`` ``None`` keeps
        nothing on disk."""
        self._settings = settings
        self._agents = {a.name: a for a in agents}
        self._account_agent = account_agent
        self._clock = clock
        self._queue_dir = queue_dir
        self._admit = admit
        self._cond = threading.Condition()
        self._leases: dict[str, _Lease] = {}
        self._unsettled: dict[str, set[str]] = {}
        """Per agent that said hello: the leases it has not settled yet."""

    # -- the dispatch thread's side -------------------------------------------------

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
        if lease.phase in (Phase.DONE, Phase.RELEASED):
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
                "is held until the agent reports it gone or the operator releases it"
            )
        raise LeaseBusy(f"task {task_id} has a lease in phase {lease.phase.value}")

    def wait_taken(self, task_id: str) -> bool:
        """Wait up to ``[agent_api] offer_timeout_s`` for ``task_id``'s offer to be taken.

        ``False`` when no agent took it: the offer is withdrawn, and the caller defers
        the task. ``True`` once it is taken (its ``taken`` event stays for the follower).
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
                self._cond.wait(remaining)

    def withdraw(self, task_id: str) -> bool:
        """Withdraw an offer no agent took. ``False`` when it was taken meanwhile."""
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is None or lease.phase is not Phase.OFFERED:
                return False
            del self._leases[task_id]
            return True

    def next_event(self, task_id: str, timeout_s: float) -> LeaseEvent | None:
        """The next event of ``task_id``'s lease, waiting ``timeout_s`` at most."""
        with self._cond:
            deadline = self._now() + timeout_s
            while True:
                self._expire_due()
                lease = self._leases.get(task_id)
                if lease is not None and lease.events:
                    return lease.events.popleft()
                remaining = deadline - self._now()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def request_stop(self, task_id: str, status: RenewStatus, detail: str) -> None:
        """Answer the lease's next renewal with ``status`` (``cap_reached`` or ``stop``)."""
        if status not in (RenewStatus.CAP_REACHED, RenewStatus.STOP):
            raise ValueError(f"not a stop: {status}")
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is not None and lease.phase in _LIVE:
                lease.stop = RenewAnswer(status=status, detail=detail)

    def offer_of(self, task_id: str) -> Offer | None:
        """What ``task_id``'s lease was offered with: its account, user and attempt."""
        with self._cond:
            lease = self._leases.get(task_id)
            return None if lease is None else lease.offer

    def phase(self, task_id: str) -> Phase | None:
        with self._cond:
            self._expire_due()
            lease = self._leases.get(task_id)
            return None if lease is None else lease.phase

    def forget(self, task_id: str) -> None:
        """Drop an ended lease (done or released) and its file. A lease in its grace or
        held for an unstoppable worker stays."""
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is None or lease.phase not in (Phase.DONE, Phase.RELEASED):
                return
            del self._leases[task_id]
        self._remove_file(task_id)

    def operator_release(self, task_id: str) -> bool:
        """The operator frees a task held for a worker that could not be stopped."""
        with self._cond:
            lease = self._leases.get(task_id)
            if lease is None or lease.phase is not Phase.UNSTOPPABLE:
                return False
            self._end(lease, Phase.RELEASED, "released by the operator")
        return True

    # -- the agent's side -------------------------------------------------------------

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
            held = [
                lease
                for lease in self._leases.values()
                if lease.agent == agent and lease.phase in _LIVE
            ]
            self._unsettled[agent] = {lease.offer.task_id for lease in held}
            grants = [lease.grant() for lease in held]
        logger.info(
            "agent %s said hello: %d slot(s), %d lease(s) to settle",
            agent,
            request.slots,
            len(grants),
        )
        return HelloReply(
            renew_interval_s=self._settings.renew_interval_s,
            lease_ttl_s=self._settings.lease_ttl_s,
            kill_margin_s=self._settings.kill_margin_s,
            lease_poll_s=self._settings.lease_poll_s,
            leases=grants,
        )

    def take(self, agent: str, wait_s: float) -> Grant | None:
        """Grant ``agent`` the oldest offer for its accounts, waiting ``wait_s`` at most."""
        self._entry(agent)
        with self._cond:
            unsettled = self._unsettled.get(agent)
            if unsettled is None:
                raise LeaseError(ErrorCode.UNSETTLED, "say hello first")
            if unsettled:
                raise LeaseError(
                    ErrorCode.UNSETTLED,
                    f"settle these leases first: {', '.join(sorted(unsettled))}",
                )
            deadline = self._now() + wait_s
            while True:
                self._expire_due()
                offers = [
                    lease
                    for lease in self._leases.values()
                    if lease.agent == agent and lease.phase is Phase.OFFERED
                ]
                if offers:
                    lease = min(offers, key=lambda one: one.offered_at)
                    lease.phase = Phase.HELD
                    lease.token = _new_token()
                    lease.expires_at = self._now() + self._settings.lease_ttl_s
                    self._persist(lease)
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
                self._cond.wait(remaining)

    def renew(self, agent: str, request: RenewRequest) -> RenewReply:
        """Renew each lease named, and forward its worker's lines to its follower."""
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
                self._settle(agent, item.task_id)
                if item.events:
                    lease.events.append(LeaseEvent(EventKind.LINES, lines=tuple(item.events)))
                answers[item.task_id] = lease.stop or RenewAnswer(status=RenewStatus.OK)
            self._cond.notify_all()
        return RenewReply(leases=answers)

    def restart(self, agent: str, request: RestartRequest) -> Grant:
        """A new token for the same attempt, whose worker is gone (ADR-0048 section 7)."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._leases.get(request.task_id)
            if lease is not None and request.request_id in lease.restart_requests:
                issued = lease.restart_requests[request.request_id]
                if lease.phase is Phase.HELD and lease.token == issued and lease.agent == agent:
                    return lease.grant()
            lease = self._live(agent, request.task_id, request.token, "restart")
            if lease.phase is not Phase.HELD:
                raise LeaseError(ErrorCode.REFUSED, "the worker's result is already in")
            if lease.restarts >= self._settings.max_restarts:
                self._end(
                    lease,
                    Phase.RELEASED,
                    f"restart refused: the attempt was restarted {lease.restarts} time(s), "
                    f"the most [agent_api] max_restarts allows",
                )
                raise LeaseError(ErrorCode.REFUSED, lease.reason)
            why_not = self._admit(lease.offer.account)
            if why_not is not None:
                self._end(lease, Phase.RELEASED, f"restart refused: {why_not}")
                raise LeaseError(ErrorCode.REFUSED, lease.reason)
            lease.token = _new_token()
            lease.restarts += 1
            lease.restart_requests[request.request_id] = lease.token
            lease.expires_at = self._now() + self._settings.lease_ttl_s
            lease.stop = None
            self._settle(agent, request.task_id)
            self._persist(lease)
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

    def release(self, agent: str, request: ReleaseRequest) -> None:
        """The agent gives the lease back, or reports its unstoppable worker gone."""
        self._entry(agent)
        with self._cond:
            lease = self._leases.get(request.task_id)
            if (
                lease is not None
                and lease.phase is Phase.UNSTOPPABLE
                and lease.agent == agent
                and lease.token == request.token
                and request.reason == "worker_gone"
            ):
                self._end(lease, Phase.RELEASED, "the worker that could not be stopped is gone")
                return
            lease = self._live(agent, request.task_id, request.token, "release")
            self._settle(agent, request.task_id)
            text = request.reason + (f": {request.detail}" if request.detail else "")
            if request.reason == "terminate_failed":
                lease.phase = Phase.UNSTOPPABLE
                lease.reason = text
                lease.expires_at = None
                self._persist(lease)
                lease.events.append(LeaseEvent(EventKind.RELEASED, detail=text))
                self._cond.notify_all()
                logger.error(
                    "task %s: agent %s could not stop its worker; the task is held (%s)",
                    request.task_id,
                    agent,
                    text,
                )
                return
            self._end(lease, Phase.RELEASED, text)

    def result(self, agent: str, request: ResultRequest) -> None:
        """The worker's outcome; the lease lives on until the push is reported."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._live(agent, request.task_id, request.token, "result")
            if lease.phase is not Phase.HELD:
                raise LeaseError(ErrorCode.REFUSED, "the result is already in")
            lease.phase = Phase.RESULTED
            lease.result = request.model_copy(update={"events": []})
            lease.expires_at = self._now() + self._settings.lease_ttl_s
            self._settle(agent, request.task_id)
            self._persist(lease)
            if request.events:
                lease.events.append(LeaseEvent(EventKind.LINES, lines=tuple(request.events)))
            lease.events.append(LeaseEvent(EventKind.RESULT, result=request))
            self._cond.notify_all()

    def push(self, agent: str, request: PushRequest) -> None:
        """The agent's push report, after the result: the lease ends."""
        self._entry(agent)
        with self._cond:
            self._expire_due()
            lease = self._live(agent, request.task_id, request.token, "push")
            if lease.phase is not Phase.RESULTED:
                raise LeaseError(ErrorCode.REFUSED, "a push is reported after the result")
            lease.events.append(LeaseEvent(EventKind.PUSH, push=request))
            self._end(lease, Phase.DONE, f"push {request.status}")

    # -- loading ----------------------------------------------------------------------

    def load(self) -> list[str]:
        """Reload the leases on record after a restart, each with a fresh TTL (an
        expired one with a fresh grace). Returns the task ids loaded."""
        if self._queue_dir is None:
            return []
        directory = leases_dir(self._queue_dir)
        loaded: list[str] = []
        if not directory.is_dir():
            return loaded
        with self._cond:
            for path in sorted(directory.glob("*.json")):
                try:
                    lease = _from_record(json.loads(path.read_text(encoding="utf-8")))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    logger.error("lease file %s cannot be read (%s); it is ignored", path, exc)
                    continue
                if lease.phase in _LIVE:
                    lease.expires_at = self._now() + self._settings.lease_ttl_s
                    if lease.result is not None:
                        # The result's lines are in the stdout log already, as the
                        # follower before the restart wrote them on receipt.
                        lease.events.append(LeaseEvent(EventKind.RESULT, result=lease.result))
                elif lease.phase is Phase.EXPIRED:
                    lease.free_at = self._now() + self._settings.regrant_grace_s
                elif lease.phase is not Phase.UNSTOPPABLE:
                    continue
                self._leases[lease.offer.task_id] = lease
                loaded.append(lease.offer.task_id)
        return loaded

    def held(self) -> list[tuple[str, Phase]]:
        """The task ids and phases of every lease in the table."""
        with self._cond:
            self._expire_due()
            return [(tid, lease.phase) for tid, lease in self._leases.items()]

    # -- internals --------------------------------------------------------------------

    def _now(self) -> float:
        return self._clock.monotonic()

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
        if lease.token != token:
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

    def _end(self, lease: _Lease, phase: Phase, reason: str) -> None:
        lease.phase = phase
        lease.reason = reason
        lease.expires_at = None
        for unsettled in self._unsettled.values():
            unsettled.discard(lease.offer.task_id)
        if phase is not Phase.DONE:
            lease.events.append(LeaseEvent(EventKind.RELEASED, detail=reason))
            logger.info("task %s's lease ended: %s", lease.offer.task_id, reason)
        self._persist(lease)
        self._cond.notify_all()

    def _expire_due(self) -> None:
        now = self._now()
        for lease in self._leases.values():
            if lease.phase in _LIVE and lease.expires_at is not None and now >= lease.expires_at:
                lease.phase = Phase.EXPIRED
                lease.expires_at = None
                lease.free_at = now + self._settings.regrant_grace_s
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
                self._persist(lease)
                self._cond.notify_all()

    def _persist(self, lease: _Lease) -> None:
        if self._queue_dir is None:
            return
        task_id = lease.offer.task_id
        path = lease_path(self._queue_dir, task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with state_write_lock(state_path_for(self._queue_dir, task_id)):
                write_json_atomic(path, _to_record(lease))
        except OSError as exc:
            # The lease lives on in memory; a supervisor restart before the next write
            # would not find it, and its agent's next hello then treats it as stale.
            logger.error("task %s: could not record its lease (%s)", task_id, exc)

    def _remove_file(self, task_id: str) -> None:
        if self._queue_dir is None:
            return
        try:
            with state_write_lock(state_path_for(self._queue_dir, task_id)):
                lease_path(self._queue_dir, task_id).unlink(missing_ok=True)
        except OSError as exc:
            logger.error("task %s: could not remove its lease file (%s)", task_id, exc)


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
        "reason": lease.reason,
        "result": None if lease.result is None else lease.result.model_dump(mode="json"),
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
    lease = _Lease(
        offer=offer,
        agent=str(data["agent"]),
        phase=Phase(data["phase"]),
        token=data["token"],
        restarts=int(data["restarts"]),
        restart_requests={str(k): str(v) for k, v in data["restart_requests"].items()},
        reason=str(data["reason"]),
        result=None if data.get("result") is None else ResultRequest.model_validate(data["result"]),
    )
    return lease
