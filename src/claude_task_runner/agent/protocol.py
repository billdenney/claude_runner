"""The lease protocol between an agent and the supervisor (ADR-0048 section 4).

A small versioned HTTP API: every route is ``POST /v1/<name>`` with a JSON body and
a JSON answer. The agent is always the client. Every request carries the agent's key
as ``Authorization: Bearer``; every message about a lease carries the lease's token,
and the supervisor rejects a token that is not the lease's current one
(:attr:`ErrorCode.STALE_LEASE`).

The models are strict (``extra="forbid"``) on both sides, so a message from a newer
or older peer that does not match fails loudly as :attr:`ErrorCode.BAD_REQUEST`
instead of being read in part.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

API_VERSION = "v1"
"""The path prefix of every route, and the protocol version ``hello`` names."""

MAX_BODY_BYTES = 8 * 1024 * 1024
"""The largest request or answer body either side reads. A renewal carries the
events since the last one, which stay well below this at one renewal a minute."""


class Route(StrEnum):
    """The routes, ``POST /v1/<value>``."""

    HELLO = "hello"
    LEASE = "lease"
    RENEW = "renew"
    RESTART = "restart"
    RELEASE = "release"
    RESULT = "result"
    PUSH = "push"


def route_path(route: Route) -> str:
    """``/v1/<route>``."""
    return f"/{API_VERSION}/{route.value}"


class ErrorCode(StrEnum):
    """The ``error`` of an error answer, and the HTTP status each is sent with."""

    UNAUTHORIZED = "unauthorized"
    BAD_REQUEST = "bad_request"
    NOT_FOUND = "not_found"
    NOT_YOURS = "not_yours"
    STALE_LEASE = "stale_lease"
    UNSETTLED = "unsettled"
    REFUSED = "refused"
    INTERNAL = "internal"
    """The supervisor failed (a bug, a lease it could not write): not a refusal, so the
    agent retries as it does when the link is down."""

    @property
    def http_status(self) -> int:
        return _HTTP_STATUS[self]


_HTTP_STATUS = {
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.BAD_REQUEST: 400,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.NOT_YOURS: 403,
    ErrorCode.STALE_LEASE: 409,
    ErrorCode.UNSETTLED: 409,
    ErrorCode.REFUSED: 409,
    ErrorCode.INTERNAL: 500,
}


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ErrorReply(_Message):
    """Any refused request. An unauthorized one gets the code and nothing else."""

    error: ErrorCode
    detail: str = ""


class Grant(_Message):
    """A task granted to an agent on a lease: what the agent needs to start its worker.

    On the supervisor's host (rollout step 1) the supervisor prepares the account and
    builds the worker's command line; the agent wraps it to run as ``linux_user`` in a
    unit of its own.
    """

    task_id: str
    attempt: int = Field(ge=1)
    token: str
    account: str
    linux_user: str
    argv: list[str] = Field(min_length=1)
    env: dict[str, str]
    cwd: str
    session_id: str | None = None
    start_sha: str | None = None
    restarts: int = Field(default=0, ge=0)


class HelloRequest(_Message):
    """An agent connects: who it is, which accounts it serves, and its slots."""

    protocol: Literal["v1"] = "v1"
    agent: str
    accounts: list[str]
    slots: int = Field(ge=0)


class HelloReply(_Message):
    """The lease timings, and every lease the supervisor holds for the agent's accounts.

    The agent settles each listed lease (renew, restart or release) before it is given
    new work (ADR-0048 section 7).
    """

    protocol: Literal["v1"] = "v1"
    renew_interval_s: float
    lease_ttl_s: float
    kill_margin_s: float
    lease_poll_s: float
    leases: list[Grant]
    unstoppable: list[Grant] = Field(default_factory=list)
    """The leases of workers the agent could not stop. They need no settling: the agent
    reports each gone (``release`` with ``worker_gone``) once its unit is."""


class LeaseRequest(_Message):
    """Ask for work for one free slot; a long poll."""

    free_slots: int = Field(ge=1)


class LeaseReply(_Message):
    """A grant, or none when nothing came within the poll."""

    grant: Grant | None = None


WorkerState = Literal["starting", "running", "exited", "gone"]
"""What the agent knows of a lease's worker when it renews."""


class RenewItem(_Message):
    """One lease in a renewal, with the worker's output lines since the last one."""

    task_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    worker: WorkerState
    events: list[str] = Field(default_factory=list)


class RenewRequest(_Message):
    """Every lease the agent holds, in one request, each once."""

    leases: list[RenewItem]

    @model_validator(mode="after")
    def _each_task_once(self) -> RenewRequest:
        ids = [item.task_id for item in self.leases]
        twice = sorted({task_id for task_id in ids if ids.count(task_id) > 1})
        if twice:
            raise ValueError(f"a renewal names each lease once; twice: {', '.join(twice)}")
        return self


class RenewStatus(StrEnum):
    """The supervisor's answer for one lease of a renewal."""

    OK = "ok"
    """Renewed: the lease's TTL starts again from the supervisor's receipt."""
    STALE_LEASE = "stale_lease"
    """Not the current token, or the lease is gone: stop the worker, remove the workspace."""
    CAP_REACHED = "cap_reached"
    """The task reached a cap: stop the worker; the lease stays to report the result."""
    STOP = "stop"
    """The supervisor wants the worker stopped (cancelled, a stuck loop): as cap_reached."""


class RenewAnswer(_Message):
    status: RenewStatus
    detail: str = ""


class RenewReply(_Message):
    """One answer per lease of the request, by task id."""

    leases: dict[str, RenewAnswer]


class RestartRequest(_Message):
    """Restart a lease whose worker is gone: a new token for the same attempt.

    ``request_id`` makes it idempotent: a retry of the same request gets the same new
    token, so a lost answer costs nothing.
    """

    task_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    request_id: str = Field(min_length=8, max_length=128)


class RestartReply(_Message):
    grant: Grant


ReleaseReason = Literal[
    "workspace_unusable", "restart_failed", "terminate_failed", "worker_gone", "deadline"
]
"""Why an agent gives a lease back. ``terminate_failed`` holds the task until the agent
reports ``worker_gone`` for it; the others release it."""


class ReleaseRequest(_Message):
    task_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    reason: ReleaseReason
    detail: str = ""


StopCause = Literal["none", "deadline", "stop", "cap_reached", "stale_lease"]
"""Who stopped the worker, if anyone did: nobody, its deadline, or the supervisor."""


class ResultRequest(_Message):
    """The worker has exited: its outcome. The lease stays until the push is reported."""

    task_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    exit_code: int
    stopped_by: StopCause = "none"
    stderr_tail: str = ""
    events: list[str] = Field(default_factory=list)


PushStatus = Literal["pushed", "nothing", "failed", "skipped"]
"""``nothing``: no commit to push; ``skipped``: not attempted (past the deadline, or no
acknowledged renewal); ``failed``: the push was attempted and failed."""


class PushRequest(_Message):
    """The agent's push of the worker's branch (ADR-0048 section 6). Ends the lease."""

    task_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    status: PushStatus
    branch: str | None = None
    commit: str | None = None
    detail: str = ""


class Ack(_Message):
    """The answer to a request that needs no other."""

    ok: Literal[True] = True
