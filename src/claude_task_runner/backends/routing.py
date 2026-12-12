"""Which backend an account uses, and whether it may serve a task (ADR-0045)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from claude_task_runner.backends.base import Backend, ModelResolution, Refusal, RefusalCode
from claude_task_runner.backends.registry import BackendLoadError, backend_enabled, load_backend

if TYPE_CHECKING:
    from claude_task_runner.config.schema import ResolvedAccount, Settings
    from claude_task_runner.queue.schema import Task


def backend_of(settings: Settings, account: str | None) -> Backend:
    """The backend of the account named ``account``.

    ``None``, and an account not in ``settings.accounts`` (one removed while a
    worker of it ran), is ``claude``: the runner had no other backend before
    ADR-0045, and every state written then belongs to it. Raises
    :class:`BackendLoadError` for a backend that is off (the settings refuse that
    at load, so this is the backstop for a settings object built another way) or
    that does not load.
    """
    name = "claude"
    # ``getattr``: some tests hand the dispatch path a settings stub that has no
    # accounts. The real ``Settings`` always carries the list.
    for declared in getattr(settings, "accounts", ()):
        if declared.name == account:
            name = declared.backend
            break
    if not backend_enabled(getattr(settings, "backends", {}), name):
        raise BackendLoadError(f"backend {name!r} is off: set enabled = true in [backends.{name}]")
    return load_backend(name)


def lane_refusal(task: Task, account: ResolvedAccount, settings: Settings) -> Refusal | None:
    """Why ``account`` cannot take ``task``, or ``None``: its backend does not serve the
    task's (model, effort), the model draws on another quota pool than the account's,
    or the backend cannot give a capability the task needs (:func:`capability_refusal`).

    This is the account-level half of routing (ADR-0045 §7): throttle state, caps and
    pauses say whether an account *can* take a task now, this says whether it *may*.
    """
    backend = backend_of(settings, account.name)
    served = backend.resolve_model(task.model, task.effort, settings)
    if isinstance(served, Refusal):
        return served
    if served.pool != account.pool:
        return Refusal(
            RefusalCode.MODEL_UNSUPPORTED,
            f"model {task.model!r} draws on quota pool {served.pool!r}, "
            f"this account's pool is {account.pool!r}",
        )
    return capability_refusal(backend, task, account.config_dir, settings)


def backend_rank(settings: Settings, account: ResolvedAccount) -> int:
    """Where ``account``'s backend stands in ``[dispatch].backend_order``: its index, or
    after every listed backend. Every account ranks alike when the list is empty."""
    order = getattr(getattr(settings, "dispatch", None), "backend_order", ())
    if not order:
        return 0
    return order.index(account.backend) if account.backend in order else len(order)


def account_filters(
    task: Task, settings: Settings
) -> tuple[
    Callable[[ResolvedAccount], Refusal | None] | None, Callable[[ResolvedAccount], int] | None
]:
    """The ``serves`` and ``rank`` arguments of ``choose_account`` for ``task``.

    A queue whose accounts all use ``claude`` gets neither: every account serves every
    task the queue-wide effort check let through, and the order is the usual one, so
    its routing is exactly what it was before backends existed.
    """
    if all(a.backend == "claude" for a in getattr(settings, "accounts", ())):
        return None, None
    return (
        lambda account: lane_refusal(task, account, settings),
        lambda account: backend_rank(settings, account),
    )


def model_refusal(model: str, effort: str, settings: Settings) -> Refusal | None:
    """Why no account's backend serves ``model`` at ``effort``, or ``None`` if one does.

    A task is servable when at least one configured account's backend resolves
    its pair (:meth:`Backend.resolve_model`). With several backends the refusals
    are joined, each named by its backend; with one the text is the backend's own,
    which for ``claude`` is the message the effort check always gave. Settings with
    no accounts are asked of ``claude``.
    """
    names = sorted({a.backend for a in getattr(settings, "accounts", ())}) or ["claude"]
    refusals: list[tuple[str, Refusal]] = []
    for name in names:
        got = load_backend(name).resolve_model(model, effort, settings)
        if isinstance(got, ModelResolution):
            return None
        refusals.append((name, got))
    if len(refusals) == 1:
        return refusals[0][1]
    detail = "; ".join(f"{name}: {r.detail}" for name, r in refusals)
    return Refusal(refusals[0][1].code, detail)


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
