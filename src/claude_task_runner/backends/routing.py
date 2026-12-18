"""Which backend an account uses, and whether it may serve a task (ADR-0045)."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from claude_task_runner.backends.base import Backend, ModelResolution, Refusal, RefusalCode
from claude_task_runner.backends.registry import BackendLoadError, backend_enabled, load_backend
from claude_task_runner.backends.tiers import (
    DEFAULT_PROVIDERS,
    Ask,
    data_rule_refusal,
    resolve_request,
    undefined_data_rule,
)

if TYPE_CHECKING:
    from claude_task_runner.config.schema import ResolvedAccount, Settings
    from claude_task_runner.queue.schema import ProviderRefusal, Task, TaskState

_PAIR_REFUSALS = frozenset({RefusalCode.MODEL_UNSUPPORTED, RefusalCode.EFFORT_UNSUPPORTED})
"""The refusals that say the task's (model, effort) pair is wrong, as opposed to the
account being unable to run it."""


def usable_backend(settings: Settings, name: str) -> Backend:
    """The backend ``name``, loaded, when this queue may use it.

    Raises :class:`BackendLoadError` for a backend that is off (the settings
    refuse that at load, so this is the backstop for a settings object built
    another way) or that does not load.
    """
    if not backend_enabled(settings.backends, name):
        raise BackendLoadError(f"backend {name!r} is off: set enabled = true in [backends.{name}]")
    return load_backend(name)


def backend_of(settings: Settings, account: str | None) -> Backend:
    """The backend of the account named ``account``.

    ``None`` is ``claude``: an attempt that records no account. An account that is
    not configured is an error,
    since the account's own backend decides how its worker is started and read.
    Raises :class:`BackendLoadError` for that, for a backend that is off and for
    one that does not load.
    """
    if account is None:
        return usable_backend(settings, "claude")
    for declared in settings.accounts:
        if declared.name == account:
            return usable_backend(settings, declared.backend)
    raise BackendLoadError(
        f"no account named {account!r} is configured; the accounts are: "
        f"{', '.join(a.name for a in settings.accounts)}"
    )


def linux_user_of(settings: Settings, account: str | None) -> str | None:
    """The ``linux_user`` of the account named ``account``, or ``None``.

    ``None`` for no account, an account no longer configured, and an account that runs
    as the supervisor's own user.
    """
    for declared in settings.accounts:
        if declared.name == account:
            return declared.linux_user
    return None


def config_dir_of(settings: Settings, account: str | None) -> str:
    """The ``config_dir`` of the account named ``account``; ``""`` for no account or one no
    longer configured (what a backend reads as its default)."""
    for declared in settings.accounts:
        if declared.name == account:
            return declared.config_dir
    return ""


def backend_of_state(state: TaskState) -> Backend:
    """The backend that started the worker ``state`` records.

    ``claude`` when none is recorded: a state of a ``claude`` worker carries no
    ``backend`` key. It is loaded whether or not the queue still switches the backend on,
    and whether or not its account is still configured: the worker is already
    running and its stream has to be read by the backend that wrote it. Raises
    :class:`BackendLoadError` when that backend no longer loads.
    """
    return load_backend(state.backend or "claude")


def combine(refusals: list[tuple[str, Refusal]]) -> Refusal:
    """One refusal from several, each named by who gave it.

    One refusal stays as it is. Several that agree on the code keep it, with the
    details joined; several that differ get :attr:`RefusalCode.NO_ACCOUNT_SERVES`,
    so the code never claims more than the first of them said.
    """
    if not refusals:
        raise ValueError("combine() needs at least one refusal to combine")
    if len(refusals) == 1:
        return refusals[0][1]
    codes = {r.code for _, r in refusals}
    detail = "; ".join(f"{name}: {r.detail}" for name, r in refusals)
    return Refusal(codes.pop() if len(codes) == 1 else RefusalCode.NO_ACCOUNT_SERVES, detail)


def _pair_refusals(
    model: str, effort: str, settings: Settings, *, backends: Sequence[str] | None = None
) -> list[tuple[str, Refusal]] | None:
    """Each backend's refusal of ``model`` at ``effort``, or ``None`` if one serves it.

    The backends asked are those of the configured accounts, or only ``backends`` among
    them. A backend that cannot be used refuses with
    :attr:`RefusalCode.BACKEND_UNAVAILABLE` instead of raising.
    """
    if not settings.accounts:
        return [("", Refusal(RefusalCode.NO_ACCOUNT_SERVES, "no account is configured"))]
    refusals: list[tuple[str, Refusal]] = []
    names = {a.backend for a in settings.accounts}
    if backends is not None:
        names &= set(backends)
    for name in sorted(names):
        try:
            backend = usable_backend(settings, name)
        except BackendLoadError as exc:
            refusals.append((name, Refusal(RefusalCode.BACKEND_UNAVAILABLE, str(exc))))
            continue
        got = backend.resolve_model(model, effort, settings)
        if isinstance(got, Refusal):
            refusals.append((name, got))
            continue
        pools = sorted({a.pool or "" for a in settings.accounts if a.backend == name})
        if (got.pool or "") in pools:
            return None
        # The backend serves the pair, but no account of it draws on the pool the model does:
        # the selector would hold the task for that, so it is refused here, early, as well.
        refusals.append(
            (
                name,
                Refusal(
                    RefusalCode.NO_ACCOUNT_SERVES,
                    f"model {model!r} draws on quota pool {got.pool!r}, which no {name} account "
                    f"draws on (its accounts' pools: {', '.join(repr(p) for p in pools)})",
                ),
            )
        )
    return refusals


def model_refusal(model: str, effort: str, settings: Settings) -> Refusal | None:
    """Why no account's backend serves ``model`` at ``effort``, or ``None`` if one does.

    A task is servable when at least one configured account's backend resolves
    its pair (:meth:`Backend.resolve_model`). With several backends the refusals
    are combined (:func:`combine`), each named by its backend; with one the text
    is the backend's own, which for ``claude`` is the message the effort check
    always gave.
    """
    refusals = _pair_refusals(model, effort, settings)
    return None if refusals is None else combine(refusals)


def capability_refusal(
    backend: Backend, task: Task, config_dir: str, settings: Settings
) -> Refusal | None:
    """Why ``backend`` will not run ``task`` on the account at ``config_dir``, or ``None``.

    A task field the backend has no meaning for (:meth:`Backend.check_task`) is a
    refusal. A task names what it needs (``needs_capabilities``); a capability the
    backend cannot give this account is a refusal that names it and says why. The
    task is not run degraded.
    """
    unsupported = backend.check_task(task, settings)
    if unsupported is not None:
        return unsupported
    provided = backend.capabilities(config_dir, settings)
    missing = provided.missing(task.needs_capabilities)
    if not missing:
        return None
    reasons = "; ".join(f"{c.value}: {provided.refusals.get(c, 'not available')}" for c in missing)
    return Refusal(
        RefusalCode.CAPABILITY_MISSING,
        f"task {task.id} needs {', '.join(c.value for c in missing)}, which the "
        f"{backend.name} backend cannot give this account ({reasons})",
    )


class SessionRun(NamedTuple):
    """The account and (model, effort) of the run that made a task's session (ADR-0046
    section 4)."""

    account: str
    model: str | None
    effort: str | None

    @classmethod
    def of(cls, state: TaskState | None) -> SessionRun | None:
        """The session ``state`` records, or ``None`` when it has none or no host."""
        if state is None:
            return None
        account = state.session_host_account()
        if account is None:
            return None
        return cls(account, state.session_model, state.session_effort)


@dataclass(frozen=True)
class Serving:
    """How one account serves a task: what is asked of its backend and how the backend
    runs it."""

    tier: str | None
    """The tier the task asked for; ``None`` when it asked for one model."""
    ask: Ask
    """The row (or the task's own model) this account takes."""
    resolution: ModelResolution
    """How the account's backend runs ``ask``."""
    backend: str
    """The account's backend."""


def _session_asks(
    asks: list[Ask], tier: str, session: SessionRun, backend: str
) -> list[Ask] | Refusal:
    """The rows of ``asks`` that resume ``session``: the ones with its (model, effort).

    A session made before the runner recorded its model resumes with any row."""
    if session.model is None:
        return asks
    kept = [a for a in asks if (a.model, a.effort) == (session.model, session.effort)]
    if kept:
        return kept
    return Refusal(
        RefusalCode.MODEL_UNSUPPORTED,
        f"the task's session ran model {session.model!r} at effort {session.effort!r}, "
        f"which tier {tier!r} no longer offers on the {backend} backend; it resumes only "
        "with that model and effort, or starts fresh once its affinity expires",
    )


def backend_serving(
    task: Task,
    backend: Backend,
    settings: Settings,
    *,
    pool: str | None,
    config_dir: str,
    session: SessionRun | None = None,
    refused: Sequence[ProviderRefusal] = (),
) -> Serving | Refusal:
    """How ``backend``, for an account on quota pool ``pool`` whose state root is
    ``config_dir``, serves ``task``, or why it may not.

    Eligibility is per (account, row) (ADR-0046 section 3): a row whose backend is this
    one, whose (model, effort) it serves, on the account's quota pool, for a task whose
    data rules allow the backend's provider (ADR-0047 section 4). The earliest such row
    serves. A task that asks for one model has one row, on any backend. The backend
    must then give the task the capabilities it needs (:func:`capability_refusal`).

    ``session`` is the run that made the task's session on this account: a tiered task
    resumes it only with that run's (model, effort). A task that asks for one model runs
    the model and effort it asks for now, as before tiers.

    ``refused`` is what providers already refused of the task
    (``TaskState.provider_refusals``): a row whose model this backend runs on ``pool``
    and one of them names is skipped, as :attr:`RefusalCode.PROVIDER_REFUSED`.
    """
    by_rule = data_rule_refusal(task, backend.data_egress, settings)
    if by_rule is not None:
        return by_rule
    request = resolve_request(task, settings)
    if isinstance(request, Refusal):
        return request
    asks = [a for a in request.asks if a.backend in (None, backend.name)]
    if not asks:
        return Refusal(
            RefusalCode.MODEL_UNSUPPORTED,
            f"tier {request.tier!r} has no row for the {backend.name} backend",
        )
    if request.tier is not None and session is not None:
        kept = _session_asks(asks, request.tier, session, backend.name)
        if isinstance(kept, Refusal):
            return kept
        asks = kept
    refusals: list[tuple[str, Refusal]] = []
    for ask in asks:
        served = backend.resolve_model(ask.model, ask.effort, settings)
        if isinstance(served, Refusal):
            refusals.append((ask.describe(), served))
            continue
        if served.pool != pool:
            refusals.append(
                (
                    ask.describe(),
                    Refusal(
                        RefusalCode.MODEL_UNSUPPORTED,
                        f"model {ask.model!r} draws on quota pool {served.pool!r}, "
                        f"this account's pool is {pool!r}",
                    ),
                )
            )
            continue
        refusal = next((r for r in refused if r.matches(backend.name, pool, ask.model)), None)
        if refusal is not None:
            refusals.append(
                (
                    ask.describe(),
                    Refusal(
                        RefusalCode.PROVIDER_REFUSED,
                        f"{refusal.describe()} (queue forget-refusals clears it)",
                    ),
                )
            )
            continue
        capability = capability_refusal(backend, task, config_dir, settings)
        if capability is not None:
            return capability
        return Serving(tier=request.tier, ask=ask, resolution=served, backend=backend.name)
    return combine(refusals)


def account_serving(
    task: Task,
    account: str,
    settings: Settings,
    *,
    session: SessionRun | None = None,
    refused: Sequence[ProviderRefusal] = (),
) -> Serving | Refusal:
    """How the configured account named ``account`` serves ``task``, or why it may not
    (:func:`backend_serving`). ``session`` counts only when it is on this account;
    ``refused`` is what providers already refused of the task."""
    try:
        backend = backend_of(settings, account)
    except BackendLoadError as exc:
        return Refusal(RefusalCode.BACKEND_UNAVAILABLE, str(exc))
    declared = next(a for a in settings.accounts if a.name == account)
    return backend_serving(
        task,
        backend,
        settings,
        pool=declared.pool,
        config_dir=declared.config_dir,
        session=session if session is not None and session.account == account else None,
        refused=refused,
    )


def account_refusal(
    task: Task,
    account: str,
    settings: Settings,
    *,
    session: SessionRun | None = None,
    refused: Sequence[ProviderRefusal] = (),
) -> Refusal | None:
    """Why the account named ``account`` may not take ``task``, or ``None``
    (:func:`account_serving`). This is the account-level half of routing (ADR-0045 §7):
    throttle state, caps and pauses say whether an account *can* take a task now, this
    says whether it *may*."""
    served = account_serving(task, account, settings, session=session, refused=refused)
    return served if isinstance(served, Refusal) else None


def _row_refusal(ask: Ask, settings: Settings) -> Refusal | None:
    """Why no configured account of the row's backend serves ``ask``, or ``None``: the
    backend has no account, refuses the (model, effort), or serves it on a quota pool
    none of its accounts draws on (:func:`_pair_refusals`)."""
    assert ask.backend is not None
    if not any(a.backend == ask.backend for a in settings.accounts):
        return Refusal(RefusalCode.NO_ACCOUNT_SERVES, f"no account uses the {ask.backend} backend")
    refusals = _pair_refusals(ask.model, ask.effort, settings, backends=(ask.backend,))
    return None if refusals is None else combine(refusals)


def request_refusal(task: Task, settings: Settings) -> Refusal | None:
    """Why no configured account's backend serves what ``task`` asks for, or ``None``.

    The queue-wide check of ``queue add``, ``queue list``, the doctor and
    force-dispatch: a tier no ``[model_tiers.<name>]`` defines
    (:attr:`RefusalCode.TIER_UNDEFINED`); a tier no row of which a configured account's
    backend serves (:attr:`RefusalCode.TIER_UNSERVED`, each row's reason named); a
    model no backend serves at the effort (:func:`model_refusal`'s text, as before
    tiers); a data rule nothing defines. Whether a data rule allows some account's
    provider is the account-level half (:func:`account_serving`).
    """
    request = resolve_request(task, settings)
    if isinstance(request, Refusal):
        return request
    undefined = undefined_data_rule(task, settings)
    if undefined is not None:
        return undefined
    exact = request.exact
    if exact is not None:
        return model_refusal(exact.model, exact.effort, settings)
    reasons: list[str] = []
    for ask in request.asks:
        why = _row_refusal(ask, settings)
        if why is None:
            return None
        reasons.append(f"row {ask.row + 1} ({ask.describe()}): {why}")
    return Refusal(
        RefusalCode.TIER_UNSERVED,
        f"no row of tier {request.tier!r} is served: " + "; ".join(reasons),
    )


_REQUEST_CODES = frozenset(
    {RefusalCode.TIER_UNDEFINED, RefusalCode.TIER_UNSERVED, RefusalCode.DATA_RULE_REFUSED}
)
"""The refusals of :func:`request_refusal` that are about a tier or a data rule, as
opposed to a model no backend serves at the effort."""


def is_effort_refusal(refusal: Refusal) -> bool:
    """Whether :func:`request_refusal`'s ``refusal`` is a model no backend serves at the
    effort (the ``invalid effort`` of ADR-0010), not a tier or a data rule."""
    return refusal.code not in _REQUEST_CODES


def describe_request_refusal(refusal: Refusal) -> str:
    """:func:`request_refusal`'s refusal for the operator: ``invalid effort: <detail>``
    for a model no backend serves at the effort, as before tiers (ADR-0010), else the
    typed refusal (``tier_undefined: ...``)."""
    if is_effort_refusal(refusal):
        return f"invalid effort: {refusal.detail}"
    return str(refusal)


def hold_reason(
    task: Task,
    settings: Settings,
    *,
    broken: Collection[str] = (),
    affined: str | None = None,
    session: SessionRun | None = None,
    refused: Sequence[ProviderRefusal] = (),
) -> str | None:
    """The ``deferred_reason`` to park ``task`` with when no account may take it, or ``None``.

    The selector's gate. It asks what dispatch asks, of the accounts the task can
    reach, so a task is admitted exactly when some account may run it, and a task it
    parked is released once one can. A model no backend serves at the effort is the
    ``invalid effort:`` hold of ADR-0010, with the backends' own text; a tier that is
    not defined or that no row serves (ADR-0046), and any other refusal (a data rule,
    a capability, an unusable backend) is :data:`runner.effort_levels.NO_BACKEND_HOLD_PREFIX`
    and names the reason.

    The accounts the task can reach are the ones routing may pick: ``broken``
    accounts take no tasks (they are named by every decline), a task's session
    ``affined`` account takes it whatever the rest could (with ``session``'s model, for
    a tiered task), and then its own pin (``task.account``) does. An account that must
    take the task and may not is a hold that names it and why, instead of a decline
    repeated every tick. With no account left the task is not held: routing says why
    nothing takes it. ``refused`` is what providers already refused of the task: an
    account that would run only those is one that may not take it, so a task every
    provider it can reach refused is held, with each refusal named.
    """
    from claude_task_runner.runner import effort_levels as effort_levels_mod

    request = resolve_request(task, settings)
    if isinstance(request, Refusal):
        return effort_levels_mod.NO_BACKEND_HOLD_PREFIX + str(request)
    exact = request.exact
    if exact is not None:
        pair = _pair_refusals(exact.model, exact.effort, settings)
        if pair is not None and all(r.code in _PAIR_REFUSALS for _, r in pair):
            return effort_levels_mod.HOLD_REASON_PREFIX + combine(pair).detail
    else:
        unserved = request_refusal(task, settings)
        if unserved is not None and unserved.code is RefusalCode.TIER_UNSERVED:
            return effort_levels_mod.NO_BACKEND_HOLD_PREFIX + str(unserved)
    reachable = [a.name for a in settings.accounts if a.name not in broken]
    for kind, name in (("session host", affined), ("pinned", task.account)):
        if name is not None and name in reachable:
            why = account_refusal(task, name, settings, session=session, refused=refused)
            if why is None:
                return None
            return (
                effort_levels_mod.NO_BACKEND_HOLD_PREFIX
                + f"{kind} account {name!r} cannot take this task: {why.detail}"
            )
    if not reachable:
        return None
    refusals: list[tuple[str, Refusal]] = []
    for name in reachable:
        why = account_refusal(task, name, settings, refused=refused)
        if why is None:
            return None
        refusals.append((name, why))
    if len(refusals) == 1 and refusals[0][1].code is RefusalCode.DATA_RULE_REFUSED:
        # The account a data rule keeps the task from is named, as several are by combine().
        name, why = refusals[0]
        return effort_levels_mod.NO_BACKEND_HOLD_PREFIX + f"{name}: {why.detail}"
    return effort_levels_mod.NO_BACKEND_HOLD_PREFIX + combine(refusals).detail


def backend_rank(settings: Settings, account: ResolvedAccount) -> int:
    """Where ``account``'s backend stands in ``[dispatch].backend_order``: its index, or
    after every listed backend. Every account ranks alike when the list is empty."""
    order = settings.dispatch.backend_order
    if not order:
        return 0
    return order.index(account.backend) if account.backend in order else len(order)


def is_plain(task: Task, settings: Settings) -> bool:
    """Whether ``task`` asks for one model and may go to ``anthropic``: on a queue whose
    accounts all use ``claude`` it is then routed as before tiers and data rules."""
    request = resolve_request(task, settings)
    return (
        not isinstance(request, Refusal)
        and request.exact is not None
        and data_rule_refusal(task, "anthropic", settings) is None
    )


def all_claude(settings: Settings) -> bool:
    """Whether every configured account uses the ``claude`` backend."""
    return all(a.backend == "claude" for a in settings.accounts)


def account_filters(
    task: Task,
    settings: Settings,
    *,
    session: SessionRun | None = None,
    refused: Sequence[ProviderRefusal] = (),
) -> tuple[
    Callable[[ResolvedAccount], Refusal | None] | None,
    Callable[[ResolvedAccount], tuple[int, int]] | None,
]:
    """The ``serves`` and ``rank`` arguments of ``choose_account`` for ``task``.

    ``serves`` refuses an account no row of the task's request may run on
    (:func:`account_serving`, with ``session`` for the account that hosts it). ``rank``
    is the account's ``[dispatch].backend_order`` group, then the index of the row it
    serves (ADR-0046 section 3), so within a group the earliest row with an account
    that can take the task now wins; for a tier whose ``order`` is ``"utilisation"`` the
    row is left out, and the group's least-used account wins.

    A plain task (:func:`is_plain`) on a queue whose accounts all use ``claude`` gets
    neither: ``claude`` gives every capability and the selector has already checked the
    pair, so its routing needs no filter. A task a provider refused
    (``refused``) is filtered all the same.
    """
    if all_claude(settings) and is_plain(task, settings) and not refused:
        return None, None
    served: dict[str, Serving | Refusal] = {}

    def serving(account: ResolvedAccount) -> Serving | Refusal:
        if account.name not in served:
            served[account.name] = account_serving(
                task, account.name, settings, session=session, refused=refused
            )
        return served[account.name]

    def serves(account: ResolvedAccount) -> Refusal | None:
        got = serving(account)
        return got if isinstance(got, Refusal) else None

    def rank(account: ResolvedAccount) -> tuple[int, int]:
        got = serving(account)
        row = got.ask.row if isinstance(got, Serving) else 0
        tier = got.tier if isinstance(got, Serving) else None
        if tier is not None and settings.model_tiers[tier].order == "utilisation":
            row = 0
        return (backend_rank(settings, account), row)

    return serves, rank


def data_rule_notices(settings: Settings) -> list[str]:
    """For each provider that the default data rule does not allow, a line naming the
    accounts of that provider, saying they take no task that names no data rule, and
    naming the settings that would let them (ADR-0047 section 4).

    The default is ``[queue].default_data_rule``, or ``anthropic`` only when it is unset.
    A provider that no ``[data_rules.<name>]`` allows takes no task at all. Empty when the
    default allows every configured account's provider. A backend that does not load is
    reported by the doctor's ``backends`` check and left out here.
    """
    by_provider: dict[str, list[str]] = {}
    for account in settings.accounts:
        try:
            provider = usable_backend(settings, account.backend).data_egress
        except BackendLoadError:
            continue
        by_provider.setdefault(provider, []).append(account.name)
    default = settings.queue.default_data_rule
    rules = settings.data_rules
    if default is None:
        allowed = set(DEFAULT_PROVIDERS)
        why = "[queue].default_data_rule is unset, so a task with no data rule may go to anthropic only"
    else:
        allowed = set(rules[default].providers) if default in rules else set()
        why = f"[queue].default_data_rule = {default!r} does not allow it"
    notices: list[str] = []
    for provider, names in sorted(by_provider.items()):
        if provider in allowed:
            continue
        others = sorted(n for n, r in rules.items() if provider in r.providers)
        reach = (
            f"only a task that names a data rule allowing it ({', '.join(others)})"
            if others
            else "no task at all, since no [data_rules.<name>] allows it"
        )
        notices.append(
            f"account(s) {', '.join(names)} (provider {provider}) get {reach}: {why}. To let "
            f"them take tasks, add a [data_rules.<name>] whose providers include "
            f'{provider!r} and set [queue].default_data_rule = "<name>"'
        )
    return notices
