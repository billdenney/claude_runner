"""The interface between the runner and the agent CLI it drives (ADR-0045).

The runner knows one thing about a worker: it is a subprocess that takes a
prompt and prints a stream of events ending in a result. Everything that
depends on which CLI it is lives behind :class:`Backend`: its argv, its
environment, its stream format, where it keeps a session, how its quota is
read, which models and efforts it serves, and what it can promise a task.
A backend registers itself in the ``claude_task_runner.backends`` entry-point
group (see :mod:`claude_task_runner.backends.registry`), as a separate package
does; ``claude`` is the one built in.

The modules that exchange these types import this module only. The normalised
stream events and :class:`~claude_task_runner.runner.stream.StreamSummary`
are the runner's own and stay where the dispatcher already reads them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

from claude_task_runner.capabilities import Capability

if TYPE_CHECKING:
    from claude_task_runner.config.schema import AccountSettings, Settings
    from claude_task_runner.queue.schema import Task
    from claude_task_runner.runner.session import SpawnPlan
    from claude_task_runner.runner.stream import StreamSummary
    from claude_task_runner.usage.source import UsageSource

API_VERSION = 1
"""The interface version a backend must declare as ``api_version``. A plugin that
declares another is refused at load, naming its distribution."""


class BackendUnavailable(RuntimeError):
    """The backend cannot start a worker for this account right now: a binary or
    a directory it needs is missing, or the account is not signed in. The message
    is shown to the operator as the reason the task could not start."""


class RefusalCode(StrEnum):
    """Why a backend will not serve a task: one code per kind of refusal."""

    MODEL_UNSUPPORTED = "model_unsupported"
    """The backend does not serve the task's model."""

    EFFORT_UNSUPPORTED = "effort_unsupported"
    """The backend serves the model but not at the task's effort. It never
    substitutes another effort; a mapping is the operator's explicit choice."""

    CAPABILITY_MISSING = "capability_missing"
    """The task needs a capability the backend cannot give this account."""

    BACKEND_UNAVAILABLE = "backend_unavailable"
    """The account's backend is off, not installed, or does not load."""

    NO_ACCOUNT_SERVES = "no_account_serves"
    """Several accounts refuse the task for different reasons; each is named in the
    detail."""


@dataclass(frozen=True)
class Refusal:
    """A typed reason a backend will not serve a task. Shown in the dispatch log,
    in a parked task's ``deferred_reason`` and in ``account list``."""

    code: RefusalCode
    detail: str

    def __str__(self) -> str:
        return f"{self.code.value}: {self.detail}"


@dataclass(frozen=True)
class ModelResolution:
    """How a backend serves one (model, effort) pair."""

    model: str
    """The model id the backend is started with."""
    effort: str
    """The effort the backend is started with. Equal to the task's unless the
    operator mapped it, in which case the dispatch log names both."""


@dataclass(frozen=True)
class Capabilities:
    """What a backend can give a worker on one account now."""

    provided: frozenset[Capability]
    refusals: Mapping[Capability, str] = field(default_factory=dict)
    """For a capability not provided, why: shown in the refusal."""

    def missing(self, needs: Iterable[Capability]) -> list[Capability]:
        """The members of ``needs`` that are not provided, in order."""
        return [c for c in needs if c not in self.provided]


@dataclass(frozen=True)
class SpawnRequest:
    """Everything :meth:`Backend.build_argv` needs to build one attempt's argv."""

    task: Task
    plan: SpawnPlan
    executable: str
    add_dirs: list[Path]
    model: str
    """The model the backend is started with: :attr:`ModelResolution.model`."""
    effort: str
    """The effort the backend is started with: :attr:`ModelResolution.effort`."""


@runtime_checkable
class Backend(Protocol):
    """One agent CLI the runner can drive."""

    api_version: ClassVar[int]
    name: ClassVar[str]
    """The name accounts use in ``[[accounts]].backend``."""
    data_egress: ClassVar[str]
    """Who receives the prompts and the files the worker reads, for the operator's
    ``account list``: ``"anthropic"``, ``"google"``."""

    def default_executable(self, settings: Settings) -> str:
        """The executable to start, from this backend's settings."""
        ...

    def account_env(self, config_dir: str) -> dict[str, str]:
        """The variables to add to the worker's environment for the account whose
        state root is ``config_dir``, in the order the ``sudo ... env`` prefix
        names them. Empty when the worker runs with the supervisor's own.
        Raises :class:`BackendUnavailable` when the account cannot start one."""
        ...

    def build_argv(self, request: SpawnRequest) -> list[str]:
        """The worker's argv for one attempt, without any ``sudo`` prefix."""
        ...

    def parse_lines(
        self, lines: Iterable[str | bytes], *, summary: StreamSummary | None = None
    ) -> Iterator[Any]:
        """Yield the normalised events of ``lines``, updating ``summary`` before
        each is yielded. The dispatcher ticks its heartbeat once per event."""
        ...

    def usage_source(
        self, settings: Settings, queue_path: Path, config_dir: str, linux_user: str | None
    ) -> UsageSource:
        """The source of this account's quota readings (ADR-0045). ``queue_path``
        is the queue directory, where a source may keep its captures; ``linux_user``
        is the user the account's workers run as, whose state the source reads."""
        ...

    def policy_dir(self, account: AccountSettings, settings: Settings) -> str:
        """The directory that holds the account's ``runner-account.toml``, as text; ``""``
        for none, and the defaults apply. For ``claude`` it is the account's own
        ``config_dir``. A backend whose ``config_dir`` is its worker's home, which the
        supervisor may not be able to enter, keeps the file somewhere the operator owns."""
        ...

    def session_exists(self, session_id: str, config_dir: str, linux_user: str | None) -> bool:
        """Whether resuming ``session_id`` can work for the account at ``config_dir``
        whose workers run as ``linux_user`` (``None``: the supervisor's own user)."""
        ...

    def prepare(self, config_dir: str, working_dir: Path, linux_user: str | None) -> None:
        """Per-run setup of the account (whose workers run as ``linux_user``) for a task in
        ``working_dir``. Idempotent."""
        ...

    def resolve_model(
        self, model: str, effort: str, settings: Settings
    ) -> ModelResolution | Refusal:
        """How this backend serves ``model`` at ``effort``, or why it will not."""
        ...

    def capabilities(self, config_dir: str, settings: Settings) -> Capabilities:
        """What this backend can give a worker on the account at ``config_dir`` now."""
        ...

    def doctor_checks(self, settings: Settings) -> list[Callable[[], Any]]:
        """Zero-argument doctor checks for this backend, in the order to run them."""
        ...


def check_backend(backend: object, *, source: str) -> Backend:
    """``backend`` as a :class:`Backend`, or a ``TypeError`` naming ``source``.

    The registry calls this for every backend it loads, so a plugin that does not
    implement the interface, or declares another ``api_version``, fails at load
    with the distribution's name rather than at its first dispatch.
    """
    missing = [
        name
        for name in (
            "api_version",
            "name",
            "data_egress",
            "default_executable",
            "account_env",
            "build_argv",
            "parse_lines",
            "session_exists",
            "policy_dir",
            "usage_source",
            "prepare",
            "resolve_model",
            "capabilities",
            "doctor_checks",
        )
        if not hasattr(backend, name)
    ]
    if missing:
        raise TypeError(f"backend from {source} does not implement: {', '.join(missing)}")
    version = getattr(backend, "api_version", None)
    if version != API_VERSION:
        raise TypeError(
            f"backend from {source} declares api_version {version!r}; this runner "
            f"implements {API_VERSION}"
        )
    return backend  # type: ignore[return-value]
