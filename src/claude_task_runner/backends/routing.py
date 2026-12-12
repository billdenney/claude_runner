"""Which backend an account uses, and whether it may serve a task (ADR-0045)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from claude_task_runner.backends.base import Backend, ModelResolution, Refusal, RefusalCode
from claude_task_runner.backends.registry import BackendLoadError, backend_enabled, load_backend

if TYPE_CHECKING:
    from claude_task_runner.config.schema import Settings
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
