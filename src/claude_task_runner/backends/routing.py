"""Which backend an account uses, and whether it may serve a task (ADR-0045)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from claude_task_runner.backends.base import Backend, ModelResolution, Refusal, RefusalCode
from claude_task_runner.backends.registry import BackendLoadError, backend_enabled, load_backend

if TYPE_CHECKING:
    from claude_task_runner.config.schema import ResolvedAccount, Settings
    from claude_task_runner.queue.schema import Task, TaskState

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

    ``None`` is ``claude``: an attempt that predates accounts, written when the
    runner had no other backend. An account that is not configured is an error,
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


def backend_of_state(state: TaskState) -> Backend:
    """The backend that started the worker ``state`` records.

    ``claude`` when none is recorded: every state written before ADR-0045 belongs
    to it. It is loaded whether or not the queue still switches the backend on,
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
    if len(refusals) == 1:
        return refusals[0][1]
    codes = {r.code for _, r in refusals}
    detail = "; ".join(f"{name}: {r.detail}" for name, r in refusals)
    return Refusal(codes.pop() if len(codes) == 1 else RefusalCode.NO_ACCOUNT_SERVES, detail)


def _pair_refusals(model: str, effort: str, settings: Settings) -> list[tuple[str, Refusal]] | None:
    """Each backend's refusal of ``model`` at ``effort``, or ``None`` if one serves it.

    A backend that cannot be used refuses with :attr:`RefusalCode.BACKEND_UNAVAILABLE`
    instead of raising.
    """
    refusals: list[tuple[str, Refusal]] = []
    for name in sorted({a.backend for a in settings.accounts}):
        try:
            backend = usable_backend(settings, name)
        except BackendLoadError as exc:
            refusals.append((name, Refusal(RefusalCode.BACKEND_UNAVAILABLE, str(exc))))
            continue
        got = backend.resolve_model(model, effort, settings)
        if isinstance(got, ModelResolution):
            return None
        refusals.append((name, got))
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
    unsupported = backend.check_task(task)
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


def account_refusal(task: Task, account: str, settings: Settings) -> Refusal | None:
    """Why the account named ``account`` may not take ``task``, or ``None``.

    Its backend does not serve the task's (model, effort), the model draws on another
    quota pool than the account's, or the backend cannot give a capability the task
    needs on this account (:func:`capability_refusal`). This is the account-level half
    of routing (ADR-0045 §7): throttle state, caps and pauses say whether an account
    *can* take a task now, this says whether it *may*.
    """
    try:
        backend = backend_of(settings, account)
    except BackendLoadError as exc:
        return Refusal(RefusalCode.BACKEND_UNAVAILABLE, str(exc))
    served = backend.resolve_model(task.model, task.effort, settings)
    if isinstance(served, Refusal):
        return served
    declared = next(a for a in settings.accounts if a.name == account)
    if served.pool != declared.pool:
        return Refusal(
            RefusalCode.MODEL_UNSUPPORTED,
            f"model {task.model!r} draws on quota pool {served.pool!r}, "
            f"this account's pool is {declared.pool!r}",
        )
    return capability_refusal(backend, task, declared.config_dir, settings)


def hold_reason(task: Task, settings: Settings) -> str | None:
    """The ``deferred_reason`` to park ``task`` with when no account may take it, or ``None``.

    The selector's gate. It asks what dispatch asks, of every account, so a task is
    admitted exactly when some account may run it, and a task it parked is released
    once one can. A pair no backend serves is the ``invalid effort:`` hold of
    ADR-0010, with the backends' own text; any other refusal (a capability, an
    unusable backend) is :data:`runner.effort_levels.NO_BACKEND_HOLD_PREFIX` and
    names each account's reason.
    """
    from claude_task_runner.runner import effort_levels as effort_levels_mod

    pair = _pair_refusals(task.model, task.effort, settings)
    if pair is not None and all(r.code in _PAIR_REFUSALS for _, r in pair):
        return effort_levels_mod.HOLD_REASON_PREFIX + combine(pair).detail
    refusals: list[tuple[str, Refusal]] = []
    for acct in settings.accounts:
        why = account_refusal(task, acct.name, settings)
        if why is None:
            return None
        refusals.append((acct.name, why))
    return effort_levels_mod.NO_BACKEND_HOLD_PREFIX + combine(refusals).detail


def backend_rank(settings: Settings, account: ResolvedAccount) -> int:
    """Where ``account``'s backend stands in ``[dispatch].backend_order``: its index, or
    after every listed backend. Every account ranks alike when the list is empty."""
    order = settings.dispatch.backend_order
    if not order:
        return 0
    return order.index(account.backend) if account.backend in order else len(order)


def account_filters(
    task: Task, settings: Settings
) -> tuple[
    Callable[[ResolvedAccount], Refusal | None] | None, Callable[[ResolvedAccount], int] | None
]:
    """The ``serves`` and ``rank`` arguments of ``choose_account`` for ``task``.

    A queue whose accounts all use ``claude`` gets neither: ``claude`` gives every
    capability and the selector has already checked the pair, so its routing is
    exactly what it was before backends existed.
    """
    if all(a.backend == "claude" for a in settings.accounts):
        return None, None
    return (
        lambda account: account_refusal(task, account.name, settings),
        lambda account: backend_rank(settings, account),
    )
