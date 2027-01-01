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
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

from claude_task_runner.capabilities import Capability

if TYPE_CHECKING:
    from pydantic import BaseModel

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

    UNSUPPORTED_TASK_FIELD = "unsupported_task_field"
    """The task sets a field that has no meaning for the backend. It is refused,
    never ignored."""

    TIER_UNDEFINED = "tier_undefined"
    """The task asks for a tier (its own, ``[queue].model_as_tier``'s or
    ``[queue].default_tier``) that no ``[model_tiers.<name>]`` defines (ADR-0046)."""

    TIER_UNSERVED = "tier_unserved"
    """The task's tier is defined, but no row of it names a backend of a configured
    account that serves the row's (model, effort) on the row's quota pool."""

    DATA_RULE_REFUSED = "data_rule_refused"
    """A data rule that governs the task does not allow the account's provider
    (ADR-0047 section 4)."""

    PROVIDER_REFUSED = "provider_refused"
    """The account's backend, quota pool and model already refused the task: its
    provider's content filter blocked it (``TaskState.provider_refusals``, ADR-0045
    update of 2026-12-18)."""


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
    pool: str | None = None
    """The quota pool the run draws on, or ``None`` for a backend with one quota."""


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
    config_dir: str
    """The account's state root: its ``config_dir``."""
    account: str | None = None
    """The account's name, where a backend keeps per-account state."""
    settings: Settings | None = None
    """The merged settings, for a backend whose argv depends on them (its own
    ``[backends.<name>]`` table, the model table). ``claude`` ignores it."""
    linux_user: str | None = None
    """The Linux user the worker runs as (``None``: the supervisor's own)."""


@runtime_checkable
class ConfiguresWorkerGit(Protocol):
    """A backend that also configures git for its workers.

    Separate from :class:`Backend` on purpose. Adding this method to ``Backend`` would
    make every backend that does not define it -- ``claude``, and every plugin written
    against ``api_version`` 1 -- stop satisfying the protocol, for a method the runner
    only ever calls through ``getattr``. Keeping it here leaves the extension typed and
    checkable (``agy`` asserts it) while ``Backend`` and ``api_version`` are unchanged.
    """

    def worker_git_env(
        self, config_dir: str, account: str | None, settings: Settings | None
    ) -> dict[str, str]:
        """The ``GIT_CONFIG_*`` variables a worker of this account needs, or empty.

        It exists because :meth:`Backend.account_env` is given only ``config_dir``, and
        a backend may need to configure git for per-account state it builds from the
        settings: ``agy`` points ``core.hooksPath`` at the account's hook root, whose
        path carries the digest of the root's content, so every commit its worker makes
        carries a ``Co-Authored-By`` naming the model.

        Every name it returns must be in
        :data:`config.linux_user.ENV_PAIR_NAMES`, since a worker run as another user
        gets them as ``NAME=value`` arguments of the ``sudo ... env`` wrapper and one
        that is not on that list parks the dispatch.

        Called once per dispatch, before :meth:`Backend.prepare`, so it must not require
        the state it names to exist yet. ``account`` or ``settings`` being ``None`` means
        the caller has neither; return what can be built without them, or nothing.
        Raises :class:`BackendUnavailable` when the account cannot start a worker."""
        ...


@runtime_checkable
class Backend(Protocol):
    """One agent CLI the runner can drive."""

    api_version: ClassVar[int]
    settings_model: ClassVar[type[BaseModel] | None]
    """The model of this backend's ``[backends.<name>]`` table, validated when the
    settings load; ``None`` for a backend with no table of its own (``claude`` keeps
    its settings in the top-level ``[claude]``)."""
    name: ClassVar[str]
    """The name accounts use in ``[[accounts]].backend``."""
    data_egress: ClassVar[str]
    """The backend's provider: who receives the prompts and the files the worker
    reads, whatever model it serves (``"anthropic"``, ``"google"``). Data rules allow
    or refuse an account by it (ADR-0047 section 4), and ``account list`` shows it."""
    requires_linux_user: ClassVar[bool]
    """Whether a worker must run as its own Linux user, through ``sudo -n -u``. A backend
    whose guard is a hook the worker's own user runs (``agy``) is a request, not a
    barrier, unless that user cannot write what the hook runs: an account of it
    without a ``linux_user`` is a configuration error and is refused when the
    settings load, and a dispatch without ``sudo`` is refused again."""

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
        self, settings: Settings, queue_path: Path, account: AccountSettings
    ) -> UsageSource:
        """The source of this account's quota readings (ADR-0045). ``queue_path``
        is the queue directory, where a source may keep its captures. A backend
        with several quota pools gives each pool its own account (``account.pool``),
        and so its own source."""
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

    def prepare(self, request: SpawnRequest) -> None:
        """Per-run setup of the account for the task in ``request``, before
        :meth:`build_argv`. Idempotent."""
        ...

    def resolve_model(
        self, model: str, effort: str, settings: Settings
    ) -> ModelResolution | Refusal:
        """How this backend serves ``model`` at ``effort``, or why it will not."""
        ...

    def pools(self, table: Mapping[str, Any]) -> list[str]:
        """The quota pools of this backend given its ``[backends.<name>]`` table: empty
        for a backend with one quota, else one name per pool. An account that names a
        pooled backend and no pool is expanded into one account per pool when the
        settings load."""
        ...

    def check_task(self, task: Task, settings: Settings) -> Refusal | None:
        """Why this backend will not run ``task`` whatever the account: a field it
        sets that has no meaning here, or that the backend's settings do not say how to
        honour (never silently ignored), or ``None``."""
        ...

    def capabilities(self, config_dir: str, settings: Settings) -> Capabilities:
        """What this backend can give a worker on the account at ``config_dir`` now."""
        ...

    def workspace(self, task: Task, settings: Settings) -> Path | None:
        """The directory a worker of this backend runs ``task`` in, when it is not the
        task's ``working_dir``; ``None`` to run in the task's own. The dispatch puts it
        in place of ``working_dir`` everywhere: the hooks' ``TASK_WORKING_DIR``, the
        worker's directory, the git checks and the output gate. Raises
        :class:`BackendUnavailable` when it cannot be named."""
        ...

    def after_run(
        self, config_dir: str, account: str | None, settings: Settings | None
    ) -> str | None:
        """Why the account may not be trusted after a worker ran, or ``None``: the
        backend's check that the guard the worker ran under is as it was built (for
        ``agy``, that the worker did not change the hook root). The run is recorded as
        failed with the reason and the account takes no more tasks until the operator
        clears it."""
        ...

    def repair_after_run(
        self,
        task_id: str,
        queue_dir: Path,
        linux_user: str | None,
        settings: Settings | None,
        started_at: datetime | None,
    ) -> list[str]:
        """Put right, as the worker's user, what the worker left that the operator cannot use
        (for ``agy``, the group read and write its tools leave off), after every run that is
        recorded; ``started_at`` is when the run began, before which the worker made
        nothing. Returns what could not be done, which the caller logs; it never changes
        the run's outcome, and it never raises."""
        ...

    def doctor_checks(self, settings: Settings, queue_dir: Path) -> list[Callable[[], Any]]:
        """Zero-argument doctor checks for this backend, in the order to run them.
        ``queue_dir`` is the queue the doctor was asked about, which may not exist."""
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
            "check_task",
            "pools",
            "capabilities",
            "after_run",
            "repair_after_run",
            "doctor_checks",
            "settings_model",
            "requires_linux_user",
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
