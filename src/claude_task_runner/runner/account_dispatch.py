"""Pure dispatch policy: pick the account a task should be dispatched through.

The policy is a function of the resolved accounts (queue-side
declaration + per-account dispatch policy from
``<config_dir>/runner-account.toml``), each account's most recent
state (capacity + throttle band), the in-flight task set (per-account
utilisation), the task itself (which may pin a specific account), and
the **affined account** (which hosts the task's current claude session,
if any — see ADR-0024).

Kept side-effect-free so the supervisor's tick loop can call it
without touching the disk and the unit tests can drive it with
hand-built inputs.

Selection rule
--------------
1. If ``affined_account`` is set, route to that account when it exists
   and has capacity; otherwise reject. Affinity is a correctness gate,
   not a policy choice — a Claude session created on one account is
   invisible to ``claude`` running with a different ``CLAUDE_CONFIG_DIR``,
   so resuming elsewhere yields ``No conversation found with session ID``.
   When affinity is set, ``task.account`` pinning is ignored (the
   pinning happened at task-author time, before the session existed;
   the session's host is the binding constraint until an operator runs
   ``queue restart-fresh`` to clear it).
2. Else if ``task.account`` is set, route to that account when capacity
   is available; otherwise reject (the orchestrator surfaces the
   conflict in the dispatch log).
3. Otherwise: filter to accounts that are dispatching-eligible
   (state in DISPATCHING / SLOWING_DOWN / IDLE, not paused, has
   capacity).
4. Accounts that routing ranks alike are equal priority: the
   ``[dispatch].backend_order`` group first, then the tier row an
   account serves, the earliest first (ADR-0046 section 3). Among
   equals, pick the one with the lowest
   ``last_5h_util_pct``. Tie-break by ``last_weekly_util_pct``, then
   account name (lexicographic, deterministic). An account whose last
   reading reported no 5-hour window (``last_5h_util_pct`` is ``None``,
   ADR-0038) has no 5-hour limit to approach, so it ranks ahead of every
   account that has one.

Capacity
--------
An account has capacity while its in-flight count is below its cap: its
``max_concurrency`` (from its own ``runner-account.toml``), lowered to
the ``target_concurrency`` of its last throttle decision when that is
set. While SLOWING_DOWN that target is ADR-0022's linear ramp, the
number the supervisor announced, so each account slows down on its own
5h reading.

:func:`choose_account` applies no queue-wide cap. Before it is asked,
the orchestrator bounds how many tasks a tick starts by
:func:`dispatch_headroom`: each account's free slots under its own
``max_concurrency``, summed, and no more than an explicit
``[concurrency]`` cap allows when the queue TOML sets one (ADR-0035).
Without one, no account is ever held below its own cap.
:class:`QueueCeiling` summarises the same numbers for the log and the CLI.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from claude_task_runner.backends.base import Refusal
from claude_task_runner.config.schema import AccountPolicy, ResolvedAccount
from claude_task_runner.queue.schema import Task
from claude_task_runner.supervisor.states import (
    AccountState,
    InFlightRecord,
    SupervisorState,
)
from claude_task_runner.usage.models import utilization_text

_DISPATCHABLE_STATES: frozenset[SupervisorState] = frozenset(
    {
        SupervisorState.DISPATCHING,
        SupervisorState.SLOWING_DOWN,
        SupervisorState.IDLE,
    }
)
"""States where an account is willing to take a new dispatch.

IDLE is included so tasks that arrive after the queue emptied don't wait
for the account's next capture: on a multi-account queue that is a full
round-robin cycle away. An IDLE account keeps the ``target_concurrency``
of the reading that idled it, which :func:`account_cap` applies. An
account that has no recent clean reading is NO_READING, not IDLE, and
takes no tasks (``state_machine.expire_stale_readings``)."""


def _five_hour_rank(last_5h_util_pct: int | None) -> tuple[int, int]:
    """Sort key for an account's 5-hour utilization: lower ranks first.

    ``None`` (no 5-hour window reported) ranks ahead of every utilization,
    0% included, as the account has no 5-hour limit to approach.
    """
    if last_5h_util_pct is None:
        return (0, 0)
    return (1, last_5h_util_pct)


@dataclass(frozen=True)
class DispatchChoice:
    """Outcome of :func:`choose_account`.

    ``account`` is the name to dispatch through; ``None`` means the
    policy declined. ``reason`` is a short human-readable string
    explaining the choice or the decline — surfaced in the dispatch
    log so the operator can audit per-tick decisions.
    """

    account: str | None
    reason: str


def choose_account(
    *,
    task: Task,
    accounts: dict[str, ResolvedAccount],
    account_states: dict[str, AccountState],
    in_flight: list[InFlightRecord],
    affined_account: str | None = None,
    broken: Mapping[str, str] | None = None,
    serves: Callable[[ResolvedAccount], Refusal | None] | None = None,
    rank: Callable[[ResolvedAccount], tuple[int, int]] | None = None,
) -> DispatchChoice:
    """Pick the account ``task`` should be dispatched through.

    ``serves`` (ADR-0045) says whether an account *may* take the task at all: it
    returns why not (a refusal, shown in the decline reason), or ``None``. An
    account that may not is never picked, whatever its state, and a pin or an
    affinity that names one is declined with the reason. ``rank`` orders the
    accounts that may: a lower rank is tried first, and the usual order (lowest
    five-hour utilisation, then weekly, then name) applies within a rank. Routing
    ranks by ``[dispatch].backend_order`` group, then by the tier row the account
    serves (ADR-0046 section 3).

    Pure function: no I/O, no clock, deterministic per inputs.

    Parameters
    ----------
    task
        The task being dispatched. ``task.account`` (when set) pins it
        to a specific account (ignored when ``affined_account`` is set).
    accounts
        Resolved accounts keyed by name (from
        ``loader.resolve_accounts(settings)``). Each carries the queue-
        side declaration plus the per-account
        :class:`AccountPolicy` (max_concurrency + throttle bands).
    account_states
        Per-account state keyed by name (from
        ``SupervisorSnapshot.accounts``).
    in_flight
        Attributed in-flight tasks (from
        ``SupervisorSnapshot.in_flight``).
    affined_account
        Name of the account that hosts the task's current Claude
        session (from ``TaskState.session_host_account()``), or
        ``None`` when there's no session yet. Multi-account queues
        must resume sessions on the account that created them
        (sessions are namespaced by ``CLAUDE_CONFIG_DIR``); affinity
        is enforced as a correctness gate ahead of ``task.account``
        pinning. See ADR-0024.
    broken
        The declared accounts left out of ``accounts`` because their
        ``runner-account.toml`` does not load, each with its error
        (``config.loader.BrokenAccount``). They take no tasks; naming them
        lets a decline say why rather than call them unknown.

    Returns
    -------
    DispatchChoice
        ``account`` names the picked account, or ``None`` when no
        account has capacity. ``reason`` is a short audit string.
    """
    broken = broken or {}
    if affined_account is not None:
        if affined_account in broken:
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity blocks dispatch: host account "
                    f"{affined_account!r} takes no tasks until this is fixed: "
                    f"{broken[affined_account]}"
                ),
            )
        if affined_account not in accounts:
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity blocks dispatch: host account "
                    f"{affined_account!r} not in [[accounts]] (run "
                    "`queue restart-fresh` to start a fresh session)"
                ),
            )
        if affined_account not in account_states:
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity: host account {affined_account!r} "
                    "has no state yet (cold start)"
                ),
            )
        state = account_states[affined_account]
        acct = accounts[affined_account]
        if serves is not None and (why := serves(acct)) is not None:
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity blocks dispatch: host account {affined_account!r} "
                    f"cannot take this task: {why}"
                ),
            )
        if state.paused:
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity blocks dispatch: host account {affined_account!r} is paused"
                ),
            )
        if state.state not in _DISPATCHABLE_STATES:
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity blocks dispatch: host account "
                    f"{affined_account!r} is {state.state.value}"
                ),
            )
        if not _has_capacity(affined_account, acct, state, in_flight):
            return DispatchChoice(
                account=None,
                reason=(
                    f"session affinity blocks dispatch: host account "
                    f"{affined_account!r} at capacity "
                    f"({_capacity_text(affined_account, acct, state, in_flight)})"
                ),
            )
        return DispatchChoice(
            account=affined_account,
            reason=f"session affined to {affined_account!r}",
        )

    pinned = task.account
    if pinned is not None:
        if pinned in broken:
            return DispatchChoice(
                account=None,
                reason=(
                    f"pinned account {pinned!r} takes no tasks until this is fixed: "
                    f"{broken[pinned]}"
                ),
            )
        if pinned not in accounts:
            return DispatchChoice(
                account=None,
                reason=f"pinned to unknown account {pinned!r}",
            )
        if pinned not in account_states:
            return DispatchChoice(
                account=None,
                reason=f"pinned account {pinned!r} has no state yet (cold start)",
            )
        state = account_states[pinned]
        acct = accounts[pinned]
        if serves is not None and (why := serves(acct)) is not None:
            return DispatchChoice(
                account=None,
                reason=f"pinned account {pinned!r} cannot take this task: {why}",
            )
        if state.paused:
            return DispatchChoice(
                account=None,
                reason=f"pinned account {pinned!r} is paused",
            )
        if state.state not in _DISPATCHABLE_STATES:
            return DispatchChoice(
                account=None,
                reason=f"pinned account {pinned!r} is {state.state.value}",
            )
        if not _has_capacity(pinned, acct, state, in_flight):
            return DispatchChoice(
                account=None,
                reason=(
                    f"pinned account {pinned!r} at capacity "
                    f"({_capacity_text(pinned, acct, state, in_flight)})"
                ),
            )
        return DispatchChoice(account=pinned, reason=f"pinned to {pinned!r}")

    candidates: list[tuple[tuple[tuple[int, int], tuple[int, int], int, str], str]] = []
    blocked_reasons = [f"{name}: takes no tasks until its error is fixed" for name in broken]
    for name, acct in accounts.items():
        if serves is not None and (why := serves(acct)) is not None:
            blocked_reasons.append(f"{name}: cannot take this task: {why}")
            continue
        maybe_state = account_states.get(name)
        if maybe_state is None:
            blocked_reasons.append(f"{name}: no state (cold start)")
            continue
        if maybe_state.paused:
            blocked_reasons.append(f"{name}: paused")
            continue
        if maybe_state.state not in _DISPATCHABLE_STATES:
            blocked_reasons.append(f"{name}: {maybe_state.state.value}")
            continue
        if not _has_capacity(name, acct, maybe_state, in_flight):
            blocked_reasons.append(
                f"{name}: at capacity ({_capacity_text(name, acct, maybe_state, in_flight)})"
            )
            continue
        sort_key = (
            rank(acct) if rank is not None else (0, 0),
            _five_hour_rank(maybe_state.last_5h_util_pct),
            maybe_state.last_weekly_util_pct,
            name,
        )
        candidates.append((sort_key, name))

    if not candidates:
        return DispatchChoice(
            account=None,
            reason="no eligible account: " + "; ".join(blocked_reasons),
        )

    candidates.sort(key=lambda c: c[0])
    picked = candidates[0][1]
    return DispatchChoice(
        account=picked,
        reason=(
            f"picked {picked!r} "
            f"(5h_util={utilization_text(account_states[picked].last_5h_util_pct)}, "
            f"weekly_util={account_states[picked].last_weekly_util_pct}%)"
        ),
    )


def account_cap(acct: ResolvedAccount, state: AccountState) -> int:
    """How many tasks ``acct`` may run at once right now.

    0 while the account's state takes no tasks (NO_READING, throttled,
    ERROR_DRIFT). Otherwise ``acct.policy.concurrency.max_concurrency``
    (from the account's own ``runner-account.toml``; 1 if absent), lowered
    to ``state.target_concurrency`` when the account's last throttle
    decision set one. While SLOWING_DOWN that is the ramp target the
    supervisor announced. An IDLE account keeps the target of the reading
    that idled it, 0 if that reading was throttled.
    """
    if state.state not in _DISPATCHABLE_STATES:
        return 0
    cap = acct.policy.concurrency.max_concurrency
    if state.target_concurrency is not None:
        cap = min(cap, state.target_concurrency)
    return cap


def _has_capacity(
    name: str,
    acct: ResolvedAccount,
    state: AccountState,
    in_flight: list[InFlightRecord],
) -> bool:
    """True iff dispatching one more task to ``name`` stays under :func:`account_cap`."""
    return account_in_flight_count(name, in_flight) < account_cap(acct, state)


def _capacity_text(
    name: str,
    acct: ResolvedAccount,
    state: AccountState,
    in_flight: list[InFlightRecord],
) -> str:
    """``in-flight/cap`` for a decline reason, e.g. ``2/2``."""
    return f"{account_in_flight_count(name, in_flight)}/{account_cap(acct, state)}"


def account_in_flight_count(account: str, in_flight: list[InFlightRecord]) -> int:
    """Count in-flight tasks attributed to ``account``.

    Surfaced as a helper because ``account list`` (CLI in PR4) and the
    orchestrator's eligibility check both need it.
    """
    return sum(1 for r in in_flight if r.account == account)


def dispatch_headroom(
    accounts: Iterable[ResolvedAccount],
    in_flight: Sequence[InFlightRecord],
    queue_cap: int | None,
) -> int:
    """How many more tasks may start now, across all accounts.

    Each declared account adds its free slots under its own
    ``max_concurrency``. An account running more than that, because its cap
    was lowered while its tasks ran, adds 0 rather than taking slots from
    the others, and an in-flight task of an account no longer in
    ``accounts`` counts against no account. ``queue_cap`` is the explicit
    queue-wide cap in force (``runner.orchestrator._target_concurrency``),
    ``None`` when there is none; when set, every in-flight task, declared
    or not, counts against it.

    An upper bound: :func:`choose_account` still lowers each account to
    its throttle target and skips one that takes no tasks.
    """
    in_flight = list(in_flight)
    free = sum(
        max(
            0,
            acct.policy.concurrency.max_concurrency - account_in_flight_count(acct.name, in_flight),
        )
        for acct in accounts
    )
    if queue_cap is None:
        return free
    return max(0, min(free, queue_cap - len(in_flight)))


@dataclass(frozen=True)
class QueueCeiling:
    """The most tasks a queue can run at once, and where that number comes from.

    ``configured`` is the queue TOML's ``[concurrency].max_concurrency``,
    ``None`` when the key is left out. ``account_caps`` maps each account to
    its own ``max_concurrency`` from its ``runner-account.toml``. Build it
    with :meth:`of` from the policies ``config.loader.resolve_accounts``
    returned this tick, so an edit to an account's file shows within a tick.

    ``broken`` names the accounts whose ``runner-account.toml`` does not
    load (``config.loader.BrokenAccount``). They take no tasks, so they add
    nothing to the sum; :meth:`describe` names them.

    Dispatch itself uses :func:`dispatch_headroom`, which counts free slots
    per account. This is the summary the supervisor's log and the CLI show,
    and the cap the daemon gives a usage reading it cannot attribute.
    ``[concurrency].initial_concurrency``'s warm-up cap is not part of it.
    """

    configured: int | None
    account_caps: Mapping[str, int]
    broken: tuple[str, ...] = ()

    @classmethod
    def of(
        cls,
        configured: int | None,
        policies: Mapping[str, AccountPolicy],
        broken: Iterable[str] = (),
    ) -> QueueCeiling:
        """The ceiling for ``configured`` over ``policies``, keyed by account name."""
        return cls(
            configured=configured,
            account_caps={name: p.concurrency.max_concurrency for name, p in policies.items()},
            broken=tuple(broken),
        )

    @property
    def accounts_total(self) -> int:
        """The sum of the accounts' own ``max_concurrency``."""
        return sum(self.account_caps.values())

    @property
    def binds(self) -> bool:
        """Whether ``configured`` holds the queue below its accounts' own caps.

        A value equal to or above :attr:`accounts_total` never limits
        dispatch, because no account runs more than its own cap.
        """
        return self.configured is not None and self.configured < self.accounts_total

    @property
    def value(self) -> int:
        """The most tasks the queue's accounts can run at once: ``configured``
        when it binds, else :attr:`accounts_total`."""
        if self.configured is not None and self.binds:
            return self.configured
        return self.accounts_total

    @property
    def breakdown(self) -> str:
        """Each account's cap, in declaration order: ``personal 5 + work 3``,
        or ``none`` when no account's policy loaded."""
        return " + ".join(f"{name} {cap}" for name, cap in self.account_caps.items()) or "none"

    def describe(self) -> str:
        """The ceiling, where it comes from and whether it binds, on one line."""
        if self.configured is not None and self.binds:
            text = (
                f"{self.configured} from [concurrency].max_concurrency, which binds: "
                f"the accounts' max_concurrency sum to {self.accounts_total} ({self.breakdown})"
            )
        else:
            text = f"{self.value}, the sum of the accounts' max_concurrency ({self.breakdown})"
            if self.configured is not None:
                text += f"; [concurrency].max_concurrency = {self.configured} does not bind"
        if self.broken:
            text += f"; not counted until fixed: {', '.join(self.broken)}"
        return text

    def as_json(self) -> dict[str, object]:
        """The fields ``--json`` output carries. ``ceiling`` is :attr:`value`."""
        return {
            "ceiling": self.value,
            "max_concurrency": self.configured,
            "accounts_total": self.accounts_total,
            "account_caps": dict(self.account_caps),
            "binds": self.binds,
            "broken_accounts": list(self.broken),
        }
