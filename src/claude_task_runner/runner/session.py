"""Session resume logic — try ``--resume <id>`` then fall back to fresh.

See ADR-0005. The resume path is:

1. If the task has a ``session_id`` AND the backend of the account the attempt
   is dispatched through says that session exists (for ``claude``, a JSONL
   under the account's own ``CLAUDE_CONFIG_DIR``), resume it with a
   continuation prompt.
2. Every resume attempt, whatever its outcome, increments
   ``TaskState.resume_attempts``. A resume that fails is not retried
   fresh within the same attempt; the next attempt is planned again.
3. Once ``resume_attempts`` reaches ``[session].max_resume_attempts``,
   only fresh dispatches are attempted.

This module decides **which strategy to use** and constructs the argv
for the dispatcher. The actual subprocess management is in
:mod:`runner.dispatcher`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from claude_task_runner.config.schema import SessionSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner.preamble import apply_preamble


class ResumeStrategy(StrEnum):
    """Which spawn strategy the dispatcher should use for the next attempt."""

    FRESH = "fresh"
    """Run with the original prompt — no ``--resume``."""

    RESUME = "resume"
    """Run with ``claude --resume <session_id>`` and a continuation prompt."""


@dataclass(frozen=True)
class SpawnPlan:
    """Argv-building input for :mod:`runner.dispatcher`.

    Attributes
    ----------
    strategy
        FRESH or RESUME.
    session_id
        Set on RESUME; ``None`` on FRESH.
    prompt
        The text to pass via ``--print``. For FRESH this is ``task.prompt``;
        for RESUME a short continuation marker. Each may follow a preamble.
    extra_args
        Optional list of additional args (e.g. ``--model``,
        ``--allowedTools``) the dispatcher should pass through.
    """

    strategy: ResumeStrategy
    session_id: str | None
    prompt: str
    extra_args: list[str]


SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
"""What a conversation id looks like, for every backend: one file name, with no separator, no
dot at the start and no glob character, so an id is never taken for a path."""


def is_session_id(session_id: str) -> bool:
    """Whether ``session_id`` is a plain id (:data:`SESSION_ID`) and may be looked up as a file."""
    return SESSION_ID.fullmatch(session_id) is not None


class SessionLookupError(RuntimeError):
    """The place a session would be kept could not be searched. It is not "no session": a
    resume the runner could not look for must not start the task again from its prompt."""


CONTINUATION_PROMPT = "Continue where you left off."
"""The prompt sent on a successful ``--resume`` to nudge the model
forward without restating the full task."""


def plan_next_spawn(
    task: Task,
    state: TaskState,
    *,
    settings: SessionSettings,
    session_exists: Callable[[str], bool],
    extra_args: list[str] | None = None,
    preamble: str | None = None,
    resume_preamble: str | None = None,
) -> SpawnPlan:
    """Decide whether the next attempt resumes or starts fresh.

    Decision tree:

    * No ``state.session_id`` → FRESH.
    * ``state.resume_attempts >= max_resume_attempts`` → FRESH (the
      dispatcher counts every resume attempt, successful or not).
    * ``session_exists(state.session_id)`` is false → FRESH.
    * Otherwise → RESUME.

    There is no fast fall-through: a ``--resume`` that fails counts
    toward the cap like any other, and the next attempt is planned here.

    ``preamble`` is the runner's operational block
    (:func:`runner.preamble.worker_preamble`), prepended to the prompt on
    FRESH only. RESUME sends a continuation marker to a session that was
    started with it, so prepending again would repeat it mid-conversation.
    ``None`` leaves ``task.prompt`` byte-identical.

    ``resume_preamble`` (:func:`runner.preamble.resume_preamble`) is prepended
    to that marker on RESUME only: what a session has to do again each time it
    restarts. ``None`` sends the marker alone.

    ``session_exists`` is the backend's answer, for the account the attempt is
    dispatched through (:meth:`backends.base.Backend.session_exists`): a session
    lives where its own account keeps it, and the planner has no default place
    to look, so a caller cannot leave the account out (ADR-0005, ADR-0045). A backend that
    cannot tell raises :class:`SessionLookupError` rather than answer no: the attempt is not
    dispatched, since planning FRESH would throw the session away.
    """
    args = list(extra_args or [])
    fresh = SpawnPlan(
        strategy=ResumeStrategy.FRESH,
        session_id=None,
        prompt=apply_preamble(task.prompt, preamble),
        extra_args=args,
    )

    if not state.session_id:
        return fresh

    if state.resume_attempts >= settings.max_resume_attempts:
        return fresh

    if not session_exists(state.session_id):
        return fresh

    return SpawnPlan(
        strategy=ResumeStrategy.RESUME,
        session_id=state.session_id,
        prompt=apply_preamble(CONTINUATION_PROMPT, resume_preamble),
        extra_args=args,
    )
