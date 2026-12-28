"""Pydantic models for queue v2 schema.

Every persisted file carries ``schema_version: 2`` so future migrations have a
known starting point. See ADR-0007 (no migration of v1 data) and ADR-0014
(every cutoff is a setting).

Three primary entities:

* ``Task`` — the input description, written to ``<queue>/todo/<id>.yaml`` by
  the operator (or by ``/runner-add-task``). Static across attempts.
* ``TaskState`` — the runtime status, written to
  ``<queue>/.claude_task_runner/state/<id>.yaml`` by the runner. Mutates as
  attempts run.
* ``RunRecord`` — one entry per attempt within a TaskState's ``runs`` list,
  capturing tokens, cost, duration, errors.

Plus ``SidecarRequest`` / ``SidecarResponse`` / ``SidecarQuestion`` for the
stop-and-ask protocol; see ``queue/sidecar.py`` for the handler.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated, ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from claude_task_runner.capabilities import DEFAULT_CAPABILITIES, Capability, parse_capabilities
from claude_task_runner.process_signals import PID_T_MAX

CURRENT_SCHEMA_VERSION = 2

STATE_SCHEMA_VERSION: Final = 3
"""The ``schema_version`` a :class:`TaskState` and its :class:`RunRecord` entries are
written with. Version 3 added the tier, model, effort and session fields of
ADR-0046; a runner that predates them refuses a version-3 file by its version,
instead of by the first key it does not know."""

READABLE_STATE_SCHEMA_VERSIONS = (CURRENT_SCHEMA_VERSION, STATE_SCHEMA_VERSION)
"""The state versions this runner reads. A version-2 file is a version-3 one with
none of the new fields set, and is written back as version 3."""


def _as_state_schema_version(value: object) -> object:
    """Read a readable state ``schema_version`` as :data:`STATE_SCHEMA_VERSION`, so
    a version-2 state or run record is written back as version 3."""
    if value in READABLE_STATE_SCHEMA_VERSIONS and not isinstance(value, bool):
        return STATE_SCHEMA_VERSION
    return value


DEFAULT_MODEL = "claude-opus-5-5"
"""The model a task runs when it names no model and no tier and the queue sets no
``[queue].default_tier`` (ADR-0046 section 2, step 5)."""

ReadinessKind = Literal["file", "sidecar_response"]
"""The mechanical predicate a :class:`ReadinessRequirement` checks. Extend
this Literal (and :mod:`claude_task_runner.runner.readiness`'s evaluator) to
add new no-AI gate types. See ADR-0030."""

TaskStatus = Literal[
    "pending",
    "running",
    "awaiting_sidecar",
    "deferred",
    "possibly_hung",
    "completed",
    "failed",
    "failed_circuit_breaker",
    "weekly_paused",
]
"""Lifecycle states a task can occupy in its state YAML.

``deferred`` is a *parked* state, distinct from ``failed``, and never
trips the circuit breaker. The pre-dispatch hook parks a task there in
three ways (ADR-0026, ADR-0042): exit 1, a temporary wait the orchestrator
re-checks once ``next_eligible_at`` passes (re-running the hook); exit 66,
blocked on input files, held (:attr:`TaskState.hold`) until one of the
named files appears, changes or disappears; exit 79, the task is not
needed, held for the operator's review until ``queue release``. The
selector's own gates park it there too, each under its own
``deferred_reason`` prefix. Contrast ``failed`` (a real attempt that
errored, counted toward the breaker)."""

HoldKind = Literal["input", "review"]
"""What a :class:`TaskHold` waits for. ``input``: a change to one of the
files the pre-dispatch hook named; ``review``: the operator's
``queue release``. See ADR-0042."""

Effort = Annotated[str, Field(min_length=1)]
"""Free-form string. The schema cannot check it, because the accepted set
for each model is the merged settings' ``[effort_levels]``, which
``load_task`` never sees. ``runner.effort_levels.validate_effort`` checks
the (model, effort) pair wherever the settings are in hand: ``queue add``,
the supervisor's candidate selector (which parks a mismatched task as
``deferred`` instead of dispatching it), force-dispatch, ``doctor`` and
``queue list``. The dispatcher passes it to ``claude`` as ``--effort``.
``queue.store.load_task`` reads the retired spelling ``extra_high`` as
``xhigh``. See ADR-0010."""

Priority = Literal["low", "normal", "high"]


class _StrictBase(BaseModel):
    """Forbid unknown keys to surface schema drift early.

    A field named in :attr:`OMIT_AT_DEFAULT` is left out of the YAML the runner writes
    while it holds its default (:func:`queue.store._model_to_yaml_dict`). A file
    that only the default says nothing about then reads the same on an older
    runner, whose strict schema would refuse the key.

    ``use_attribute_docstrings`` lifts each field's trailing ``\"\"\"docstring\"\"\"``
    into its ``FieldInfo.description`` so the authoring help (``queue template``)
    and the friendly load-error messages stay in sync with the model with no
    duplicated field catalogue.
    """

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    OMIT_AT_DEFAULT: ClassVar[tuple[str, ...]] = ()
    """The fields the runner writes only when they differ from their default."""


class TokenUsage(_StrictBase):
    """One run's token counts, summed from claude stream-json events.

    Cost is tracked separately on :class:`RunRecord` because the runner
    reports cost only on the final ``result`` event, not per-message.
    """

    input_tokens: int = Field(ge=0, default=0)
    output_tokens: int = Field(ge=0, default=0)
    cache_read_tokens: int = Field(ge=0, default=0)
    cache_creation_tokens: int = Field(ge=0, default=0)

    @property
    def total_tokens(self) -> int:
        """Sum checked against the per-task token cap
        (``[task_caps].max_tokens_per_task``)."""
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_creation_tokens
        )


class RunRecord(_StrictBase):
    """A single dispatch attempt's outcome."""

    OMIT_AT_DEFAULT: ClassVar[tuple[str, ...]] = (
        "tier",
        "backend",
        "model",
        "effort",
        "workspace",
    )

    schema_version: Literal[3] = STATE_SCHEMA_VERSION
    """Read from 2 or 3 (:data:`READABLE_STATE_SCHEMA_VERSIONS`), written as 3."""

    _read_schema_version = field_validator("schema_version", mode="before")(
        _as_state_schema_version
    )

    attempt: int = Field(ge=1)
    started_at: datetime
    finished_at: datetime
    stop_reason: str
    error: str | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    cost_usd: float | None = Field(ge=0.0, default=0.0)
    """The cost claude reported on its ``result`` line. ``None`` (unknown)
    when that cost was not a finite, non-negative number; the dispatcher
    logs a warning naming it."""
    duration_s: float = Field(ge=0)
    resumed_from_session: str | None = None
    """If this run was started via ``claude --resume <id>``, the session id
    we resumed from. Distinct from ``TaskState.session_id`` which is the
    session id this run *produced* (may equal resumed_from_session if
    resume succeeded; differs if we fell through to fresh)."""
    killed_by_cap: Literal["tokens", "duration"] | None = None
    """Set when the run was SIGTERM'd by ``runner.caps`` because a
    per-task safety cap was exceeded."""
    pid: int | None = Field(default=None, ge=1, le=PID_T_MAX)
    """OS pid of the ``claude`` subprocess this run spawned.

    Populated by the dispatcher's run-record builder. Distinct from
    :attr:`TaskState.pid` (which is cleared on dispatch finalization):
    the run record is a *historical* artefact and survives finalization,
    so the orchestrator's post-tick reap (:func:`runner.orchestrator
    ._reap_finished`) can re-check ``os.kill(pid, 0)`` AFTER the
    dispatch thread exited and refuse to free the slot when the
    subprocess survived the cap-kill (a TASK_UNINTERRUPTIBLE / D-state
    leak). The supervisor only ever uses this for a read-only liveness
    probe; it never signals a recycled pid because the check is gated
    by the just-exited dispatch thread.

    ``None`` on legacy run records that predate this field, on
    pre-dispatch-hook failures (no subprocess was spawned), and on the
    adopted path's resume of an already-finalized worker. Between 1 and
    :data:`~claude_task_runner.process_signals.PID_T_MAX`, as for
    :attr:`TaskState.pid`."""
    account: str | None = None
    """Which account this attempt was dispatched through. Matches the
    ``name`` of an entry in :class:`AccountSettings`. ``None`` on
    legacy single-account RunRecords (pre-multi-account dispatch);
    set to the account name picked by :func:`runner.account_dispatch
    .choose_account` on multi-account dispatches."""
    skipped_stream_lines: int = Field(default=0, ge=0)
    """Stream-json lines the parser skipped for this run: malformed JSON, or
    an event type it does not recognize. Non-zero can mean the stream format
    has drifted; the dispatcher also logs a warning naming the unknown types.
    ``0`` on run records written before this field existed."""
    tier: str | None = None
    """The tier the task asked for when this attempt was dispatched
    (``[model_tiers.<name>]``, ADR-0046); ``None`` for a task that asked for a
    model, and on run records written before tiers existed."""
    backend: str | None = None
    """The backend that ran the attempt (``claude``, ``agy``); ``None`` on run records
    written before this field existed."""
    model: str | None = None
    """The model the runner asked the backend for: the tier row's model, or the
    task's own. ``None`` on run records written before this field existed."""
    effort: str | None = None
    """The effort the runner asked the backend for: the task's, mapped by the tier
    row's ``effort`` table when it has one. A backend's own mapping
    (``[backends.agy.models.<name>].effort_map``) is named in the dispatch log.
    ``None`` on run records written before this field existed."""
    workspace: str | None = None
    """The directory the worker ran in when its backend gave the task one of its own
    (:meth:`backends.base.Backend.workspace`) in place of the task's ``working_dir``;
    ``None`` when it ran in the task's own."""


class ReadinessRequirement(_StrictBase):
    """A mechanical (no-AI, no-dispatch) precondition for dispatching a task.

    The supervisor's candidate selector evaluates every requirement on each
    tick with cheap in-process probes (a filesystem ``exists()``, a set
    lookup) — it never spawns a worker or consults an LLM. A task with any
    unmet requirement is simply not selected; it dispatches the first tick
    after all its requirements are satisfied. This is the same shape the
    sidecar-response check has always had, generalised so a *file* wait no
    longer needs a dispatch+hook+cooldown cycle to discover the file arrived.
    See ADR-0030.
    """

    kind: ReadinessKind
    """Which mechanical predicate to check. ``file``: ``path`` must exist.
    ``sidecar_response``: every sidecar request this task has filed has a
    matching response (i.e. the task is not in the open-sidecar set)."""
    path: str | None = None
    """For ``kind = "file"``: the path to probe. A relative path resolves
    against the queue dir; an absolute path is used as-is. Omitted for
    ``sidecar_response`` (which is keyed on the task id, not a path)."""
    note: str | None = None
    """Optional operator-facing description of what this element is and why
    it gates dispatch. It is appended verbatim to the element's unmet
    reason, which ``queue show`` lists, the task's ``readiness hold:``
    deferred reason records, and a refused ``queue force-dispatch``
    reports."""

    @model_validator(mode="after")
    def _validate_kind_fields(self) -> ReadinessRequirement:
        # Fail loud at authoring time (strict schema) rather than silently
        # treating a malformed requirement as satisfied at dispatch time.
        if self.kind == "file" and not self.path:
            raise ValueError("readiness requirement kind='file' requires a non-empty 'path'")
        if self.kind == "sidecar_response" and self.path is not None:
            raise ValueError("readiness requirement kind='sidecar_response' takes no 'path'")
        return self


class InputFingerprint(_StrictBase):
    """What one file the pre-dispatch hook named looked like when a task was
    put on an input hold (ADR-0042).

    The selector compares the file with this on every tick: a stat first,
    and a SHA-256 of the contents only when the size or modification time
    differs, so a file rewritten with the same bytes keeps the hold and a
    bad stub replaced by a good file of another size or time releases it.
    """

    path: str = Field(min_length=1)
    """The absolute path the hook named."""
    exists: bool
    """Whether ``os.stat`` found the file. ``False`` also when the stat
    failed for another reason, which ``error`` then gives."""
    size: int | None = Field(default=None, ge=0)
    """``st_size``; ``None`` when the file does not exist."""
    mtime_ns: int | None = None
    """``st_mtime_ns``; ``None`` when the file does not exist."""
    sha256: str | None = None
    """Hex SHA-256 of the contents; ``None`` when the file does not exist or
    could not be read, which ``error`` then gives. Without it a change of
    size or time alone releases the hold."""
    error: str | None = None
    """Why the file could not be stat'ed or read, when it could not."""
    changed_while_hook_ran: bool = False
    """The file changed after the hook that named it started (its ctime is
    that late, or it changed while it was fingerprinted), so the hook may
    have judged an older version. The selector releases the hold at its next
    check and the hook runs again (:func:`runner.holds.fingerprint`)."""


class TaskHold(_StrictBase):
    """A hold the pre-dispatch hook asked for (ADR-0042). The selector skips
    a ``deferred`` task that carries one without running the hook or taking
    a slot."""

    kind: HoldKind
    since: datetime
    """When the hook asked for the hold."""
    reason: str
    """The hook's own words: its stderr for an input hold, its
    ``NOT_NEEDED:`` text for a review hold."""
    inputs: list[InputFingerprint] = Field(default_factory=list)
    """For ``input``, each file the hook named, as it was then; empty for
    ``review``."""

    @model_validator(mode="after")
    def _validate_inputs(self) -> TaskHold:
        if self.kind == "input" and not self.inputs:
            raise ValueError("an input hold names at least one file in 'inputs'")
        if self.kind == "review" and self.inputs:
            raise ValueError("a review hold takes no 'inputs'")
        return self


class ProviderRefusal(_StrictBase):
    """A provider's refusal of a task (ADR-0045, update of 2026-12-18): its content
    filter blocked the response, so the same provider would refuse the same prompt
    again. Routing skips every (account, tier row) with this backend, quota pool and
    model."""

    backend: str
    pool: str | None
    """The quota pool of the account that ran it; ``None`` for an account on none."""
    model: str
    """The model the attempt asked for (:attr:`RunRecord.model`)."""
    refused_at: datetime
    """When the run that was refused finished."""
    error: str
    """The provider's words, as the backend's stream reported them."""

    def matches(self, backend: str, pool: str | None, model: str) -> bool:
        """Whether this refusal covers running ``model`` on ``backend`` and ``pool``."""
        return (self.backend, self.pool, self.model) == (backend, pool, model)

    def describe(self) -> str:
        """The refusal for the operator: what refused, and when."""
        where = self.backend if self.pool is None else f"{self.backend} pool {self.pool!r}"
        return f"{where} refused model {self.model!r} at {self.refused_at.isoformat()}"


class Task(_StrictBase):
    """A queued task as authored by the operator.

    The on-disk YAML adds a ``schema_version: 2`` key for forward
    compatibility. Tasks are loaded once at dispatch time; the schema is
    validated then so authoring errors surface fast.
    """

    OMIT_AT_DEFAULT: ClassVar[tuple[str, ...]] = (
        "needs_capabilities",
        "model",
        "tier",
        "pin_model",
        "data_rules",
    )

    schema_version: int = CURRENT_SCHEMA_VERSION
    """Queue schema version; always ``2``."""
    id: str = Field(min_length=1)
    """Unique task identifier. Also the ``todo/<id>.yaml`` filename stem and the
    ``claude/<id>`` worktree branch suffix; keep it filesystem- and git-safe."""
    title: str
    """Short human-readable title shown in ``queue list`` / ``queue show``."""
    prompt: str
    """The full instruction handed to the agent. Use a YAML block scalar
    (``prompt: |``) for multi-line content so quoting stays safe."""
    working_dir: Path | None = None
    """Absolute cwd the dispatched agent runs in (exported to the pre-dispatch
    hook as ``$TASK_WORKING_DIR``). ``null`` lets the per-queue
    ``[queue].working_dir_template`` fill it, or means no worktree."""
    model: str | None = Field(default=None, min_length=1)
    """Model id to dispatch with. With ``pin_model: true`` exactly this model runs,
    on any backend that serves it. Without the pin, ``[queue].model_as_tier`` may map
    it to a tier, whose rows then serve the task; a model the map does not name runs
    as written. Left out: the task's ``tier``, else ``[queue].default_tier``, else
    ``claude-opus-5-5`` (ADR-0046). A ``claude`` account serves a model listed in
    ``[effort_levels]``."""
    tier: str | None = Field(default=None, min_length=1)
    """The level of model the task asks for: a ``[model_tiers.<name>]`` of the
    queue's settings, whose rows say which (backend, model, effort) may serve it, in
    the operator's order of preference (ADR-0046). Ignored when ``pin_model`` is
    set. A tier the settings do not define parks the task ``deferred``."""
    pin_model: bool = False
    """Run exactly ``model``, never a tier's row in its place, even when
    ``[queue].model_as_tier`` maps it. Needs ``model``."""
    effort: Effort = "medium"
    """Reasoning-effort level, passed to ``claude`` as ``--effort``; must be in
    the model's ``[effort_levels]`` set (``low`` / ``medium`` / ``high``, and
    ``xhigh`` / ``max`` where the model has them). A tier row may map it to
    another (``effort = { high = "xhigh" }``). The supervisor parks a task whose
    pair no backend serves as ``deferred`` instead of dispatching it."""
    data_rules: list[str] = Field(default_factory=list)
    """The ``[data_rules.<name>]`` that govern the task's prompt: an account may
    take the task only when every rule named allows the account's provider
    (``anthropic`` for ``claude``, ``google`` for ``agy``). Empty: the queue's
    ``[queue].default_data_rule``, or, with none set, ``anthropic`` only
    (ADR-0047 section 4)."""
    priority: Priority = "normal"
    """Dispatch ordering within the eligible set: ``low`` | ``normal`` | ``high``."""
    depends_on: list[str] = Field(default_factory=list)
    """Task ids that must be ``completed`` before this task dispatches. An id
    with no ``todo/<id>.yaml`` whose state is not completed or running can
    never complete: the supervisor parks the task ``deferred`` with a
    WARNING until the id is fixed or that task is created (ADR-0036). It
    does the same for the task's own id, a task in a dependency cycle with
    it and a ``failed_circuit_breaker`` task."""
    requires: list[ReadinessRequirement] = Field(default_factory=list)
    """Mechanical (no-AI, no-dispatch) preconditions the supervisor checks
    each tick before selecting this task — e.g. an input file that must
    exist. Unlike the pre-dispatch hook's exit-1 defer (which spawns a
    dispatch to discover a missing file and only re-checks on a cooldown),
    an unmet ``requires`` element keeps the task OUT of the candidate set
    entirely, and the task dispatches the first tick after every element is
    satisfied. Empty (default) → no mechanical gate; backward compatible
    with task YAMLs that pre-date this field. See ADR-0030 and
    :mod:`claude_task_runner.runner.readiness`."""
    needs_capabilities: list[Capability] = Field(default_factory=lambda: list(DEFAULT_CAPABILITIES))
    """What the task needs from the backend that runs it: ``skills`` (the packaged
    agent skills load) and ``git_guard`` (the forbidden git, gh and glab commands
    are refused on the worker's shell). The default is both, since every queue
    task works in a git worktree and may commit and push. A backend that cannot
    give one is refused the task with a typed reason; it is never run degraded
    (ADR-0045). ``needs_capabilities: []`` says the task needs neither. A name
    outside the registry is an error. Not named ``needs`` because ``requires``
    (above) already holds the readiness gates."""
    allowed_tools: list[str] = Field(default_factory=list)
    """Claude tool names the agent may use (e.g. ``Read``, ``Edit``, ``Write``,
    ``Bash``). Empty = the dispatcher's default tool set."""
    tags: list[str] = Field(default_factory=list)
    """Free-form labels. ``queue add --tag`` sets them and ``queue list``
    reports them; the runner attaches no meaning to them."""
    weekly_critical: bool = False
    """Dispatched first within a window; ensures completion before the
    week closes."""
    weekly_deferrable: bool = False
    """OK to skip until next weekly window; deprioritized in EOW push."""
    max_tokens_override: int | None = Field(default=None, ge=1)
    """Per-task override of ``[task_caps].max_tokens_per_task``."""
    max_duration_s_override: float | None = Field(default=None, gt=0)
    """Per-task override of ``[task_caps].max_duration_s_per_task``."""
    deliverable_paths: list[Path] = Field(default_factory=list)
    """Paths (relative to ``working_dir``) the task is expected to
    produce. Consulted by the dispatcher's output-evidence gate when
    deciding whether a run that exited cleanly actually produced
    anything externally observable. See ADR-0020. Empty list (default)
    → the output gate falls back to new-commit-on-branch OR
    open-sidecar. Populate this list for tasks that produce only
    side-channel artefacts."""
    additional_dirs: list[Path] = Field(default_factory=list)
    """Extra absolute directory paths the dispatched ``claude`` subprocess
    should be allowed to read/write outside its cwd. Each entry is
    forwarded as a ``--add-dir <path>`` flag. The queue directory itself
    is always passed automatically by the dispatcher (it contains the
    sidecar/, reports/, and per-task source files the agent needs);
    list only *additional* locations here. Missing paths are warned
    about but do not fail dispatch. Empty list (the default) means
    "no extra dirs beyond the always-on queue dir." Backward compatible
    with v2 task YAMLs that pre-date this field."""
    account: str | None = Field(default=None, min_length=1)
    """Pin this task to a specific account name from ``[[accounts]]``.

    When unset (the default), the supervisor's dispatch policy picks
    the lowest-priority available account at dispatch time. Set to an
    account ``name`` when the task must bill to a specific identity
    (e.g. work paper → ``"work"`` account). The dispatcher fails the
    attempt if the named account is unknown; if it exists but has no
    capacity *and* no other slot is free, the policy logs the conflict
    and defers. Backward compatible with v2 task YAMLs that pre-date
    this field."""

    @model_validator(mode="after")
    def _pin_needs_a_model(self) -> Task:
        if self.pin_model and self.model is None:
            raise ValueError("pin_model: true needs a model to pin")
        return self

    @field_validator("data_rules")
    @classmethod
    def _check_data_rule_names(cls, value: list[str]) -> list[str]:
        if any(not name for name in value):
            raise ValueError("a data rule name is empty")
        return value

    @field_validator("needs_capabilities", mode="before")
    @classmethod
    def _check_capability_names(cls, value: object) -> object:
        """Read each name through the registry, so an unknown one is
        :class:`~claude_task_runner.capabilities.UnknownCapability`, which lists
        the capabilities there are."""
        if isinstance(value, list):
            return parse_capabilities(value)
        return value


class TaskState(_StrictBase):
    """Runtime state for one task, persisted under ``state/<id>.yaml``.

    Updated on every state transition by the runner. Atomic writes via
    temp-file-rename guard against torn reads (see ``queue.store``).
    """

    OMIT_AT_DEFAULT: ClassVar[tuple[str, ...]] = (
        "backend",
        "tier",
        "model",
        "effort",
        "session_backend",
        "session_model",
        "session_effort",
        "workspace",
        "provider_refusals",
    )

    schema_version: Literal[3] = STATE_SCHEMA_VERSION
    """Read from 2 or 3 (:data:`READABLE_STATE_SCHEMA_VERSIONS`), written as 3."""

    _read_schema_version = field_validator("schema_version", mode="before")(
        _as_state_schema_version
    )

    task_id: str = Field(min_length=1)
    status: TaskStatus = "pending"
    session_id: str | None = None
    """Most recent claude session id this task has run under. Used by
    ``runner.session.plan_next_spawn``."""
    backend: str | None = None
    """The backend of the worker last started for this task, so a worker still
    running when the supervisor restarts is read with the backend that started it,
    even if its account has been removed since (ADR-0045). ``None`` is ``claude``:
    the runner started no other backend before that ADR, and a claude-only queue never
    writes the key."""
    session_account: str | None = None
    """Account name (matches an entry in :class:`AccountSettings`) under
    which the current ``session_id`` was created. The dispatcher must
    resume the session on this same account — Claude Code sessions are
    namespaced by ``CLAUDE_CONFIG_DIR``, so a session opened under
    ``personal`` is invisible to ``claude`` invoked with the ``work``
    config dir and vice versa.

    Written alongside ``session_id`` on every dispatch that produced a
    session (see ``runner.dispatcher._finalize_state``). ``None`` on
    legacy state YAMLs that pre-date this field; the dispatch policy
    falls back to scanning ``runs[]`` for the most recent attempt's
    ``account`` value when this is unset. New writes always populate
    the explicit field.

    Cleared together with ``session_id`` when an operator runs
    ``queue restart-fresh <task_id>`` to abandon a session whose
    affined account is stuck (throttled / paused / removed)."""
    tier: str | None = None
    """The tier the task asked for when its worker was last started (ADR-0046);
    ``None`` when it asked for a model. Copied into that attempt's run record."""
    model: str | None = None
    """The model the runner asked the backend for when the task's worker was last
    started (:attr:`RunRecord.model`). ``None`` before a worker started and on state
    YAMLs written before this field existed."""
    effort: str | None = None
    """The effort the runner asked the backend for when the task's worker was last
    started (:attr:`RunRecord.effort`)."""
    workspace: str | None = None
    """The directory the task's worker was last started in, when its backend gave the
    task one of its own in place of ``working_dir`` (:attr:`RunRecord.workspace`). A
    resume of its session, and a supervisor that adopts or finalizes its worker, use
    this one, not the task's ``working_dir``."""
    session_backend: str | None = None
    """The backend of the run that made ``session_id`` (ADR-0046 section 4). Written
    and cleared with ``session_account``."""
    session_model: str | None = None
    """The model of the run that made ``session_id``. A task that asks for a tier
    resumes its session only on ``session_account`` and only with this model and
    ``session_effort``, never with another row of its tier (ADR-0046 section 4).
    ``None`` for a session made before this field existed, which resumes with
    whichever row that account serves first."""
    session_effort: str | None = None
    """The effort of the run that made ``session_id``; see ``session_model``."""
    attempts: int = Field(ge=0, default=0)
    resume_attempts: int = Field(ge=0, default=0)
    """Counter capped by ``[session].max_resume_attempts``; beyond cap,
    only fresh restarts are attempted."""
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    """Timestamp of the most recent stream-json event observed.
    ``runner.heartbeat`` flags ``possibly_hung`` when this falls behind
    by more than ``[task_caps].heartbeat_silence_alert_s``."""
    dispatcher_alive_at: datetime | None = None
    """Timestamp of the most recent dispatcher monitor-thread tick.
    Distinct from ``last_heartbeat_at``: this field advances on a fixed
    cadence (``[task_caps].dispatcher_alive_write_interval_s``) whether
    or not the agent emits stream-json events. It proves the dispatcher
    is still pumping the subprocess pipe.

    The per-tick reaper consults both fields. A task whose agent is
    silent for a long stretch (long Bash subprocess, OAuth refresh) but
    whose dispatcher is alive is HEALTHY; only when both fields are stale
    does the reaper fall through to the bounded filesystem-activity
    verification step. ``None`` on legacy state YAMLs that pre-date the
    field — the reaper treats that as "old format" and falls back to
    ``last_heartbeat_at`` alone (the pre-Layer-2 behaviour)."""
    pid: int | None = Field(default=None, ge=1, le=PID_T_MAX)
    """OS pid of the most recently spawned ``claude`` subprocess for
    this task. Written by the dispatcher right after ``Popen`` (so the
    YAML carries a live pointer to the subprocess while it's running)
    and cleared on dispatch finalization. The supervisor's startup
    silent-orphan reaper (:mod:`supervisor.reconcile_silent`) uses
    this to SIGTERM subprocesses that survived a supervisor restart
    but went silent past ``[task_caps].heartbeat_silence_kill_s``.
    ``None`` on legacy state YAMLs that pre-date the field, on tasks
    that have not yet been dispatched, and on tasks whose most recent
    dispatch has finalized normally.

    Between 1 and :data:`~claude_task_runner.process_signals.PID_T_MAX`,
    the largest C ``pid_t``. ``os.kill`` takes 0 and negative pids for
    process groups and raises ``OverflowError`` above the maximum, so a
    state YAML recording a pid outside that range fails to load, and the
    corrupt-state quarantine (ADR-0028) takes it at startup, before any
    pass probes the pid."""
    log_path: str | None = None
    """Absolute path to the current attempt's stream-json log file, when
    the dispatcher runs in file-backed mode (``[supervisor].adopt_workers``).
    The worker's stdout is redirected here instead of a supervisor-owned
    pipe, so the stream survives a supervisor restart and a fresh
    supervisor can re-tail it to *adopt* the still-running worker
    (ADR-0025) rather than demoting the task and losing the work.

    Written alongside ``pid`` right after ``Popen`` and cleared on
    dispatch finalization. ``None`` on legacy state YAMLs, on tasks that
    have not been dispatched, on finalized tasks, and whenever adoption
    is disabled (the pipe-backed path records no log file)."""
    pre_dispatch_sha: str | None = None
    """``HEAD`` of the task's ``working_dir`` when the current attempt was
    dispatched. The output-evidence gate (ADR-0020) counts a commit made
    after it, and a supervisor that adopts or finalizes the attempt after a
    restart (ADR-0025) reads it here, because the dispatch that took the
    snapshot is gone.

    Written with ``status="running"`` before the worker spawns and cleared
    on dispatch finalization. ``None`` when the task has no
    ``working_dir``, when the snapshot failed, on finalized tasks, and on
    state YAMLs written before this field existed."""
    stop_reason: str | None = None
    error: str | None = None
    deferral_count: int = Field(ge=0, default=0)
    """Deferrals in a row since the task last dispatched: every time the
    pre-dispatch hook turned it back (exit 1, 66 or 79), and workers that
    could not be started (``worker_start_deferred``). Deferrals are NOT
    failures and are deliberately kept out of ``runs`` so they never reach
    the circuit-breaker counter. Reset to 0 by the ``running`` write. ``0``
    on legacy state YAMLs that pre-date the field."""
    consecutive_hook_deferrals: int = Field(ge=0, default=0)
    """Pre-dispatch hook exit-1 deferrals since a worker last started for
    the task. The re-check cooldown doubles with each one, from
    ``[failure_classifier].deferral_recheck_cooldown_s`` up to
    ``deferral_recheck_max_cooldown_s`` (ADR-0042). Reset to 0 by the
    ``running`` write. ``0`` on state YAMLs written before this field."""
    last_turned_back_at: datetime | None = None
    """When the pre-dispatch hook last turned the task back (exit 1, 66 or
    79) since a worker last started for it. The dispatch order puts a task
    with one after every task without, and the least recently turned back
    first among them (ADR-0042). Cleared by the ``running`` write."""
    hold: TaskHold | None = None
    """The hold the pre-dispatch hook asked for, while the task is
    ``deferred`` on one (ADR-0042): an input hold until a file it named
    appears, changes or disappears, or a review hold until ``queue
    release``. ``None`` otherwise; cleared by the release and by the
    ``running`` write."""
    sidecar_refile_count: int = Field(ge=0, default=0)
    """Consecutive sidecars this task has filed WITHOUT committing any
    progress (ADR-0027). Incremented by each dispatch that ends
    ``awaiting_sidecar`` with no new commit on the worktree branch; reset
    to 0 by any run that commits. When it reaches
    ``failure_classifier.sidecar_refile_loop_threshold`` the dispatcher
    gives up to ``failed_circuit_breaker`` (stop_reason
    ``sidecar_refile_loop``) instead of re-dispatching the same blocker
    forever. ``0`` on legacy state YAMLs that pre-date the field."""
    next_eligible_at: datetime | None = None
    """When ``status == "deferred"``, the earliest time the orchestrator
    will re-attempt dispatch (and so re-run the pre-dispatch hook). Until
    then the parked task is skipped, so a still-deferring hook re-checks
    on a cooldown instead of being re-picked at every tick. A value with no
    offset (a hand edit) is never compared with the clock: the task is
    held as ``next_eligible_at_without_timezone`` until it is written in
    UTC with an offset. Cleared by the ``running`` write. ``None`` when not
    parked / on legacy state YAMLs."""
    deferred_reason: str | None = None
    """Why a task is parked in ``deferred``, for the operator: the
    pre-dispatch hook's message (its stderr) under a prefix that says which
    kind of deferral or hold it is, or a selector gate's reason. Cleared by
    the ``running`` write. ``None`` when not parked."""
    provider_refusals: list[ProviderRefusal] = Field(default_factory=list)
    """Each provider that refused the task (:class:`ProviderRefusal`). Routing gives the
    task to no account whose backend, quota pool and model one names; with none left
    the task is deferred. Kept until ``queue forget-refusals``. Empty, and not written,
    on a task no provider refused."""
    runs: list[RunRecord] = Field(default_factory=list)

    SESSION_FIELDS: ClassVar[tuple[str, ...]] = (
        "session_id",
        "session_account",
        "session_backend",
        "session_model",
        "session_effort",
    )
    """The fields that record the session a task resumes: its id, the account that
    hosts it, and the backend, model and effort that made it."""

    def in_its_workspace(self, task: Task) -> Task:
        """``task`` as its worker was last started: with :attr:`workspace` as its
        ``working_dir`` when the backend gave it one, else unchanged."""
        if self.workspace is None:
            return task
        return task.model_copy(update={"working_dir": Path(self.workspace)})

    def without_session(self) -> TaskState:
        """This state with no session to resume: every :attr:`SESSION_FIELDS` field
        cleared and ``resume_attempts`` back to 0, so the next attempt starts fresh."""
        return self.model_copy(update={**dict.fromkeys(self.SESSION_FIELDS), "resume_attempts": 0})

    def reopened(self) -> TaskState:
        """This state made dispatchable again with its session intact.

        ``status`` goes back to ``pending`` and the fields that describe the
        finished attempt are cleared, so an operator reading the YAML is not
        told the task both ended and is pending. ``session_id``,
        ``session_account``, ``attempts`` and ``runs`` are KEPT: the point of
        reopening rather than :meth:`without_session` is that the next dispatch
        resumes the task's own session, so its context comes back with it.

        It does not reset the failure counters the circuit breaker reads, so
        reopening a ``failed_circuit_breaker`` task would trip it again; the
        caller refuses that status instead.
        """
        return self.model_copy(
            update={
                "status": "pending",
                "stop_reason": None,
                "error": None,
                "hold": None,
                "next_eligible_at": None,
                "deferred_reason": None,
            }
        )

    def session_host_account(self) -> str | None:
        """Resolve which account currently hosts the task's session.

        Returns ``None`` when the task has no ``session_id`` — there is
        no session to be affined to.

        When the explicit ``session_account`` field is set (new writes),
        that wins. Otherwise — for state YAMLs that pre-date the field —
        scan ``runs`` newest-first and return the most recent attempt's
        ``account``. Returns ``None`` only when the run list is empty
        or no attempt carried an account (cold start / pre-multi-account).

        The dispatch policy uses this to honor session affinity: a task
        with a session must resume on the host account, even when
        another account has more headroom (see ADR-0024).
        """
        if self.session_id is None:
            return None
        if self.session_account is not None:
            return self.session_account
        for run in reversed(self.runs):
            if run.account is not None:
                return run.account
        return None


class SidecarOption(_StrictBase):
    """One choice within a sidecar question.

    Maps 1:1 to an ``AskUserQuestion`` option in the
    ``/runner-answer-sidecar`` skill so operators answer with a single
    click rather than typing.
    """

    value: str
    label: str
    description: str | None = None
    proposed_names: list[str] = Field(default_factory=list)
    """Canonical names this option would create or adopt, verbatim.

    Naming questions ("ratify ``FED_HIGHFAT`` as the canonical covariate")
    are the bulk of sidecar traffic and are mechanically triageable -- a
    queue-side script can collision-check a proposed name against its
    registers and auto-approve under an operator's standing rule. That only
    works if the names are machine-readable. Recovering them from the prose
    of ``label``/``description`` does not work: free-prose extraction pulls
    ordinary words and yields both false collisions and false all-clears,
    the second being the dangerous one. Put the names here. ``sidecar list
    --json`` surfaces them per open request.

    Authoring rule (see the ``agent-stop-and-ask`` skill): also write each
    name in backticks inside ``label`` so a human reading the question sees
    exactly the token being ratified."""


class SidecarQuestion(_StrictBase):
    """A single question within a sidecar request."""

    id: str
    prompt: str
    options: list[SidecarOption] = Field(default_factory=list)
    multi_select: bool = False
    recommended: str | None = None
    """If set, must be the ``value`` of one of ``options``. The skill
    surfaces this option first with a "(Recommended)" suffix."""
    allow_free_text: bool = False
    """Whether the operator can supply arbitrary text. Defaults False so
    the answer flow stays click-only."""


class SidecarRequest(_StrictBase):
    """The runner's question to the operator, awaiting a response.

    Stored at ``<queue>/.claude_task_runner/sidecar/<task_id>/request-NNN.json``.
    Sequence numbering allows a single task to ask multiple questions
    across its lifetime; each request gets a fresh sequence number.
    """

    schema_version: int = CURRENT_SCHEMA_VERSION
    task_id: str
    sequence: int = Field(ge=1)
    created_at: datetime
    summary: str
    context: str
    questions: list[SidecarQuestion]
    state: Literal["pending", "answered"] = "pending"


class SidecarAnswer(_StrictBase):
    """One operator answer matching one question's ``id``."""

    id: str
    value: str | list[str]
    """Single string for single-select; list for ``multi_select=true``."""
    notes: str = ""
    """Optional per-answer operator note.

    Distinct from :attr:`SidecarResponse.notes`, which covers the whole
    response. Declared because answering flows already write it and
    ``extra="forbid"`` would otherwise make those responses unreadable."""


class SidecarResponse(_StrictBase):
    """The operator's answer; mirror of ``SidecarRequest``.

    Stored at ``<queue>/.claude_task_runner/sidecar/<task_id>/response-NNN.json``.
    The ``state="answered"`` value indicates the runner can resume the
    task with these inputs.
    """

    schema_version: int = CURRENT_SCHEMA_VERSION
    task_id: str
    sequence: int = Field(ge=1)
    responded_at: datetime
    state: Literal["answered"] = "answered"
    answers: list[SidecarAnswer]
    notes: str = ""
    """Optional free-text. Defaults empty so click-only answering is
    the path of least resistance."""
