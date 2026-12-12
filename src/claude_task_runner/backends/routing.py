"""Which backend an account uses, and whether it may serve a task (ADR-0045)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from claude_task_runner.backends.base import Backend, Refusal, RefusalCode
from claude_task_runner.backends.registry import load_backend

if TYPE_CHECKING:
    from claude_task_runner.config.schema import Settings
    from claude_task_runner.queue.schema import Task


def backend_of(settings: Settings, account: str | None) -> Backend:
    """The backend of the account named ``account``.

    ``None``, and an account not in ``settings.accounts`` (one removed while a
    worker of it ran), is ``claude``: the runner had no other backend before
    ADR-0045, and every state written then belongs to it.
    """
    name = "claude"
    # ``getattr``: some tests hand the dispatch path a settings stub that has no
    # accounts. The real ``Settings`` always carries the list.
    for declared in getattr(settings, "accounts", ()):
        if declared.name == account:
            name = declared.backend
            break
    return load_backend(name)


def executable_of(settings: Settings, backend: Backend) -> str:
    """The executable ``backend`` is started with, from its settings."""
    return backend.default_executable(settings)


def capability_refusal(
    backend: Backend, task: Task, config_dir: str, settings: Settings
) -> Refusal | None:
    """Why ``backend`` will not run ``task`` on the account at ``config_dir``, or ``None``.

    A task names what it needs (``needs_capabilities``); a capability the
    backend cannot give this account is a refusal that names it and says why.
    The task is not run degraded.
    """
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
