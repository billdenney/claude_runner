"""Holds the pre-dispatch hook asks for (ADR-0042).

A hook that exits 66 names the input files the task is blocked on; the
dispatcher records each one's :class:`~queue.schema.InputFingerprint` in an
input hold, and the selector skips the task, without running the hook or
taking a slot, until :func:`input_change` sees one of them appear, change or
disappear. A hook that exits 79 says the task is not needed; the review hold
it gets is never released by the runner, only by ``queue release``.

Both are ``deferred`` states with a :class:`~queue.schema.TaskHold` and a
``deferred_reason`` under :data:`INPUT_HOLD_PREFIX` or
:data:`REVIEW_HOLD_PREFIX`, so they show wherever a deferred task's reason
does, and the selector's other gates, which recognise their own prefixes
only, leave them alone.

The per-tick check costs one ``stat`` per named file. The contents are
hashed only when a stat differs from the recorded one, so that a file
touched or rewritten with the same bytes keeps the hold.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime
from typing import NamedTuple

from claude_task_runner.queue.schema import InputFingerprint, TaskHold, TaskState

logger = logging.getLogger(__name__)

INPUT_HOLD_PREFIX = "input hold: "
"""Starts the ``deferred_reason`` of a task on an input hold."""

REVIEW_HOLD_PREFIX = "review hold: "
"""Starts the ``deferred_reason`` of a task on a review hold."""

_HASH_CHUNK = 1 << 20
"""Bytes read at a time while hashing a file."""

_NUL_IN_PATH_ERROR = "path contains a NUL byte"
"""The error recorded for an input path that has a NUL byte in it."""


def _sha256(path: str) -> tuple[str | None, str | None]:
    """``(hex digest, None)`` of ``path``'s contents, or ``(None, why)``."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while chunk := fh.read(_HASH_CHUNK):
                digest.update(chunk)
    except OSError as exc:
        return None, exc.strerror or str(exc)
    return digest.hexdigest(), None


def _stat(path: str) -> tuple[os.stat_result | None, str | None]:
    """``(stat, None)``, ``(None, None)`` when ``path`` does not exist, or
    ``(None, why)`` when it cannot be stat'ed for another reason."""
    if "\0" in path:
        # A hand-edited path no file can have: an error for this hold, not one
        # that stops the selector for every task. CPython words the refusal
        # differently by version ("embedded null byte", "stat: embedded null
        # character in path") and the recorded error is compared with the next
        # check's, so the message is fixed here, before the stat.
        return None, _NUL_IN_PATH_ERROR
    try:
        return os.stat(path), None
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except OSError as exc:
        return None, exc.strerror or str(exc)
    except ValueError as exc:
        # Nothing else is known to make a stat refuse a str, but an error here
        # must stay one hold's error.
        return None, str(exc)


CTIME_SLACK_NS = 1_000_000_000
"""How far before the hook started a file's ctime may be and still count as
a change the hook may not have seen (:func:`fingerprint`). Linux stamps a
ctime from a coarse clock that can trail the time a process reads by a
clock tick, and a network filesystem stamps it from its server's clock; a
second covers both. Too wide costs one extra hook run, never a hold."""


def _stat_key(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def fingerprint(path: str, *, changed_since_ns: int | None = None) -> InputFingerprint:
    """``path`` as it is now: absent, or its size, time and contents' hash.

    A file that exists but cannot be read is recorded without a hash and
    with the error, so a later change of its size or time still releases
    the hold. A stat that fails for a reason other than a missing file is
    recorded as not existing, with the error.

    ``changed_since_ns`` is when the hook that named the file started (wall
    clock, ns). The hook judged the file before this runs, so a file that
    changed since may be one it never saw, which a hold recorded now would
    keep waiting on forever. Such a file is recorded with
    ``changed_while_hook_ran``, and the next check releases the hold: its
    ctime, which the kernel sets on every write, rename or ``touch`` and no
    caller can set back, is at or after that time (less
    :data:`CTIME_SLACK_NS`), or its stat moved while it was hashed.
    """
    st, error = _stat(path)
    if st is None:
        return InputFingerprint(path=path, exists=False, error=error)
    sha, read_error = _sha256(path)
    if read_error is not None:
        logger.warning(
            "input hold: cannot read %s (%s); a change of its size or time alone releases it",
            path,
            read_error,
        )
    unsettled = False
    if changed_since_ns is not None:
        after, _error = _stat(path)
        unsettled = (
            st.st_ctime_ns >= changed_since_ns - CTIME_SLACK_NS
            or after is None
            or _stat_key(after) != _stat_key(st)
        )
    return InputFingerprint(
        path=path,
        exists=True,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        sha256=sha,
        error=read_error,
        changed_while_hook_ran=unsettled,
    )


class InputChange(NamedTuple):
    """What :func:`input_change` found."""

    changed: list[str]
    """Each recorded file that appeared, changed or disappeared, said in
    words (``"/q/a.pdf appeared"``); empty while the hold stands."""
    refreshed: TaskHold | None
    """The hold with the new size and time of each file whose stat moved
    but whose contents did not, so the next check need not hash it again;
    ``None`` when no stat moved, or when ``changed`` is not empty."""


def _same_stat(recorded: InputFingerprint, st: os.stat_result | None, error: str | None) -> bool:
    if st is None:
        return not recorded.exists and recorded.error == error
    return recorded.exists and recorded.size == st.st_size and recorded.mtime_ns == st.st_mtime_ns


def input_change(hold: TaskHold) -> InputChange:
    """Whether any file ``hold`` recorded has appeared, changed or disappeared.

    A stat for each file; for one whose size or modification time moved, a
    hash of its contents, and only a different hash counts as a change. A
    file whose contents cannot be read now, or could not be when the hold
    was recorded, counts as changed once its stat moves, since nothing else
    can tell.
    """
    changed: list[str] = []
    refreshed: list[InputFingerprint] = []
    moved = False
    for recorded in hold.inputs:
        if recorded.changed_while_hook_ran:
            changed.append(f"{recorded.path} changed while the hook ran")
            continue
        st, error = _stat(recorded.path)
        if _same_stat(recorded, st, error):
            refreshed.append(recorded)
            continue
        if st is None:
            changed.append(
                f"{recorded.path} disappeared" if recorded.exists else f"{recorded.path} changed"
            )
            continue
        if not recorded.exists:
            changed.append(f"{recorded.path} appeared")
            continue
        now = fingerprint(recorded.path)
        if now.sha256 is None or recorded.sha256 is None or now.sha256 != recorded.sha256:
            changed.append(f"{recorded.path} changed")
            continue
        moved = True
        refreshed.append(now)
    if changed:
        return InputChange(changed, None)
    if moved:
        return InputChange([], hold.model_copy(update={"inputs": refreshed}))
    return InputChange([], None)


def input_hold(
    paths: tuple[str, ...],
    stderr: str,
    since: datetime,
    *,
    hook_started_ns: int | None = None,
) -> TaskHold:
    """The input hold for a hook that named ``paths``, each fingerprinted now.
    ``hook_started_ns`` is when the hook started (wall clock, ns), to mark a
    file that changed while it ran (:func:`fingerprint`)."""
    return TaskHold(
        kind="input",
        since=since,
        reason=stderr.strip(),
        inputs=[fingerprint(p, changed_since_ns=hook_started_ns) for p in paths],
    )


def review_hold(reason: str, since: datetime) -> TaskHold:
    """The review hold for a hook that said the task is not needed."""
    return TaskHold(kind="review", since=since, reason=reason)


def input_hold_reason(hold: TaskHold) -> str:
    """The ``deferred_reason`` for an input hold: the files, then the hook's words."""
    names = ", ".join(f.path for f in hold.inputs)
    tail = f": {hold.reason}" if hold.reason else ""
    return f"{INPUT_HOLD_PREFIX}waiting for a change to {names}{tail}"


def review_hold_reason(hold: TaskHold, task_id: str) -> str:
    """The ``deferred_reason`` for a review hold: the hook's reason and how to release it."""
    return (
        f"{REVIEW_HOLD_PREFIX}{hold.reason} (the pre-dispatch hook says the task is not "
        f"needed; review it, then remove the task or run "
        f"`claude-task-runner queue release {task_id}`)"
    )


def is_held(state: TaskState | None) -> bool:
    """True iff ``state`` is ``deferred`` on a hold the hook asked for."""
    return state is not None and state.status == "deferred" and state.hold is not None


def released(state: TaskState) -> TaskState:
    """``state`` with its hold cleared and the task ``pending`` again.

    The turn-back marks stay: a released task still sorts after the tasks
    the hook has not turned back (ADR-0042).
    """
    return state.model_copy(
        update={
            "status": "pending",
            "hold": None,
            "deferred_reason": None,
            "next_eligible_at": None,
        }
    )
