"""The directory an attempt runs in.

A backend may run a task somewhere other than its ``working_dir``
(:meth:`backends.base.Backend.workspace`): ``agy`` may not run in a worktree of the
operator's repository, so it runs each task in a clone of its own. The dispatch puts
that directory in place of ``working_dir`` for the whole attempt, and records it on the
state (:attr:`queue.schema.TaskState.workspace`), so a resume of the attempt's session
and a supervisor that adopts or finalizes its worker use the same one.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan

if TYPE_CHECKING:
    from claude_task_runner.backends.base import Backend
    from claude_task_runner.config.schema import Settings
    from claude_task_runner.queue.schema import Task, TaskState


def attempt_workspace(
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    backend: Backend,
    settings: Settings | None,
    account: str | None,
) -> Path | None:
    """The directory this attempt runs ``task`` in in place of its ``working_dir``, or
    ``None`` for the task's own. A resume of a session on the account that made it runs
    where that session ran; otherwise the backend names it. Raises
    :class:`backends.base.BackendUnavailable` when the backend cannot."""
    if (
        plan.strategy is ResumeStrategy.RESUME
        and state.workspace is not None
        and state.session_account == account
    ):
        return Path(state.workspace)
    if settings is None:
        return None
    return backend.workspace(task, settings)
