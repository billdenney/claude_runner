"""Pydantic settings model.

The full settings tree is built up incrementally as components land. Slices
are accessed via attribute (`settings.usage`, `settings.dispatch_pct.day`,
etc.) so a component only depends on the section it reads.
"""

from __future__ import annotations

import re
import zoneinfo
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from claude_task_runner.config.duration import DurationParseError, parse_duration
from claude_task_runner.config.linux_user import capture_refusal
from claude_task_runner.config.paths import (
    ConfigDirError,
    TaskPathError,
    expand_config_dir,
    expand_task_path,
)

UsageSourceMode = Literal["tty", "api", "api_then_tty"]
"""Which production :class:`UsageSource` the daemon should use.

* ``"tty"`` (default) — spawn ``claude /usage`` and parse the TUI.
  Slow (10-30s/capture) but reads exactly what the operator sees.
* ``"api"`` — read rate-limit headers from a minimal
  ``/v1/messages`` call. Fast and cheap (~4 tokens/poll) but the
  headers are reverse-engineered and the OAuth token can expire.
* ``"api_then_tty"`` — API path with TTY fall-through on documented
  API failures (auth-expired / missing-header / network). The TTY
  fall-through also refreshes the OAuth token as a side effect. An
  account with a long-lived token (``<config_dir>/oauth-token``,
  ADR-0021) uses the API path alone, whether it is the queue's only
  account or one of several: TTY cannot recover a revoked token.
"""


class _StrictModel(BaseModel):
    """Base for all settings sections — forbid unknown keys to catch typos.

    Also rejects ``inf``, ``-inf`` and ``nan`` in every float field. TOML
    can write all three (and reads ``1e309`` as ``inf``), pydantic accepts
    them by default, and ``inf`` passes a ``gt=0`` bound: ``[watchdog]
    restart_cooldown_s = inf`` loaded, then crashed the watchdog with an
    ``OverflowError``. A setting that has an "unlimited" value spells it
    ``0``, never ``inf``. ``tests/unit/test_settings_finite.py`` checks
    every float field of both operator files.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


MAX_DURATION_S: Final = 10 * 365 * 24 * 60 * 60
"""The longest duration any setting may hold: ten years, 315,360,000 s.

A finite value can still be too large: ``[watchdog] restart_cooldown_s =
1e308`` loaded, and ``timedelta(seconds=1e308)`` then raised
``OverflowError`` in the watchdog. Ten years is far above any real setting
and far below every limit in the code that reads one: ``time.sleep`` and
thread waits refuse more than about 292 years, datetime arithmetic
overflows about 7,970 years out, and systemd refuses spans over 580,000
years. Every setting whose name has the unit word ``s``, ``seconds`` or
``ms`` (``poll_interval_s``, ``max_duration_s_per_task``), and every
duration string, carries this bound. ``tests/unit/test_settings_bounds.py``
checks each one.
"""

MAX_DURATION_MS: Final = MAX_DURATION_S * 1000
""":data:`MAX_DURATION_S` for the settings counted in milliseconds."""


LINUX_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{0,31}\$?")
"""A Linux user name: what ``useradd`` accepts by default (1 to 32 characters, no
whitespace, ``/`` or NUL), so a mistyped one fails when the settings load, not at the
first dispatch as a ``sudo`` the host rejects."""

ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")
"""Account names must be filesystem- and CLI-safe.

Used as state-file keys, supervisor log fields, and `account list/pause`
arguments — restricting to alnum / underscore / hyphen / dot keeps
operator workflows obvious and shell-friendly.
"""


class UsageSettings(_StrictModel):
    source: UsageSourceMode = "tty"
    """Which :class:`UsageSource` implementation to use. See
    :data:`UsageSourceMode` for the trade-offs.

    The default ``"tty"`` keeps the historical behaviour. Operators
    who want the fast path opt in by setting ``[usage].source =
    "api_then_tty"`` (recommended over ``"api"`` because the TTY
    fall-through also refreshes the OAuth token on expiry)."""

    capture_trust_timeout_s: float = Field(gt=0, le=MAX_DURATION_S)
    capture_usage_timeout_s: float = Field(gt=0, le=MAX_DURATION_S)
    capture_eof_timeout_s: float = Field(gt=0, le=MAX_DURATION_S)
    capture_post_ready_pad_ms: int = Field(ge=0, le=MAX_DURATION_MS)
    capture_post_data_pad_ms: int = Field(ge=0, le=MAX_DURATION_MS)
    capture_rotation_count: int = Field(ge=0)
    poll_interval_s: float = Field(gt=0, le=MAX_DURATION_S)
    drift_recovery_clean_polls: int = Field(ge=1)
    max_reading_age_s: float = Field(default=600.0, gt=0, le=MAX_DURATION_S)
    """How old an account's last clean usage reading may be while it still
    takes tasks (seconds). Past it, and before its first reading, the
    account is NO_READING and dispatch skips it until a capture succeeds.
    Failed captures don't count as readings. Each account is read once per
    capture cycle (one poll per account), so the loader rejects a value
    under two cycles."""

    api_timeout_s: float = Field(default=10.0, gt=0, le=MAX_DURATION_S)
    """Per-request timeout for the API usage source (seconds).
    Generous enough to swallow ordinary network jitter, tight enough
    that the daemon's tick loop doesn't stall on a stuck connection.
    Ignored when ``source = "tty"``."""

    api_probe_model: str = "claude-haiku-4-5"
    """Cheapest model for the API probe call. The choice only affects
    cost; the rate-limit headers come back the same regardless.
    Ignored when ``source = "tty"``."""


class ConcurrencySettings(_StrictModel):
    """Optional queue-wide caps on in-flight tasks, counted over every account.

    Each account's own ``max_concurrency`` (its ``runner-account.toml``) is
    the limit that normally applies. Both keys here are optional; see
    :func:`runner.account_dispatch.dispatch_headroom` and ADR-0035.
    """

    max_concurrency: int | None = Field(default=None, ge=1)
    """A global cap on the queue's in-flight tasks. ``None`` (left out)
    means no queue-wide cap: each account runs up to its own
    ``max_concurrency``, re-read every tick, so the queue runs up to their
    sum and no account is held below its own cap. A value below that sum
    holds the accounts below their caps, and the supervisor logs a warning
    saying so."""

    initial_concurrency: int | None = Field(default=None, ge=1)
    """The cap until a first task completes in this queue. ``None`` (left
    out) means no warm-up cap."""


DEFAULT_DEFERRAL_MAX_COOLDOWN_S: Final = 86400.0
"""The exit-1 back-off's cap when ``[failure_classifier].deferral_recheck_max_cooldown_s``
is left out and ``deferral_recheck_cooldown_s`` is no longer: one day."""


class SessionSettings(_StrictModel):
    max_resume_attempts: int = Field(ge=0)


class FailureClassifierSettings(_StrictModel):
    failure_circuit_breaker_threshold: int = Field(ge=1)
    deferral_recheck_cooldown_s: float = Field(default=900.0, ge=0, le=MAX_DURATION_S)
    """Seconds a task the dispatcher parks in ``deferred`` waits before the
    orchestrator re-attempts dispatch: one whose pre-dispatch hook exited 1
    (its documented transient-defer contract), and one whose worker could
    not be started (``worker_start_deferred``: no ``claude`` binary, an
    account's ``CLAUDE_CONFIG_DIR`` that cannot be used, a ``working_dir``
    that cannot be expanded or does not exist). For the hook's exit 1 this
    is the first wait: each further exit 1 in a row doubles it, up to
    ``deferral_recheck_max_cooldown_s`` (ADR-0042). Deferrals are NOT failures
    and do not trip the circuit breaker; this cooldown only bounds how
    often a still-blocked task is tried again, so a long wait (e.g. a paper
    awaiting operator re-acquisition, a mount not up yet) re-checks
    periodically instead of being re-picked every tick and starving ready
    work. Default 15 min. Must be at least twice ``[usage].poll_interval_s``:
    the selector checks the cooldown once a tick, and a deferral is stamped
    just after one selection while the next comes a poll interval plus that
    tick's work later, so a cooldown of one interval has passed by then and
    the task would be re-picked every tick. Two intervals make it skip at
    least one tick (see ``Settings``)."""
    deferral_recheck_max_cooldown_s: float | None = Field(default=None, ge=0, le=MAX_DURATION_S)
    """The longest a task waits after a pre-dispatch hook exit 1 before the
    hook runs again (seconds). Each exit 1 in a row doubles the wait,
    starting from ``deferral_recheck_cooldown_s``, until it reaches this
    cap; a worker that starts for the task resets it (ADR-0042). Left out
    (``None``), the cap is a day, or ``deferral_recheck_cooldown_s`` when
    that is longer, so a queue that set a cooldown over a day before this
    setting existed keeps loading (:meth:`deferral_backoff_cap_s`). Set, it
    must be at least ``deferral_recheck_cooldown_s`` (see ``Settings``); set
    it equal to that to turn the back-off off."""

    def deferral_backoff_cap_s(self) -> float:
        """The cap the exit-1 back-off applies: ``deferral_recheck_max_cooldown_s``
        when set, else the larger of :data:`DEFAULT_DEFERRAL_MAX_COOLDOWN_S`
        and ``deferral_recheck_cooldown_s``."""
        if self.deferral_recheck_max_cooldown_s is not None:
            return self.deferral_recheck_max_cooldown_s
        return max(DEFAULT_DEFERRAL_MAX_COOLDOWN_S, self.deferral_recheck_cooldown_s)

    sidecar_refile_loop_threshold: int = Field(default=4, ge=1)
    """Consecutive no-progress sidecar re-files (a dispatch that ends
    ``awaiting_sidecar`` without committing anything) after which the
    dispatcher gives up: status ``failed_circuit_breaker``, stop_reason
    ``sidecar_refile_loop`` (ADR-0027). Stops the "operator answers the
    sidecar -> task re-dispatches -> agent re-files the same unresolved
    blocker" loop. A run that commits resets the counter, so a legitimate
    ask -> build -> ask flow is never penalised. Default 4."""


class TaskCapsSettings(_StrictModel):
    max_tokens_per_task: int = Field(ge=0)
    max_duration_s_per_task: float = Field(ge=0, le=MAX_DURATION_S)
    heartbeat_silence_alert_s: float = Field(gt=0, le=MAX_DURATION_S)
    heartbeat_silence_kill_s: float = Field(ge=0, le=MAX_DURATION_S)
    heartbeat_persist_interval_s: float = Field(gt=0, default=30.0, le=MAX_DURATION_S)
    """Minimum seconds between in-loop ``last_heartbeat_at`` writes from
    the dispatcher. The dispatcher ticks the in-memory heartbeat on
    every stream-json event but only persists to the state YAML once
    per interval so a chatty subprocess doesn't thrash the filesystem.

    ``last_heartbeat_at`` advances *only* when the agent emits a
    stream-json event, so a healthy but agent-quiet task (long Bash
    subprocess, OAuth refresh) legitimately lets this field go stale
    past ``heartbeat_silence_alert_s``. The per-tick reaper no longer
    treats that as a hang on its own: it falls through to
    ``dispatcher_alive_at`` (always advanced by the monitor thread) and
    then a filesystem-mtime check (``zombie_verify_fs_activity_window_s``)
    before reaping. This interval therefore only bounds the staleness of
    the *active*-case freshness signal; keeping it well below
    ``heartbeat_silence_alert_s`` still gives the reaper a recent
    timestamp for tasks that are actively emitting events.

    Must be at most half of ``stuck_sleep_loop_kill_threshold_s``, and of
    ``heartbeat_silence_kill_s`` when that is on
    (:data:`REAPER_THRESHOLD_FLOORS`).
    """

    dispatcher_alive_write_interval_s: float = Field(gt=0, default=30.0, le=MAX_DURATION_S)
    """Seconds between the dispatcher's monitor-thread ``dispatcher_alive_at``
    writes. Distinct from ``heartbeat_persist_interval_s`` because
    ``last_heartbeat_at`` only updates when the agent emits a stream-json
    event, while ``dispatcher_alive_at`` always advances — it proves the
    monitor thread is still pumping the subprocess pipe and the supervisor
    is alive.

    This separation lets the per-tick reaper distinguish three cases:

    * Healthy + active — both fields fresh.
    * Healthy + agent-quiet — ``dispatcher_alive_at`` fresh but
      ``last_heartbeat_at`` stale (long Bash subprocess, OAuth refresh in
      progress, etc.). The reaper treats this as HEALTHY.
    * Dead monitor — both stale. The reaper falls through to the
      filesystem activity verification step (see
      ``zombie_verify_fs_activity_window_s``).

    Must be at most half of ``heartbeat_silence_alert_s``
    (:data:`REAPER_THRESHOLD_FLOORS`).
    """

    zombie_verify_fs_activity_window_s: float = Field(gt=0, default=600.0, le=MAX_DURATION_S)
    """When the per-tick reaper would mark a task SILENT/KILL based on
    the cheap heartbeat fields, it first walks the task's working_dir
    for the most recent file ``st_mtime``. If anything was modified
    within this window, the task is treated as HEALTHY (and
    ``last_heartbeat_at`` is refreshed from the mtime so the next
    pass starts from a fresh baseline).

    The walk is bounded (depth-limited, well-known noisy directories
    skipped) and runs at most once per in-flight task per reaper pass —
    only when the cheap signals already suggest a hang. Zero overhead
    when everything is healthy. Default 600s = 10 min, comfortably
    longer than a typical Bash subprocess (R package check, large
    download) but well below the default duration cap.
    """

    steady_state_reap_interval_ticks: int = Field(ge=1, default=1)
    """How many supervisor ticks elapse between two steady-state
    silent-orphan reaper runs. ``1`` (the default) runs the reaper on
    every tick — cheap because the pass only loads YAMLs for in-flight
    tasks (capped at ``sum(max_concurrency)`` across accounts).

    Operators with very long-running tasks or unusually expensive YAML
    parses can dial this back to e.g. ``4`` to reduce per-tick load;
    the trade-off is up to ``interval_ticks * poll_interval_s`` of
    extra latency before a silent subprocess is flagged.
    """

    stuck_sleep_loop_kill_threshold_s: int = Field(default=600, gt=0, le=MAX_DURATION_S)
    """How long ``last_heartbeat_at`` may be stale (agent emitting no
    stream-json events) before a descendant stuck-sleep-loop is treated
    as a zombie and killed — provided the monitor is still alive (see
    ``bash_poll_antipattern_kill``). Default 600s = 10 min.

    The operator framing: *"a 10-minute sleep when checking every 5
    seconds would be likely zombie territory."* Detection is by
    BEHAVIOR + TIME, not loop syntax: any bounded poll loop (the
    ``agent-bash-patterns`` marker-file Pattern B caps at ~600s and
    self-terminates, after which the agent resumes emitting events)
    clears its silence well before an *unbounded* loop, which stays
    heartbeat-silent indefinitely and crosses this threshold. Keep this
    comfortably above the longest legitimate bounded poll a worker may
    run so a correctly-written wait is never near the kill boundary.

    Distinct from ``heartbeat_silence_alert_s`` (which still gates the
    monitor-alive freshness check): the agent-silence gate for the
    stuck-sleep-loop kill is intentionally longer so the broad
    loop-detection regex has a high bar to clear before the /proc walk
    runs and the process group is signalled.
    """

    bash_poll_antipattern_kill: bool = True
    """Master switch for the stuck-sleep-loop zombie reaper. When the
    agent has been silent past ``stuck_sleep_loop_kill_threshold_s`` AND
    a live descendant of the worker is a recurring ``sleep`` inside a
    polling loop, kill the process group immediately rather than waiting
    for the duration cap.

    Originally added for the narrow ``until ! pgrep ...; do sleep N;
    done`` antipattern (hence the field name, kept stable so existing
    per-queue TOMLs keep parsing); now gates the *generalized* detector
    that also catches the ``while ! [ -e <marker> ]; do sleep N; done``
    marker-wait, ``while [ ! -f <path> ]; do sleep N; done``,
    ``for ...; do sleep N; ... done``, and a broad
    ``(while|until|for) … sleep N`` fallback. All are the same failure
    CLASS: a worker-side wait loop whose exit condition never trips, so
    ``claude --print`` blocks on the bash subprocess forever while the
    dispatcher monitor keeps ``dispatcher_alive_at`` fresh and the agent
    emits nothing.

    Gated by dual-heartbeat staleness: the FS-walking detection only
    runs when ``last_heartbeat_at`` is stale past
    ``stuck_sleep_loop_kill_threshold_s`` AND ``dispatcher_alive_at`` is
    still fresh (within ``heartbeat_silence_alert_s`` — the monitor
    thread is healthy; the agent is the silent party). That keeps the
    per-tick cost zero for healthy tasks. Set to ``false`` to revert to
    the duration-cap-only behaviour.
    """

    @model_validator(mode="after")
    def _validate_thresholds_span_two_writes(self) -> TaskCapsSettings:
        """Reject a threshold under two of the write intervals it is measured
        against (:data:`REAPER_THRESHOLD_FLOORS`).

        The reaper compares each threshold with the age of a timestamp the
        dispatcher writes at most once an interval. The monitor's tick stays
        under two intervals old through one late write, and the agent's
        persisted heartbeat stays under two intervals old while the agent
        emits an event at least once an interval. A shorter threshold would
        read such a task as silent. A ``heartbeat_silence_kill_s`` of 0 is
        off and not checked.
        """
        for threshold, interval, why in REAPER_THRESHOLD_FLOORS:
            value = getattr(self, threshold)
            interval_s = getattr(self, interval)
            if 0 < value < 2 * interval_s:
                raise ValueError(
                    f"[task_caps].{threshold} = {value:g} s is under two write intervals: "
                    f"[task_caps].{interval} {interval_s:g} s x 2 = {2 * interval_s:g} s. "
                    f"{why} Raise {threshold} or lower {interval}."
                )
        return self


REAPER_THRESHOLD_FLOORS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "heartbeat_silence_alert_s",
        "dispatcher_alive_write_interval_s",
        "The reaper counts a task as alive while its monitor's tick, written once an "
        "interval, is within heartbeat_silence_alert_s, so a shorter window reads a "
        "running task as silent when one tick is late.",
    ),
    (
        "heartbeat_silence_kill_s",
        "heartbeat_persist_interval_s",
        "The reaper measures the agent's silence from its persisted heartbeat, written at "
        "most once an interval, which an agent emitting an event each interval keeps under "
        "two intervals old, so a shorter threshold can kill such an agent.",
    ),
    (
        "stuck_sleep_loop_kill_threshold_s",
        "heartbeat_persist_interval_s",
        "The stuck-sleep-loop scan starts once the agent's persisted heartbeat, written at "
        "most once an interval, is that old; an agent emitting an event each interval keeps "
        "it under two intervals old, so a shorter threshold scans such an agent's process "
        "tree, and can kill it.",
    ),
)
"""``(threshold, interval, why)`` for each ``[task_caps]`` threshold the reaper
measures against a timestamp the dispatcher writes once an interval. Each
must be at least twice its interval, as ``[usage].max_reading_age_s`` must
span two capture cycles; ``why`` says what a shorter one does."""


class WatchdogSettings(_StrictModel):
    restart_cooldown_s: float = Field(gt=0, le=MAX_DURATION_S)
    """Seconds after a restart before the watchdog restarts the supervisor
    again; the systemd unit's ``RestartSec``. The cron watchdog checks it
    only when cron runs it, once a minute by default, so under cron a value
    below the cron interval acts as that interval. Nothing checks this at
    load, since the cron schedule is not in the settings."""
    restart_backoff_max_s: float = Field(gt=0, le=MAX_DURATION_S)
    crash_loop_threshold: int = Field(ge=1)
    transient_config_escalation_s: float = Field(default=600.0, ge=0, le=MAX_DURATION_S)
    """How long the cron watchdog reports a configuration file that cannot
    be read, but may come back (a mount not up yet), as a WARNING before it
    reports it as an ERROR and the tick exits 1 (seconds). It holds the
    restart back either way. 0 reports it as an ERROR from the first tick.
    When the queue TOML itself cannot be read, the packaged default
    applies."""


class SupervisorSettings(_StrictModel):
    window_start_delay_s: float = Field(ge=0, le=MAX_DURATION_S)
    state_file: str
    preferred_init_system: str  # auto | systemd | cron
    adopt_workers: bool = True
    """Restart-survivable workers (ADR-0025). When true (default), the
    dispatcher redirects each worker's stdout/stderr to per-attempt log
    files instead of supervisor-owned pipes, and a fresh supervisor
    *adopts* still-running workers on startup (re-tailing their logs to
    completion) rather than demoting the tasks and losing in-flight work.
    Stop also becomes fast (exit immediately, leave workers running).

    Set false to restore the legacy pipe-backed behaviour: workers die
    with the supervisor's pipes, stop drains, and a restart re-dispatches
    running tasks from scratch. Defaulted (not required) so per-queue
    configs that pre-date this field keep parsing."""

    quarantine_corrupt_state: bool = True
    """Corrupt-state-file quarantine (ADR-0028). When true (default), the
    supervisor scans the state dir on startup (and on the steady-state
    reap cadence) for ``TaskState`` YAMLs that fail to parse — truncated
    or garbled by a crash / power-loss mid-write — and moves each into
    ``state/.corrupt/`` so the task reverts to pending and re-dispatches,
    instead of being silently skipped by every recovery sweep forever (a
    "corrupt-state zombie"). A salvageable ``completed`` status is
    preserved so finished work is not redone. Set false to restore the
    legacy silent-skip behaviour. Defaulted so pre-existing configs keep
    parsing."""


class HookSettings(_StrictModel):
    pre_dispatch_command: str
    pre_dispatch_timeout_s: float = Field(gt=0, le=MAX_DURATION_S)
    post_dispatch_command: str
    post_dispatch_timeout_s: float = Field(gt=0, le=MAX_DURATION_S)


class QueueSettings(_StrictModel):
    """Queue-authoring knobs consumed by ``claude-task-runner queue add``.

    The defaults live in this Pydantic model, NOT the package TOML, so a
    queue config that pre-dates this section keeps parsing unchanged
    (extra="forbid" only rejects unknown keys, missing ones default).
    Operators opt in by adding a ``[queue]`` block to their per-queue
    ``claude_runner.toml``.
    """

    working_dir_template: str = ""
    """Template applied to a new task's ``working_dir`` when the operator
    runs ``queue add`` without ``--working-dir`` / ``--no-working-dir``.

    Supports a single ``{task_id}`` substitution (Pythonic
    ``str.format(task_id=...)``); other ``{...}`` placeholders raise a
    ``ConfigError`` at template-application time so typos surface fast.
    Empty string (the default) keeps the historical behavior: ``queue
    add`` writes ``working_dir: null`` and operators populate the field
    manually. See ADR-0023."""

    model_as_tier: dict[str, str] = Field(default_factory=dict)
    """Read a task's ``model`` as a tier (ADR-0046 section 2, step 3): ``{
    "claude-opus-5-5" = "strong" }`` lets every row of ``[model_tiers.strong]`` serve
    a task that names ``claude-opus-5-5`` and does not set ``pin_model``. A model the
    map does not name runs as written. Each tier named must be defined."""

    default_tier: str | None = Field(default=None, min_length=1)
    """The tier of a task that names neither a model nor a tier. Unset: such a task
    runs ``claude-opus-5-5``. Must name a defined tier."""

    default_data_rule: str | None = Field(default=None, min_length=1)
    """The ``[data_rules.<name>]`` for a task that names none (ADR-0047 section 4).
    Unset: such a task may go to ``anthropic`` only, where every task went before
    other backends existed, so nothing reaches a new provider until a rule says it
    may. Must name a defined rule."""


class ModelTierRow(_StrictModel):
    """One (backend, model, effort) that may serve a tier (ADR-0046 section 1)."""

    backend: str = Field(min_length=1)
    """The backend whose accounts serve this row: ``claude``, ``agy``."""
    model: str = Field(min_length=1)
    """The model id the backend is asked for, as a task would name it."""
    effort: dict[str, str] = Field(default_factory=dict)
    """The task's effort mapped to the effort this row runs at: ``{ high = "xhigh" }``
    runs a task that asks for ``high`` at ``xhigh``. An effort the map does not name
    runs as the task asks. The backend still checks the result; one it does not
    serve is refused, never lowered."""


class ModelTier(_StrictModel):
    """``[model_tiers.<name>]``: the rows that may serve a task asking for the tier."""

    rows: list[ModelTierRow] = Field(min_length=1)
    """In the operator's order of preference: within a ``[dispatch].backend_order``
    group, the earliest row an account can take now serves the task, and the
    accounts of one row are ordered by utilisation, as without tiers. With
    :attr:`order` ``"utilisation"`` the order of the rows does not rank accounts."""
    order: Literal["rows", "utilisation"] = "rows"
    """How the accounts that may serve the tier are ranked within a
    ``[dispatch].backend_order`` group: ``"rows"`` by the row each serves, then by
    utilisation; ``"utilisation"`` by utilisation alone, the least used first, across
    the rows (ADR-0046 section 3). An account serves the first row it can either way."""


class DataRule(_StrictModel):
    """``[data_rules.<name>]``: who may receive the inputs the rule governs."""

    providers: list[str] = Field(default_factory=list)
    """The providers allowed: ``anthropic`` (the ``claude`` backend), ``google``
    (``agy``, whatever model it serves). An account whose backend's provider is not
    listed may not take a task the rule governs."""


_GIT_NAME_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)(?!.*/$)(?!.*\.lock$)[A-Za-z0-9._/-]+$")
"""Conservative shape for a remote or branch name passed to ``git``.

Rejects a leading ``-`` (which ``git`` would parse as an option), ``..``,
``//``, a trailing ``/`` or ``.lock``, and anything outside
``[A-Za-z0-9._/-]``. Stricter than ``git check-ref-format``; a name this
rejects can still be used by renaming the ref, never by weakening the check.
"""

_BRANCH_TEMPLATE_FIELDS = ("task_id", "worktree_name")
"""Placeholders ``[worktree_reclaim].branch_template`` may use."""


def _validate_git_name(value: str, field_name: str) -> str:
    if not _GIT_NAME_RE.match(value):
        raise ValueError(
            f"{field_name}={value!r} is not a safe git ref/remote name "
            f"(must match {_GIT_NAME_RE.pattern})"
        )
    return value


class WorktreeReclaimSettings(_StrictModel):
    """Reclaim the git worktrees of finished tasks (ADR-0034).

    A queue whose pre-dispatch hook creates one git worktree per task
    (ADR-0013) accumulates them forever: the runner never removes one on its
    own initiative, because a worktree can hold the only copy of unpushed
    work (ADR-0020, ADR-0032). ``claude-task-runner worktree reclaim`` removes
    a task's worktree only when ALL of these hold:

    1. the task's state says ``completed`` and no dispatch thread holds it;
    2. the worktree has ``branch_template`` checked out, and that branch is an
       ancestor of ``<remote>/<parent_branch>`` right after a fetch;
    3. ``git status --porcelain`` is empty, except for untracked paths under
       ``discardable_untracked`` (those are removed with ``--force``).

    The local branch is then deleted with ``git branch -d`` (never ``-D``).

    Defaults live in this model and are mirrored in the package TOML, so a
    ``claude_runner.toml`` that predates the section keeps parsing unchanged.
    """

    periodic: bool = False
    """Also run the reclaim from the supervisor, every ``interval_s``.

    Gates ONLY the supervisor's periodic pass. The ``worktree reclaim`` CLI is
    always available (and is a dry run unless given ``--apply``)."""

    interval_s: float = Field(default=3600.0, gt=0, le=MAX_DURATION_S)
    """Seconds between two periodic supervisor passes. The first pass runs on
    the supervisor's first tick; a pass that raises still waits a full
    interval before the next attempt. Must be at least
    ``[usage].poll_interval_s``: the supervisor checks it once a tick, so
    one interval of a tick runs the pass every tick, and a shorter one
    could not mean what it says (see ``Settings``)."""

    max_per_pass: int = Field(default=20, ge=1)
    """Upper bound on removals attempted by one periodic pass. The pass runs
    inside the supervisor loop, and removing a large worktree takes seconds,
    so a backlog drains over several passes instead of stalling dispatch.
    The CLI is unbounded unless given ``--limit``."""

    remote: str = "origin"
    """Remote holding ``parent_branch``; fetched once per repository per pass."""

    parent_branch: str = "main"
    """Branch on ``remote`` that a task branch must already be merged into."""

    branch_template: str = "claude/{task_id}"
    """The branch a task's worktree must have checked out. Placeholders:
    ``{task_id}`` and ``{worktree_name}`` (the working_dir's basename). A
    worktree on any other branch, or on a detached HEAD, is kept."""

    task_dirs: list[str] = Field(default_factory=lambda: ["todo", "done"])
    """Queue subdirectories whose task YAMLs name the worktrees to consider.

    ``todo/`` holds every task the runner dispatches. ``done/`` is not a
    runner directory: a queue's own tooling may move a finished task's YAML
    there, and a pass that read only ``todo/`` would then never see that
    task's worktree again (107 of them on the nlmixr2lib queue on
    2026-09-30). A directory that does not exist is skipped. A task whose
    YAML is in more than one directory is considered once, from the first
    directory listed. Where the YAML sits proves nothing: every task still
    needs a ``completed`` state, a merged branch and a clean tree."""

    discardable_untracked: list[str] = Field(default_factory=lambda: ["tests/testthat/_problems/"])
    """Untracked paths (relative to the worktree root) that may be discarded.

    An entry matches that exact path or, as a directory prefix, anything
    beneath it. Only UNTRACKED entries (``??``) qualify; a modified or staged
    tracked file under the same prefix still keeps the worktree. The default
    covers testthat's failure snapshots, which are rewritten on every test run.
    Set ``[]`` to require a completely clean ``git status``."""

    lock_file: str = ""
    """``flock`` file shared with the pre-dispatch hook, relative to the queue
    dir (or absolute). Held around the fetch and around each worktree removal,
    so a concurrent ``git worktree add`` waits instead of failing on git's
    repository locks. Empty (the default) takes no lock. A leading ``~user``
    that names no user fails validation."""

    lock_timeout_s: float = Field(default=60.0, gt=0, le=MAX_DURATION_S)
    """How long to wait for ``lock_file``. A worktree whose lock wait times out
    is kept for the next pass; it is not an error."""

    git_timeout_s: float = Field(default=300.0, gt=0, le=MAX_DURATION_S)
    """Timeout for each ``git`` invocation (the fetch, a status probe, one
    ``git worktree remove`` of a large tree)."""

    @field_validator("lock_file")
    @classmethod
    def _check_lock_file(cls, value: str) -> str:
        if value.strip():
            try:
                expand_task_path(value.strip(), "[worktree_reclaim].lock_file")
            except TaskPathError as exc:
                raise ValueError(str(exc)) from exc
        return value

    @field_validator("remote")
    @classmethod
    def _check_remote(cls, value: str) -> str:
        return _validate_git_name(value, "remote")

    @field_validator("parent_branch")
    @classmethod
    def _check_parent_branch(cls, value: str) -> str:
        return _validate_git_name(value, "parent_branch")

    @field_validator("branch_template")
    @classmethod
    def _check_branch_template(cls, value: str) -> str:
        sample = {name: "sample-id" for name in _BRANCH_TEMPLATE_FIELDS}
        try:
            rendered = value.format(**sample)
        except KeyError as exc:
            raise ValueError(
                f"branch_template={value!r} references unknown placeholder "
                f"{exc.args[0]!r}; allowed: {', '.join(_BRANCH_TEMPLATE_FIELDS)}"
            ) from exc
        except (IndexError, ValueError) as exc:
            raise ValueError(f"branch_template={value!r} is not a valid template: {exc}") from exc
        if not any("{" + name + "}" in value for name in _BRANCH_TEMPLATE_FIELDS):
            # A constant template would name the same branch for every task --
            # e.g. "main" -- and reclaim would then target a shared branch.
            raise ValueError(
                f"branch_template={value!r} must contain {{task_id}} or {{worktree_name}}"
            )
        _validate_git_name(rendered, "branch_template")
        return value

    @field_validator("task_dirs")
    @classmethod
    def _check_task_dirs(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("task_dirs must name at least one queue subdirectory")
        for entry in value:
            parts = [p for p in entry.split("/") if p]
            if (
                not parts
                or entry.strip() != entry
                or entry.startswith("/")
                or "\\" in entry
                or any(p in (".", "..") for p in parts)
                or parts[0] == ".claude_task_runner"
            ):
                raise ValueError(
                    f"task_dirs entry {entry!r} must be a non-empty path relative to the "
                    "queue dir, without '.', '..', backslashes or surrounding whitespace, "
                    "outside .claude_task_runner/"
                )
        if len(set(value)) != len(value):
            raise ValueError(f"task_dirs lists a directory twice: {value!r}")
        return value

    @field_validator("discardable_untracked")
    @classmethod
    def _check_discardable(cls, value: list[str]) -> list[str]:
        for entry in value:
            stripped = entry.strip()
            parts = [p for p in stripped.split("/") if p]
            if (
                not parts
                or stripped != entry
                or entry.startswith("/")
                or "\\" in entry
                or any(p in (".", "..") for p in parts)
            ):
                raise ValueError(
                    f"discardable_untracked entry {entry!r} must be a non-empty path "
                    "relative to the worktree root, without '.', '..', backslashes "
                    "or surrounding whitespace"
                )
        return value

    def render_branch(self, *, task_id: str, worktree_name: str) -> str:
        """The branch a task's worktree must have checked out."""
        return self.branch_template.format(task_id=task_id, worktree_name=worktree_name)


class LoggingSettings(_StrictModel):
    """Process-wide logging knobs honoured by :mod:`observability`.

    The supervisor's log lines flow through ``structlog`` processors
    and out to stderr (where systemd's user service captures them
    into the journal). The defaults are picked for ``journalctl
    --user -u claude-task-runner`` readability.
    """

    level: str = "INFO"
    """Stdlib log-level name (``"DEBUG"``, ``"INFO"``, ``"WARNING"``,
    ``"ERROR"``). The root logger is set to this level; anything
    below is dropped at the handler. INFO is the operator-facing
    default; DEBUG is useful when tracking a specific dispatch."""

    format: Literal["text", "json"] = "text"
    """Output format. ``"text"`` (default) renders as
    ``timestamp [level] logger key=value …`` — readable in
    ``journalctl``. ``"json"`` renders as one JSON object per line,
    suitable for shipping to Loki / Vector / etc."""


class ClaudeSettings(_StrictModel):
    """How to invoke the ``claude`` CLI.

    ``config_dir`` is a *legacy* single-account alias. New configurations
    should declare one or more ``[[accounts]]`` blocks at the top level
    instead. When ``[[accounts]]`` is absent, the loader synthesises a
    single account named ``"default"`` from this field for backwards
    compatibility. When both are present, ``[[accounts]]`` wins and this
    field is ignored, by dispatch and by every usage read alike. Empty
    string means "use claude's default" (``~/.claude``). A ``config_dir``
    whose leading ``~user`` names no user fails validation whenever it is
    set, as an account's does.
    """

    executable: str = "claude"
    config_dir: str = ""

    @field_validator("config_dir")
    @classmethod
    def _check_config_dir(cls, value: str) -> str:
        if value:
            try:
                expand_config_dir(value)
            except ConfigDirError as exc:
                raise ValueError(f"[claude].{exc}") from exc
        return value


class AccountSettings(_StrictModel):
    """Queue-side declaration of one Claude account to dispatch through.

    Multi-account dispatch lets a single supervisor drain the same
    ``todo/`` queue against multiple Claude billing identities in
    parallel — when one account hits the weekly cap, the others keep
    pulling. Each account has its own ``CLAUDE_CONFIG_DIR`` populated
    by ``claude /login`` once.

    The queue-side block lists *which* accounts to dispatch through;
    per-account dispatch policy (concurrency cap, throttle bands,
    time-of-day cutover) lives inside each account's own config dir
    at ``<config_dir>/runner-account.toml``. The loader reads that
    file separately and composes a :class:`ResolvedAccount`. This
    keeps each account owner in control of their own limits — useful
    when accounts are billed to different people / entities.

    All accounts are equal priority. The dispatcher picks the least-
    utilized account (by 5h utilization, tie-broken by weekly util
    then name) when multiple have free capacity. By default the
    per-account caps are the only limit: the queue can run their sum.
    The queue's optional ``[concurrency].max_concurrency`` adds a
    global cap on top (:class:`ConcurrencySettings`).

    ``linux_user`` (when set) opts the account into multi-user spawning:
    the supervisor invokes ``claude`` for this account via
    ``sudo -n -u <linux_user> env CLAUDE_CONFIG_DIR=... ...``. Useful
    when a second account is billed to a different person / entity and
    must run under a separate Linux uid for audit clarity. See the
    multi-Linux-user ADR for the operator setup (passwordless sudo).
    """

    name: str
    """Operator-visible account label; appears in supervisor logs, the
    state YAML's RunRecord.account field, and the ``account`` CLI. Must
    be filesystem- and shell-safe (alnum / underscore / hyphen / dot,
    not starting with hyphen or dot, max 64 chars)."""

    config_dir: str
    """``CLAUDE_CONFIG_DIR`` for this account. Empty string targets
    claude's default ``~/.claude``. The loader also reads per-account
    dispatch policy from ``<config_dir>/runner-account.toml``. A leading
    ``~user`` that names no user fails validation, so the queue TOML does
    not load."""

    linux_user: str | None = None
    """Optional Linux uid name to spawn claude as. When set, the
    supervisor uses ``sudo -n -u <linux_user>`` to invoke claude for
    this account. ``None`` (the default) spawns as the supervisor's
    own user."""

    pool: str | None = None
    """The quota pool this account draws on, for a backend whose quota is shared by
    model family (``agy``: ``gemini``, ``3p``). A declared ``agy`` account has none
    and is expanded, when the settings load, into one account per pool, named
    ``<name>.<pool>``, each with its own throttle state and caps (ADR-0045). ``None``
    for a backend with one quota."""

    backend: str = "claude"
    """Which agent CLI serves this account: a name registered in the
    ``claude_task_runner.backends`` entry-point group (ADR-0045). A block with
    no ``backend`` is ``claude``, so every existing queue TOML reads as before.
    ``config_dir`` is the account's state root as the backend defines it."""

    @model_validator(mode="after")
    def _validate_name(self) -> AccountSettings:
        if not ACCOUNT_NAME_RE.match(self.name):
            raise ValueError(
                f"account name {self.name!r} must match {ACCOUNT_NAME_RE.pattern!r} "
                "(alnum / underscore / hyphen / dot, max 64 chars, must not start "
                "with hyphen or dot)"
            )
        if self.linux_user is not None and not self.linux_user.strip():
            raise ValueError("linux_user must be a non-empty Linux username when set")
        if self.linux_user is not None and not LINUX_USER_RE.fullmatch(self.linux_user):
            raise ValueError(
                f"linux_user {self.linux_user!r} is not a Linux user name: it must match "
                f"{LINUX_USER_RE.pattern!r} (1 to 32 characters, no spaces, slashes or "
                "surrounding whitespace)"
            )
        if self.config_dir:
            try:
                expand_config_dir(self.config_dir)
            except ConfigDirError as exc:
                raise ValueError(f"account {self.name!r}: {exc}") from exc
        return self


class AccountConcurrencyPolicy(_StrictModel):
    """Per-account concurrency cap from ``<config_dir>/runner-account.toml``.

    Default is intentionally low (1): the supervisor doesn't trust an
    untested account to handle parallel sessions until the operator
    has observed it under load and raised the cap.
    """

    max_concurrency: int = Field(default=1, ge=1)


# ---------------------------------------------------------------------------
# ADR-0022 — [dispatch_pct.*] variant-C trace-following.
# ---------------------------------------------------------------------------

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
"""``HH:MM`` 24-hour validator used by ``DispatchPctNight.time_*``."""


def _validate_hhmm(value: str) -> str:
    if not _HHMM_RE.match(value):
        raise ValueError(f"expected 'HH:MM' 24-hour time, got {value!r}")
    return value


def _validate_duration(value: str) -> str:
    try:
        seconds = parse_duration(value)
    except DurationParseError as exc:
        raise ValueError(str(exc)) from exc
    if seconds > MAX_DURATION_S:
        raise ValueError(f"duration {value!r} is longer than ten years ({MAX_DURATION_S} s)")
    return value


def _validate_timezone(value: str) -> str:
    """``value`` if it is empty (the system's local time) or a time zone name.

    Builds the zone as ``throttle.time_of_day.to_local`` does, so a name that
    loads is one the throttle can use. An unknown name used to load, and then
    the throttle's first decision raised ``ZoneInfoNotFoundError``, which
    stopped the supervisor again after every restart.
    """
    if value:
        try:
            zoneinfo.ZoneInfo(value)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError) as exc:
            reason = exc.args[0] if isinstance(exc, zoneinfo.ZoneInfoNotFoundError) else exc
            raise ValueError(
                f"[dispatch_pct].timezone = {value!r} is not an IANA time zone name "
                f"such as 'UTC' or 'America/New_York' ({reason}). Leave it empty "
                "for the system's local time."
            ) from exc
    return value


class DispatchPctBand(_StrictModel):
    """5h-utilization thresholds for a single named band (day or night).

    The supervisor compares observed 5h utilization to these thresholds
    to pick between ``DISPATCHING`` (below ``fivehr_slowdown_pct``),
    ``SLOWING_DOWN`` (between slowdown and stop — linear concurrency
    ramp), and ``THROTTLED_5H`` (at or above ``fivehr_stop_pct``).
    See ADR-0022.
    """

    fivehr_slowdown_pct: int = Field(ge=0, le=100)
    """5h utilization at which the linear concurrency ramp begins."""

    fivehr_stop_pct: int = Field(ge=0, le=100)
    """5h utilization at which dispatch halts."""

    @model_validator(mode="after")
    def _validate_order(self) -> DispatchPctBand:
        if self.fivehr_slowdown_pct >= self.fivehr_stop_pct:
            raise ValueError(
                f"fivehr_slowdown_pct ({self.fivehr_slowdown_pct}) must be < "
                f"fivehr_stop_pct ({self.fivehr_stop_pct})"
            )
        return self


class DispatchPctNight(DispatchPctBand):
    """The night band. Adds ``time_start`` and ``time_end`` boundaries.

    The day band is the implicit complement: any local time outside
    ``[time_start, time_end)`` is daytime. ``time_start > time_end``
    means night wraps midnight (e.g. ``21:00`` → ``06:00``).
    """

    time_start: str
    """Local time-of-day (``HH:MM``) at which the night band takes over."""

    time_end: str
    """Local time-of-day (``HH:MM``) at which the night band ends and
    the day band resumes."""

    @field_validator("time_start", "time_end")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        return _validate_hhmm(value)


class DispatchPctWeek(_StrictModel):
    """Weekly trace targets.

    The curve runs from ``0`` at week start to ``early_pct`` at the
    EOW breakpoint (located ``eow_time_switch`` before week reset),
    then from ``early_pct`` to ``eow_pct`` at week reset. The
    supervisor reads observed weekly utilization and stops dispatch
    when ``observed > target(elapsed_now)``. See ADR-0022.

    ``early_pct = 0`` confines dispatch to the EOW segment instead: none
    before it, and up to a flat ``eow_pct`` inside it. See ADR-0041.
    """

    early_pct: int = Field(ge=0, le=100)
    """Target utilization (%) at the start of the EOW segment. ``0`` means
    the account takes tasks only inside the EOW segment (ADR-0041)."""

    eow_pct: int = Field(ge=0, le=100)
    """Target utilization (%) at week reset (end of EOW segment)."""

    eow_time_switch: str
    """Duration string (``"40h"``, ``"1d 16h"``) — the EOW segment's
    length. Anchored to the OAuth-reported weekly reset timestamp."""

    @model_validator(mode="after")
    def _validate_order(self) -> DispatchPctWeek:
        if self.early_pct >= self.eow_pct:
            raise ValueError(f"early_pct ({self.early_pct}) must be < eow_pct ({self.eow_pct})")
        return self

    @field_validator("eow_time_switch")
    @classmethod
    def _check_duration(cls, value: str) -> str:
        return _validate_duration(value)


class DispatchPctSettings(_StrictModel):
    """Composite root for the ADR-0022 dispatch-percentage policy."""

    timezone: str = ""
    """IANA timezone (e.g. ``"America/New_York"``). Empty = system local.
    A name this system's time zone database lacks fails to load."""

    day: DispatchPctBand
    """Daytime 5h thresholds."""

    night: DispatchPctNight
    """Nighttime 5h thresholds and the local-time window that selects them."""

    week: DispatchPctWeek
    """Weekly trace target curve."""

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return _validate_timezone(value)


class AccountDispatchPctBand(_StrictModel):
    """Per-account overrides for one named 5h band.

    Every field is ``T | None``: ``None`` inherits the queue-wide
    ``[dispatch_pct.<band>]`` value for that field. The composed
    :class:`throttle.policy.ResolvedPolicy` carries the merged values.
    """

    fivehr_slowdown_pct: int | None = Field(default=None, ge=0, le=100)
    fivehr_stop_pct: int | None = Field(default=None, ge=0, le=100)


class AccountDispatchPctNight(AccountDispatchPctBand):
    """Per-account overrides for the night band, including time window."""

    time_start: str | None = None
    time_end: str | None = None

    @field_validator("time_start", "time_end")
    @classmethod
    def _check_hhmm(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return _validate_hhmm(value)


class AccountDispatchPctWeek(_StrictModel):
    """Per-account overrides for the weekly trace curve."""

    early_pct: int | None = Field(default=None, ge=0, le=100)
    eow_pct: int | None = Field(default=None, ge=0, le=100)
    eow_time_switch: str | None = None

    @field_validator("eow_time_switch")
    @classmethod
    def _check_duration(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return _validate_duration(value)


class AccountDispatchPolicy(_StrictModel):
    """Per-account dispatch_pct overrides composed onto queue-wide settings."""

    timezone: str | None = None
    day: AccountDispatchPctBand = Field(default_factory=AccountDispatchPctBand)
    night: AccountDispatchPctNight = Field(default_factory=AccountDispatchPctNight)
    week: AccountDispatchPctWeek = Field(default_factory=AccountDispatchPctWeek)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return _validate_timezone(value)


class AccountPolicy(_StrictModel):
    """Per-account dispatch policy loaded from ``<config_dir>/runner-account.toml``.

    Each account owner controls their own ``max_concurrency`` and
    throttle bands by writing this file inside their Claude config
    dir. The queue-side ``[[accounts]]`` block only references the
    config_dir; the loader reads the policy here separately.

    Missing file → all defaults. A key the file leaves out keeps its
    default: 1 for ``max_concurrency``, and ``None`` for each
    ``[dispatch_pct.*]`` key, which :func:`throttle.policy.resolve`
    fills from the queue's ``[dispatch_pct.*]``.
    """

    concurrency: AccountConcurrencyPolicy = Field(default_factory=AccountConcurrencyPolicy)
    dispatch_pct: AccountDispatchPolicy = Field(default_factory=AccountDispatchPolicy)


class ResolvedAccount(_StrictModel):
    """Composed view of an account: queue-side declaration + per-account policy.

    Built by :func:`config.loader.resolve_accounts` after the queue's
    ``[[accounts]]`` blocks validate. Downstream code (dispatcher,
    doctor, ``account list`` CLI) consumes this rather than
    :class:`AccountSettings` directly, so the per-account
    ``runner-account.toml`` is honoured uniformly.
    """

    name: str
    config_dir: str
    linux_user: str | None = None
    backend: str = "claude"
    pool: str | None = None
    policy: AccountPolicy = Field(default_factory=AccountPolicy)


class DispatchSettings(_StrictModel):
    """Dispatch-time scope controls for the spawned ``claude`` subprocess.

    Controls how the runner builds ``--add-dir`` arguments to extend
    the sandbox the dispatched agent sees. The queue directory is
    *always* added (it contains the source files, sidecar/, and
    reports/ that the agent needs to read and write); per-task
    ``additional_dirs`` in the task YAML are always honoured. The
    optional ``auto_detect_paths_in_prompt`` toggle additionally
    scans the prompt text for absolute paths and adds the existing
    ones. The auto-detect path is off by default because absolute-path
    strings in a prompt aren't necessarily directories — false
    positives lower the precision of the safety scope.
    """

    auto_detect_paths_in_prompt: bool = False
    """Power-user opt-in: when True, extract absolute paths from the
    task's prompt text and add the ones that resolve to existing
    directories to the per-dispatch ``--add-dir`` list. Off by default."""

    worker_preamble: bool = False
    """Prepend the runner's standard operational block to every FRESH
    dispatched prompt.

    A worker's prompt is otherwise exactly ``task.prompt``, so what a
    worker knows about the runner's own environment -- that its worktree
    already exists, how to handle a previous attempt's leftovers, not to
    background-and-poll -- has to be restated by whatever generated the
    task. That put the same paragraph in thousands of generated prompts
    and in a domain skill, each copy frozen at its author's wording.

    Off by default: turning it on changes the text of every dispatched
    prompt in the queue, which is a decision for the operator of that
    queue rather than a silent upgrade. See
    ``runner.preamble.WORKER_PREAMBLE`` for the text.

    A RESUME dispatch gets one part of it, the instruction to merge the current
    default branch (``runner.preamble.REFRESH_BRANCH``): the session already
    carries the rest, and the default branch moves while a task waits."""

    worker_preamble_text: str | None = None
    """Override for ``worker_preamble``'s text. ``None`` uses the
    built-in block. Set this only to say something the built-in cannot;
    a queue-specific instruction belongs in that queue's task prompts, so
    that every queue keeps getting the built-in block as it improves."""

    dispatch_block_file: str | None = None
    """Opt-in dispatch block-list, relative to the queue dir (ADR-0029).

    When set (e.g. ``"needs_acquisition.jsonl"``), the orchestrator's
    candidate selector reads this JSONL file each tick and skips any
    task whose id appears (as ``task`` or ``task_id``) in an entry marked
    ``"block_dispatch": true`` — WITHOUT spawning a dispatch that a
    pre-dispatch hook would only defer. This makes an operator's
    known-blocked parking (e.g. a paper awaiting a supplement) visible to
    the *selector*, not just the hook, so a permanently-blocked task stops
    burning a dispatch+defer cycle every ``deferral_recheck_cooldown_s`` —
    which, on a low-concurrency account, briefly re-occupies the only slot
    each cooldown.

    Fail-safe: a missing file, or a malformed / non-matching line, means
    "not blocked" — the task dispatches and the hook enforces the block
    as before, so a broken block-list never strands work. ``None`` (the
    default) disables the feature entirely; queues without this
    convention are unaffected. Entries without ``block_dispatch: true``
    (index rows, ``target_path`` re-acquisition rows) are ignored: the
    selector acts only on the task-keyed, explicitly-flagged block.

    The file belongs to the queue. When the runner appends a row to it
    (ADR-0033) it holds ``<file>.lock``, the lock the queue's scripts hold
    while they rewrite it, and waits up to 30 s for it (ADR-0043)."""

    affinity_ttl_seconds: float = Field(default=5400.0, ge=0, le=MAX_DURATION_S)
    """Session-affinity TTL, in seconds (default 5400 = 1.5h).

    Session affinity (ADR-0024) pins a task to the account that hosts
    its Claude session, because a session created under one
    ``CLAUDE_CONFIG_DIR`` cannot be resumed under another. That gate is
    load-bearing only while the session is worth resuming — once it has
    been idle longer than this TTL its resume/cache value is spent
    (prompt-cache warmth is gone after ~1h), so keeping the task
    stranded on a busy/throttled host account only wastes throughput.

    When the host account cannot take the task AND the session's last
    activity is older than this TTL, the orchestrator clears the session
    (the automatic form of ``queue restart-fresh``) and dispatches the
    task fresh on any eligible account. Affinity is still honoured while
    the host account has capacity (a resumable session prefers its home),
    and for sessions younger than the TTL. Set ``0`` to restore strict
    always-affinity behaviour: a TTL of ``0`` never expires. (``inf``
    fails to load, like any non-finite setting.) The feature never
    wrongly resumes a session on the wrong account (it clears first,
    then dispatches fresh)."""

    backend_order: list[str] = Field(default_factory=list)
    """The order in which backends are tried for a task that more than one can serve
    (ADR-0045): ``["claude", "agy"]`` dispatches to a native claude account while one
    can take the task and to an ``agy`` account when they are throttled, paused, at
    capacity or have no reading. A backend not listed ranks after those listed. Empty
    (the default) ranks every account alike, so the least-utilised one wins, as before.
    Within a backend the usual order applies."""

    refill_passes_per_tick: int = Field(default=5, ge=0)
    """How many extra dispatch passes the supervisor may run between two
    ticks to reuse the slots of dispatches the pre-dispatch hook turned
    back (ADR-0042). A turned-back dispatch frees its slot within seconds,
    and without these passes the slot stays empty until the next tick, a
    ``[usage].poll_interval_s`` later. Each pass reaps, selects and
    dispatches as a tick does, without a usage reading, and runs only when
    a dispatch was turned back since the last pass, so a queue whose every
    candidate is turned back stops after this many. ``0`` waits for the
    next tick."""

    force_dispatch_max_refiles: int = Field(default=3, ge=0)
    """How many times in a row a forced dispatch's request is filed again
    after its start was refused because the task's state changed under it
    (ADR-0025): a pre-dispatch hook that writes its own task's state refuses
    every start. Past this many the request is dropped with an ERROR, and the
    operator forces it again once the cause is fixed. ``0`` never files it
    again."""


AGENT_KEY_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
"""An agent key's SHA-256, as ``claude-task-runner agent-key new`` prints it."""


def _agent_serves(written: str, acct: AccountSettings) -> bool:
    """Whether an ``[[agents]]`` entry's ``written`` account names ``acct``: its own name, or
    the block name of a pooled account (``agy1`` for ``agy1.3p``)."""
    return acct.name == written or (acct.pool is not None and acct.name == f"{written}.{acct.pool}")


class AgentApiSettings(_StrictModel):
    """``[agent_api]``: the HTTPS listener agents pull work from, and their leases (ADR-0048).

    Off by default. With it off no ``[[agents]]`` entry may be listed, and every account
    is dispatched by the supervisor itself, as before.
    """

    enabled: bool = False
    """Serve the lease API. ``[[agents]]`` entries need it on."""

    listen: str = "127.0.0.1"
    """The address the listener binds. The loopback address serves an agent on the
    supervisor's own host; another host's agent needs an address it can reach."""

    port: int = Field(default=8443, ge=1, le=65535)
    """The TCP port of the listener."""

    cert_file: str = ""
    """The PEM certificate the listener serves, which may be self-signed. Agents pin it
    by the SHA-256 of its DER form. Required when ``enabled``."""

    key_file: str = ""
    """The PEM private key of ``cert_file``, readable by the supervisor's user only.
    Required when ``enabled``."""

    lease_ttl_s: float = Field(default=900.0, gt=0, le=MAX_DURATION_S)
    """How long a lease lives past the supervisor's receipt of its last renewal."""

    renew_interval_s: float = Field(default=30.0, gt=0, le=MAX_DURATION_S)
    """How often an agent renews its leases. Sent to the agent on ``hello``."""

    kill_margin_s: float = Field(default=60.0, gt=0, le=MAX_DURATION_S)
    """How long before the supervisor's expiry an agent stops a worker whose renewals
    are not acknowledged: the agent's deadline is ``lease_ttl_s - kill_margin_s`` after
    the last renewal acknowledged. Sent to the agent on ``hello``."""

    regrant_grace_s: float = Field(default=60.0, ge=0, le=MAX_DURATION_S)
    """How long after a lease expires before its task may be granted again."""

    max_restarts: int = Field(default=3, ge=0)
    """How many times one attempt may be restarted on its lease (ADR-0048 section 7)."""

    lease_poll_s: float = Field(default=30.0, gt=0, le=MAX_DURATION_S)
    """How long a ``lease`` request waits for a grant before it answers with none."""

    offer_timeout_s: float = Field(default=120.0, gt=0, le=MAX_DURATION_S)
    """How long a task offered to an agent's account waits for the agent to take it.
    An offer no agent takes in that time is withdrawn and the task deferred."""

    @model_validator(mode="after")
    def _validate_times(self) -> AgentApiSettings:
        if self.kill_margin_s >= self.lease_ttl_s:
            raise ValueError(
                f"[agent_api] kill_margin_s ({self.kill_margin_s:g}) must be less than "
                f"lease_ttl_s ({self.lease_ttl_s:g}): a worker is stopped kill_margin_s "
                "before its lease expires"
            )
        if self.renew_interval_s >= self.lease_ttl_s - self.kill_margin_s:
            raise ValueError(
                f"[agent_api] renew_interval_s ({self.renew_interval_s:g}) must be less than "
                f"lease_ttl_s - kill_margin_s ({self.lease_ttl_s - self.kill_margin_s:g}), "
                "or a worker is stopped between two renewals"
            )
        if self.lease_poll_s >= self.lease_ttl_s - self.kill_margin_s:
            raise ValueError(
                f"[agent_api] lease_poll_s ({self.lease_poll_s:g}) must be less than "
                f"lease_ttl_s - kill_margin_s ({self.lease_ttl_s - self.kill_margin_s:g}): "
                "a grant must reach its agent before its worker's deadline"
            )
        if self.enabled and not (self.cert_file and self.key_file):
            raise ValueError("[agent_api] enabled = true needs cert_file and key_file")
        return self


class AgentEntry(_StrictModel):
    """One ``[[agents]]`` entry: an agent, its key's digest and the accounts it serves."""

    name: str
    """The agent's name, as its ``hello`` gives it. Same character rules as an account."""

    key_sha256: list[str] = Field(min_length=1, max_length=2)
    """The SHA-256 (hex) of the agent's key; two while a key is rotated. The supervisor
    never holds the key itself."""

    accounts: list[str] = Field(min_length=1)
    """The accounts this agent serves. An account belongs to one agent only. A pooled
    account's block name (``agy1``) stands for every pool of it (``agy1.3p``, ...)."""

    @model_validator(mode="after")
    def _validate_entry(self) -> AgentEntry:
        if not ACCOUNT_NAME_RE.match(self.name):
            raise ValueError(
                f"agent name {self.name!r} must match {ACCOUNT_NAME_RE.pattern!r} "
                "(alnum / underscore / hyphen / dot, max 64 chars, must not start "
                "with hyphen or dot)"
            )
        for digest in self.key_sha256:
            if not AGENT_KEY_DIGEST_RE.match(digest):
                raise ValueError(
                    f"agent {self.name!r}: key_sha256 entries are 64 lowercase hex digits, "
                    "as `claude-task-runner agent-key new` prints them"
                )
        if len(set(self.key_sha256)) != len(self.key_sha256):
            raise ValueError(f"agent {self.name!r}: key_sha256 lists one digest twice")
        return self


class Settings(_StrictModel):
    """Root settings model — the merged effective configuration."""

    claude: ClaudeSettings
    usage: UsageSettings
    dispatch_pct: DispatchPctSettings
    """ADR-0022 ``[dispatch_pct.*]`` tree. Variant-C trace-following
    dispatch policy."""
    concurrency: ConcurrencySettings = Field(default_factory=ConcurrencySettings)
    effort_levels: dict[str, list[str]]
    session: SessionSettings
    failure_classifier: FailureClassifierSettings
    task_caps: TaskCapsSettings
    watchdog: WatchdogSettings
    supervisor: SupervisorSettings
    hooks: HookSettings
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    """Process-wide logging knobs. See :class:`LoggingSettings`. Has a
    default so existing TOMLs that pre-date this block keep parsing
    unchanged."""
    dispatch: DispatchSettings = Field(default_factory=DispatchSettings)
    queue: QueueSettings = Field(default_factory=QueueSettings)
    """``[queue]`` block — task-authoring knobs consumed by ``queue add``.
    Has a default so existing TOMLs that pre-date this block keep
    parsing unchanged. See :class:`QueueSettings` and ADR-0023."""
    worktree_reclaim: WorktreeReclaimSettings = Field(default_factory=WorktreeReclaimSettings)
    """``[worktree_reclaim]`` block — reclaiming finished tasks' git
    worktrees (ADR-0034). Defaulted so pre-existing TOMLs keep parsing."""
    backends: dict[str, dict[str, Any]] = Field(default_factory=dict)
    """``[backends.<name>]``: each backend's own settings (ADR-0045), kept as
    tables until the backend validates its own. ``claude`` keeps the top-level
    ``[claude]`` table; any other backend an account names must be switched on
    with ``enabled = true`` here."""
    model_tiers: dict[str, ModelTier] = Field(default_factory=dict)
    """``[model_tiers.<name>]``: the levels of model a task may ask for, each with
    the rows that may serve it (ADR-0046). The runner ships none."""
    data_rules: dict[str, DataRule] = Field(default_factory=dict)
    """``[data_rules.<name>]``: which providers may see the inputs a rule governs
    (ADR-0047 section 4)."""
    accounts: list[AccountSettings] = Field(default_factory=list)
    """One or more Claude accounts the supervisor may dispatch through.

    When unset / empty, the loader synthesises a single account named
    ``"default"`` from the legacy ``[claude].config_dir`` field so
    pre-multi-account TOMLs keep parsing unchanged. Operators with two
    or more billing identities declare an explicit ``[[accounts]]``
    block per account; see :class:`AccountSettings`.
    """
    agent_api: AgentApiSettings = Field(default_factory=AgentApiSettings)
    """``[agent_api]``: the lease API agents pull work from (ADR-0048)."""
    agents: list[AgentEntry] = Field(default_factory=list)
    """``[[agents]]``: the agents that may connect, and the accounts each serves."""

    @model_validator(mode="before")
    @classmethod
    def _synthesize_legacy_account(cls, data: object) -> object:
        """Backfill ``accounts`` from ``[claude].config_dir`` when omitted.

        Runs *before* field validation so the synthesised list is
        present when the post-validator counts names. A bare
        ``[claude] config_dir = "..."`` TOML keeps working: the loader
        sees ``accounts = []`` from the package defaults and produces
        one ``AccountSettings(name="default", config_dir=<legacy>)``.

        When the operator declares an explicit ``[[accounts]]`` list the
        legacy field is ignored entirely; the doctor emits a WARN if
        both are populated so the deprecation is visible.
        """
        if not isinstance(data, dict):
            return data
        existing = data.get("accounts")
        if existing:
            return data
        claude_cfg = data.get("claude") or {}
        legacy_config_dir = ""
        if isinstance(claude_cfg, dict):
            legacy_config_dir = str(claude_cfg.get("config_dir", "") or "")
        new = dict(data)
        new["accounts"] = [
            {
                "name": "default",
                "config_dir": legacy_config_dir,
            }
        ]
        return new

    @model_validator(mode="before")
    @classmethod
    def _expand_pooled_accounts(cls, data: object) -> object:
        """Make one account per quota pool of a pooled backend (ADR-0045).

        ``agy`` keeps two pools per login, each with its own weekly and five-hour
        limit, and a task's model decides which pool it draws on. The supervisor's
        throttle, caps, pause and affinity are per account, so an ``[[accounts]]``
        block that names such a backend and no ``pool`` stands for one account per
        pool, named ``<name>.<pool>`` and sharing the block's ``config_dir`` and
        ``linux_user``. A block that names a ``pool`` is kept as written.
        """
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
            return data
        # Local import: the registry reads entry-point metadata.
        from claude_task_runner.backends.registry import BackendLoadError, load_backend

        tables = data.get("backends") if isinstance(data.get("backends"), dict) else {}
        expanded: list[object] = []
        for acct in data["accounts"]:
            # Only a block that field validation can then judge is touched: one with no
            # name, or a name or a backend that is not text, is passed on unchanged, so
            # the error says what is wrong with it instead of a made-up "None.3p" loading.
            backend_name = acct.get("backend", "claude") if isinstance(acct, dict) else "claude"
            pools: list[str] = []
            if (
                isinstance(acct, dict)
                and isinstance(acct.get("name"), str)
                and isinstance(backend_name, str)
                and "pool" not in acct
                and backend_name != "claude"
            ):
                try:
                    table = tables.get(backend_name, {}) if isinstance(tables, dict) else {}
                    pools = load_backend(backend_name).pools(table or {})
                except (BackendLoadError, ValueError, TypeError):
                    pools = []  # reported where the account's backend is validated
            if not pools:
                expanded.append(acct)
                continue
            expanded.extend(
                {**acct, "name": f"{acct.get('name')}.{pool}", "pool": pool} for pool in pools
            )
        return {**data, "accounts": expanded}

    @model_validator(mode="after")
    def _validate_account_names_unique(self) -> Settings:
        names = [acct.name for acct in self.accounts]
        if not names:
            raise ValueError(
                "at least one [[accounts]] block required (or a legacy "
                "[claude].config_dir for single-account back-compat)"
            )
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate account names: {dupes}")
        return self

    @model_validator(mode="after")
    def _validate_account_backends(self) -> Settings:
        """Every account names a registered backend, and a backend other than
        ``claude`` is switched on (ADR-0045).

        ``[backends.<name>]`` for a name nothing registers is a typo and is
        refused too. An account that uses a backend which is off is the operator
        forgetting the explicit step that says this queue may use it: ``agy``
        sends its input to Google.
        """
        # Local import: the registry reads entry-point metadata, which a settings
        # model that never names a backend has no need to touch at import.
        from claude_task_runner.backends.registry import (
            BackendLoadError,
            backend_enabled,
            backend_names,
            clashes,
            load_backend,
        )

        known = backend_names()
        clashing = clashes()
        listed = ", ".join(known)
        for table, values in self.backends.items():
            if table not in known:
                raise ValueError(
                    f"[backends.{table}] names no registered backend (is its package "
                    f"installed?); the backends are: {listed}"
                )
            if table in clashing:
                raise ValueError(f"[backends.{table}]: {clashing[table]}")
            try:
                model = load_backend(table).settings_model
            except BackendLoadError:
                # A backend that does not load is reported where it is loaded (supervisor
                # start, the doctor, dispatch), naming its distribution; its table cannot
                # be checked without it.
                continue
            if model is not None:
                try:
                    model.model_validate(values)
                except ValidationError as exc:
                    raise ValueError(f"[backends.{table}]: {exc}") from exc
        for acct in self.accounts:
            if acct.backend not in known:
                raise ValueError(
                    f"account {acct.name!r}: backend {acct.backend!r} is not registered "
                    f"(is its package installed?); the backends are: {listed}"
                )
            if acct.backend in clashing:
                raise ValueError(f"account {acct.name!r}: {clashing[acct.backend]}")
            if not backend_enabled(self.backends, acct.backend):
                raise ValueError(
                    f"account {acct.name!r} uses backend {acct.backend!r}, which is off: "
                    f"set enabled = true in [backends.{acct.backend}]"
                )
            self._check_pool(acct, self.backends.get(acct.backend))
            self._check_separate_user(acct)
        return self

    @staticmethod
    def _check_pool(acct: AccountSettings, table: object) -> None:
        """An account's ``pool`` is one its backend has, and a backend with pools has no
        account without one (a block is expanded into one per pool when the settings load).

        A pool the backend does not have (``gemni``), and a ``pool`` on a backend with none, are
        refused when the settings load, naming the pools the backend has: the pool test at
        dispatch would otherwise refuse every task of such an account and run nothing.
        """
        from claude_task_runner.backends.registry import BackendLoadError, load_backend

        try:
            pools = load_backend(acct.backend).pools(table if isinstance(table, dict) else {})
        except (BackendLoadError, ValueError):
            return  # reported where the backend is loaded
        written = acct.name.removesuffix(f".{acct.pool}") if acct.pool else acct.name
        if acct.pool is not None and acct.pool not in pools:
            has = ", ".join(pools) if pools else "none"
            raise ValueError(
                f"account {written!r}: pool {acct.pool!r} is not a pool of the "
                f"{acct.backend!r} backend (its pools: {has})"
            )
        if acct.pool is None and pools:
            raise ValueError(
                f"account {acct.name!r} uses backend {acct.backend!r}, which keeps its quota "
                f"per pool ({', '.join(pools)}): it needs a pool, or an [[accounts]] block "
                "that names none, which stands for one account per pool"
            )

    @staticmethod
    def _check_separate_user(acct: AccountSettings) -> None:
        """A backend that needs its own Linux user is refused an account without one.

        No same-user mode and no warning: its guard is a hook that the worker's own user
        runs, which only holds when that user cannot write what the hook runs
        (ADR-0045 section 8). The error names the account as the operator wrote it.
        """
        from claude_task_runner.backends.registry import BackendLoadError, load_backend

        try:
            backend = load_backend(acct.backend)
        except BackendLoadError:
            # Reported where the backend is loaded (supervisor start, the doctor,
            # dispatch), which names its distribution; whether it needs a user of its
            # own cannot be asked of a backend that does not load.
            return
        if not backend.requires_linux_user:
            return
        written = acct.name.removesuffix(f".{acct.pool}") if acct.pool else acct.name
        if not acct.linux_user:
            raise ValueError(
                f"account {written!r} uses backend {acct.backend!r}, which runs its workers as "
                "their own Linux user so that the guard on them holds: set linux_user. "
                "See docs/runbook.md, 'Adding an agy account'."
            )
        if not acct.config_dir:
            raise ValueError(
                f"account {written!r} uses backend {acct.backend!r}: set config_dir to the home "
                f"directory of {acct.linux_user!r}, where its login lives. "
                "See docs/runbook.md, 'Adding an agy account'."
            )

    @model_validator(mode="after")
    def _validate_agents(self) -> Settings:
        """Each ``[[agents]]`` account exists and belongs to one agent (ADR-0048 section 4).

        Agents need the lease API on, and serve only a backend whose workers run as a
        user of their own (``agy``); the ``claude`` accounts keep the supervisor's direct
        spawn until they move to an agent too.
        """
        if self.agents and not self.agent_api.enabled:
            raise ValueError("[[agents]] needs [agent_api] enabled = true")
        names = [agent.name for agent in self.agents]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"duplicate agent names: {dupes}")
        owner: dict[str, str] = {}
        for agent in self.agents:
            for written in agent.accounts:
                matched = [acct for acct in self.accounts if _agent_serves(written, acct)]
                if not matched:
                    raise ValueError(
                        f"agent {agent.name!r} serves {written!r}, which is no account"
                    )
                for acct in matched:
                    if acct.name in owner:
                        raise ValueError(
                            f"account {acct.name!r} is served by agents {owner[acct.name]!r} and "
                            f"{agent.name!r}: an account belongs to one agent"
                        )
                    if acct.backend == "claude":
                        raise ValueError(
                            f"agent {agent.name!r} serves {acct.name!r}, a claude account: "
                            "claude accounts are dispatched by the supervisor itself"
                        )
                    owner[acct.name] = agent.name
        return self

    def agent_of(self, account: str) -> AgentEntry | None:
        """The ``[[agents]]`` entry that serves ``account``, or ``None``."""
        acct = next((a for a in self.accounts if a.name == account), None)
        if acct is None:
            return None
        for agent in self.agents:
            if any(_agent_serves(written, acct) for written in agent.accounts):
                return agent
        return None

    def pool_of(self, account: str | None) -> str | None:
        """The quota pool of the configured account named ``account``; ``None`` for no
        account, one no longer configured, and one of a backend with one quota."""
        acct = next((a for a in self.accounts if a.name == account), None)
        return None if acct is None else acct.pool

    @model_validator(mode="after")
    def _validate_tiers_and_data_rules(self) -> Settings:
        """Every tier row names a registered backend, and every tier and data rule the
        ``[queue]`` table names is defined (ADR-0046, ADR-0047 section 4).

        A tier a *task* names is checked where the settings are in hand (``queue add``,
        the selector), since loading a task does not read them.
        """
        from claude_task_runner.backends.registry import backend_names

        known = backend_names()
        for tier, spec in self.model_tiers.items():
            for i, row in enumerate(spec.rows, start=1):
                if row.backend not in known:
                    raise ValueError(
                        f"[model_tiers.{tier}] row {i}: backend {row.backend!r} is not "
                        f"registered; the backends are: {', '.join(known)}"
                    )
        tiers = ", ".join(sorted(self.model_tiers)) or "none"
        for model, tier in self.queue.model_as_tier.items():
            if tier not in self.model_tiers:
                raise ValueError(
                    f"[queue].model_as_tier maps {model!r} to tier {tier!r}, which no "
                    f"[model_tiers.<name>] defines (the tiers: {tiers})"
                )
        default_tier = self.queue.default_tier
        if default_tier is not None and default_tier not in self.model_tiers:
            raise ValueError(
                f"[queue].default_tier = {default_tier!r} names no [model_tiers.<name>] "
                f"(the tiers: {tiers})"
            )
        rule = self.queue.default_data_rule
        if rule is not None and rule not in self.data_rules:
            rules = ", ".join(sorted(self.data_rules)) or "none"
            raise ValueError(
                f"[queue].default_data_rule = {rule!r} names no [data_rules.<name>] "
                f"(the rules: {rules})"
            )
        return self

    @model_validator(mode="after")
    def _validate_the_capture_source_is_not_for_another_users_account(self) -> Settings:
        """Refuse the TTY capture for an account that runs as another Linux user.

        ``[usage].source`` of ``tty`` or ``api_then_tty`` captures ``claude /usage`` as
        the supervisor, which for such an account reports the supervisor's own usage under
        its name (or writes the other user's directory as the supervisor). The API source
        reads that user's own token and has neither problem. Only the ``claude`` backend
        reads its usage through ``[usage].source``; another backend has a source of its own.
        """
        if self.usage.source == "api":
            return self
        for acct in self.accounts:
            if acct.backend != "claude":
                continue
            refusal = capture_refusal(acct.linux_user)
            if refusal is not None:
                raise ValueError(
                    f"account {acct.name!r} runs as {acct.linux_user!r} and "
                    f"[usage].source = {self.usage.source!r}: {refusal}"
                )
        return self

    @model_validator(mode="after")
    def _validate_reading_age_spans_two_capture_cycles(self) -> Settings:
        """Reject a ``max_reading_age_s`` that one failed capture would exceed.

        The supervisor reads one account per poll, so each account is read
        once every ``len(accounts) * poll_interval_s`` seconds. Under one
        cycle, a healthy account would stop taking tasks between its own
        captures; under two, a single failed capture would stop it.
        """
        cycle_s = len(self.accounts) * self.usage.poll_interval_s
        if self.usage.max_reading_age_s < 2 * cycle_s:
            raise ValueError(
                f"[usage].max_reading_age_s = {self.usage.max_reading_age_s:g} s is under two "
                f"capture cycles: {len(self.accounts)} account(s) x "
                f"[usage].poll_interval_s {self.usage.poll_interval_s:g} s x 2 = "
                f"{2 * cycle_s:g} s. Each account is read once per cycle, so a single "
                "failed capture would stop it taking tasks. Raise max_reading_age_s or "
                "lower poll_interval_s."
            )
        return self

    @model_validator(mode="after")
    def _validate_deferral_cooldown_spans_a_tick(self) -> Settings:
        """Reject a deferral cooldown shorter than two supervisor ticks.

        The selector compares a deferred task's ``next_eligible_at`` with the
        clock once a tick, and nothing wakes the supervisor for it. A deferral
        is stamped just after a selection; the next selection comes one poll
        interval later plus that tick's own work (the usage capture among
        it). A cooldown of one interval has passed by then, so a
        still-blocked task would be re-dispatched, its hook re-run and its
        slot held, every tick. Two intervals make it skip at least one tick
        while a tick's work stays under one interval. Unlike
        ``max_reading_age_s``, this does not scale with the accounts: every
        tick's selection checks every deferred task.
        """
        cooldown_s = self.failure_classifier.deferral_recheck_cooldown_s
        poll_s = self.usage.poll_interval_s
        if cooldown_s < 2 * poll_s:
            raise ValueError(
                f"[failure_classifier].deferral_recheck_cooldown_s = {cooldown_s:.10g} s is "
                f"under two supervisor ticks, 2 x [usage].poll_interval_s {poll_s:.10g} s = "
                f"{2 * poll_s:.10g} s. Deferred tasks are checked once a tick, so a shorter "
                "cooldown re-dispatches a still-blocked task every tick. Raise "
                "deferral_recheck_cooldown_s or lower poll_interval_s."
            )
        return self

    @model_validator(mode="after")
    def _validate_deferral_backoff_cap(self) -> Settings:
        """Reject a back-off cap set below the cooldown it starts from: the
        first exit-1 deferral would already wait longer than the cap allows.
        A cap left out is never rejected (see ``deferral_backoff_cap_s``)."""
        base_s = self.failure_classifier.deferral_recheck_cooldown_s
        cap_s = self.failure_classifier.deferral_recheck_max_cooldown_s
        if cap_s is not None and cap_s < base_s:
            raise ValueError(
                f"[failure_classifier].deferral_recheck_max_cooldown_s = {cap_s:.10g} s is "
                f"under deferral_recheck_cooldown_s = {base_s:.10g} s, the cooldown the "
                "back-off starts from. Raise deferral_recheck_max_cooldown_s, or set it "
                "equal to deferral_recheck_cooldown_s to turn the back-off off."
            )
        return self

    @model_validator(mode="after")
    def _validate_reclaim_interval_spans_a_tick(self) -> Settings:
        """Reject a worktree-reclaim interval shorter than one supervisor tick.

        The supervisor checks whether the periodic pass is due once a tick,
        so an ``interval_s`` of one tick already runs it every tick, and a
        shorter one would quietly mean the same. Checked only while
        ``periodic`` is on, since nothing reads the interval otherwise.
        """
        if not self.worktree_reclaim.periodic:
            return self
        interval_s = self.worktree_reclaim.interval_s
        poll_s = self.usage.poll_interval_s
        if interval_s < poll_s:
            raise ValueError(
                f"[worktree_reclaim].interval_s = {interval_s:.10g} s is under one supervisor "
                f"tick, [usage].poll_interval_s = {poll_s:.10g} s. The pass is checked once a "
                "tick, so a shorter interval runs it every tick. Raise interval_s or lower "
                "poll_interval_s."
            )
        return self
