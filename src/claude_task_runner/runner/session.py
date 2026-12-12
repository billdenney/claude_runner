"""Session resume logic — try ``claude --resume <id>`` then fall back to fresh.

See ADR-0005. The resume path is:

1. If the task has a ``session_id`` AND a session JSONL exists at the
   conventional Claude Code location, try ``claude --resume <id>`` with
   a continuation prompt.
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

import logging
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from claude_task_runner.as_user import Runner, ask
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.paths import ConfigDirError, effective_config_dir
from claude_task_runner.config.schema import SessionSettings
from claude_task_runner.queue.schema import Task, TaskState

logger = logging.getLogger(__name__)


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
        for RESUME a short continuation marker.
    extra_args
        Optional list of additional args (e.g. ``--model``,
        ``--allowedTools``) the dispatcher should pass through.
    """

    strategy: ResumeStrategy
    session_id: str | None
    prompt: str
    extra_args: list[str]


CONTINUATION_PROMPT = "Continue where you left off."
"""The prompt sent on a successful ``--resume`` to nudge the model
forward without restating the full task."""


SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
"""What a conversation id looks like, for every backend: one file name, with no separator, no
dot at the start and no glob character, so an id is never taken for a path."""


def is_session_id(session_id: str) -> bool:
    """Whether ``session_id`` is a plain id (:data:`SESSION_ID`) and may be looked up as a file."""
    return SESSION_ID.fullmatch(session_id) is not None


class SessionLookupError(RuntimeError):
    """The place a session would be kept could not be searched. It is not "no session": a
    resume the runner could not look for must not start the task again from its prompt."""


_FIND_SESSION = (
    'if test -d "$1"; then '
    'if find "$1" -mindepth 2 -maxdepth 2 -name "$2.jsonl" -print -quit | grep -q .; '
    "then echo yes; else echo no; fi; else echo no; fi"
)
"""What the account's user runs: ``yes`` when ``<projects>/<slug>/<id>.jsonl`` is there."""


def session_jsonl_exists(
    session_id: str,
    *,
    claude_projects_dir: Path,
    linux_user: str | None = None,
    run: Runner | None = None,
) -> bool:
    """True iff a JSONL for ``session_id`` is found under ``claude_projects_dir``.

    Scans recursively because Claude Code namespaces sessions by
    project directory; the project dir name is a slug we can't recover
    from the session id alone. The directory is the ``projects`` folder of
    the account the session lives in (:func:`config.paths.effective_config_dir`):
    each account keeps its sessions under its own ``CLAUDE_CONFIG_DIR``, so
    ``claude --resume`` finds a session only when run with that account's.

    An account that runs as another user keeps it in that user's home, which the
    supervisor may not be able to enter: the user is asked (``find`` as that user,
    :mod:`as_user`). An id that is not a plain id is no session. A place that cannot be
    searched, or a user who cannot be asked, is a :class:`SessionLookupError`, never "no".
    """
    if not is_session_id(session_id):
        return False
    base = claude_projects_dir
    if needs_sudo(linux_user):
        found = ask(str(linux_user), _FIND_SESSION, str(base), session_id, run=run)
        if found is None:
            raise SessionLookupError(
                f"could not ask {linux_user!r} whether session {session_id} is under {base} "
                "(sudo -n -u must be allowed to run sh as that user)"
            )
        return found
    target = f"{session_id}.jsonl"
    try:
        if not base.exists():
            return False
        for project_dir in base.iterdir():
            if project_dir.is_dir() and (project_dir / target).exists():
                return True
    except OSError as exc:
        raise SessionLookupError(f"cannot search {base} for session {session_id}: {exc}") from exc
    return False


def plan_next_spawn(
    task: Task,
    state: TaskState,
    *,
    settings: SessionSettings,
    extra_args: list[str] | None = None,
    config_dir: str | None = None,
    linux_user: str | None = None,
    claude_projects_dir: Path | None = None,
) -> SpawnPlan:
    """Decide whether the next attempt resumes or starts fresh.

    Decision tree:

    * No ``state.session_id`` → FRESH.
    * ``state.resume_attempts >= max_resume_attempts`` → FRESH (the
      dispatcher counts every resume attempt, successful or not).
    * Session JSONL doesn't exist on disk → FRESH.
    * Otherwise → RESUME.

    There is no fast fall-through: a ``--resume`` that fails counts
    toward the cap like any other, and the next attempt is planned here.

    Exactly one of ``config_dir`` and ``claude_projects_dir`` says where the
    session lives; neither has a default, so a caller cannot leave the account
    out and silently look in ``~/.claude``. ``config_dir`` is the
    ``CLAUDE_CONFIG_DIR`` of the account the attempt is dispatched through
    (empty: claude's default) and ``linux_user`` that account's, which
    together say where it keeps its sessions
    (:func:`config.paths.effective_config_dir`); it hosts the task's session
    whenever it has one (ADR-0024). A ``config_dir`` that cannot be expanded
    finds no session, so the plan is FRESH and the dispatch then refuses the
    same directory with its own reason. ``claude_projects_dir`` names the ``projects`` folder
    itself, for a caller that already has it. Raises :class:`SessionLookupError` when the
    place cannot be searched (:func:`session_jsonl_exists`): the attempt is not dispatched,
    since planning FRESH would throw the session away.
    """
    if (config_dir is None) == (claude_projects_dir is None):
        raise ValueError("plan_next_spawn needs exactly one of config_dir and claude_projects_dir")
    args = list(extra_args or [])
    fresh = SpawnPlan(
        strategy=ResumeStrategy.FRESH,
        session_id=None,
        prompt=task.prompt,
        extra_args=args,
    )

    if not state.session_id:
        return fresh

    if state.resume_attempts >= settings.max_resume_attempts:
        return fresh

    if claude_projects_dir is not None:
        projects = claude_projects_dir
    else:
        try:
            projects = effective_config_dir(config_dir, linux_user) / "projects"
        except ConfigDirError as exc:
            logger.debug(
                "task %s plans FRESH, its account's config_dir is unusable: %s", task.id, exc
            )
            return fresh
    if not session_jsonl_exists(
        state.session_id, claude_projects_dir=projects, linux_user=linux_user
    ):
        return fresh

    return SpawnPlan(
        strategy=ResumeStrategy.RESUME,
        session_id=state.session_id,
        prompt=CONTINUATION_PROMPT,
        extra_args=args,
    )
