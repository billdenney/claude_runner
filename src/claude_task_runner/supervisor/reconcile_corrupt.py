"""Corrupt-state-file quarantine (ADR-0028).

A ``TaskState`` YAML can be left **unparseable** on disk — truncated or
garbled by a crash / power-loss that interrupts a write, or by any
non-atomic write path (the current serializer is atomic via
``write_state_atomic``, but historical files and external corruption
both exist). Every recovery sweep — :mod:`supervisor.reconcile_silent`,
:mod:`supervisor.adoption`, :func:`supervisor.reconcile.reconcile_orphans`
— and the orchestrator's own load loop *silently skip* such a file
(``logger.warning("skipping unparseable state file ...")`` then
``continue``). The result is a **corrupt-state zombie**: the task is
never reconciled, never re-dispatched, never finished, and its slot/id
is wedged. ``doctor``'s ``state_yamls`` check flags them, but nothing
recovers them at runtime.

This module is the missing layer. It scans the state dir, and for each
file that fails to parse it keeps a copy in ``state/.corrupt/`` and then
replaces the file with the state the task is left with (below), or removes
it. The replacement is written, atomically, before the corrupt file is
retired, so a failure on the way leaves the file for the next scan instead
of a task that reads as pending with its worker still running. Because
:func:`queue.store.list_state_files` globs the state dir
*non-recursively*, the copy is not seen by any sweep.

With its state file gone, the task reverts to the **no-state == pending**
baseline (the orchestrator's ``_DISPATCHABLE_STATUSES`` includes
``pending``) and re-dispatches normally — EXCEPT when a terminal
``completed`` status can be salvaged from the readable head of the
corrupt file, in which case a minimal valid state preserving
``completed`` is written so finished work is not redone. (Only
``completed`` is salvaged: re-dispatching a ``failed`` /
``failed_circuit_breaker`` / parked task is harmless or desirable, but
re-running a finished extraction wastes a full task.)

The other exception is a task whose worker still runs: reverting it to
pending would dispatch a second worker into the same worktree. The
worker's ``pid``, ``log_path``, ``last_started_at`` and attempt number
are read from the head too, and when they name a running worker
(:func:`runner.dispatcher.live_worker_record`, which also finds a worker
writing the task's stream log), a state parked ``possibly_hung`` with
that worker on record is written instead
(:func:`runner.dispatcher.park_live_worker`).

A file whose worker could not be looked for, or whose live worker's state could not be
written, is **not** retired: it is kept, uncopied, logged at ERROR and dealt with on the
next scan, since removing it would read as pending with that worker running.
"""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import (
    QueueIOError,
    list_state_files,
    load_state,
    remove_state_lock,
    state_dir,
    try_state_write_lock,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.supervisor.leases import lease_on_record

logger = logging.getLogger(__name__)

#: stop_reason stamped on a state we rebuild after quarantining its
#: corrupt predecessor (only happens for the ``completed`` salvage path).
CORRUPT_STOP_REASON = "corrupt_state_quarantined"

#: subdirectory of the state dir where corrupt files are parked for
#: forensics. Leading dot keeps it clear of the ``*.yaml`` glob in
#: :func:`queue.store.list_state_files`.
CORRUPT_DIRNAME = ".corrupt"

#: only this terminal status is preserved across quarantine; every other
#: value (or an unsalvageable head) reverts the task to pending.
_SALVAGE_STATUSES = frozenset({"completed"})

#: ``status:`` sits in the first handful of lines of a TaskState YAML.
_STATUS_RE = re.compile(r"^status:\s*([A-Za-z_]+)\s*$")
_HEAD_LINES = 25


@dataclass(frozen=True)
class CorruptQuarantineResult:
    """One quarantined corrupt state file."""

    task_id: str
    quarantined_path: str
    #: status kept in a rebuilt state: ``completed``, or ``possibly_hung``
    #: for a task whose worker still runs; else ``None`` (the task was
    #: reverted to pending and will re-dispatch).
    preserved_status: str | None


def _salvage_status(raw: str) -> str | None:
    """Best-effort read of the ``status:`` line from a corrupt file's
    head. The corruption we see in the wild (a stale multi-line-string
    fragment wedged after a shorter rewrite) leaves the top-level scalar
    fields intact, so the real status is recoverable even when the file
    as a whole won't parse."""
    for line in raw.splitlines()[:_HEAD_LINES]:
        m = _STATUS_RE.match(line)
        if m is not None:
            return m.group(1)
    return None


_WORKER_FIELDS = frozenset({"pid", "log_path", "last_started_at", "attempts", "backend"})
"""Top-level fields read from a corrupt file's head to find a worker that
may still run, and to read its stream: ``backend`` names the backend whose
parser reads the worker's log (ADR-0045), which a parked state must keep."""


def _salvage_worker(raw: str) -> dict[str, object]:
    """The worker fields (:data:`_WORKER_FIELDS`) readable from the corrupt
    file's head, each parsed as a one-line YAML mapping and kept only if
    :class:`TaskState` accepts it, so one unreadable line (a bad timestamp,
    say) costs that field and not the rest."""
    found: dict[str, object] = {}
    for line in raw.splitlines()[:_HEAD_LINES]:
        name, sep, _rest = line.partition(":")
        if not sep or name not in _WORKER_FIELDS:
            continue
        try:
            parsed = yaml.safe_load(line)
        except (yaml.YAMLError, ValueError):
            continue
        if not isinstance(parsed, dict) or parsed.get(name) is None:
            continue
        try:
            TaskState.model_validate({"task_id": "salvage", name: parsed[name]})
        except ValueError:
            continue
        found.setdefault(name, parsed[name])  # the first, as _salvage_status keeps
    return found


def salvage_backend(state_path: Path) -> str | None:
    """The ``backend:`` readable from the head of the unparseable state file at
    ``state_path``, or ``None`` (none recorded, an unreadable line, no file).

    A state rebuilt for a task whose own file does not parse starts from this, so a
    worker of a backend other than ``claude`` that is still running is parked with
    its backend and read with that backend's parser, not ``claude``'s.
    """
    try:
        raw = state_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = _salvage_worker(raw).get("backend")
    return found if isinstance(found, str) else None


STUCK_LOG_REPEAT = timedelta(hours=1)
"""How long a file that cannot be dealt with is logged once and then left quiet, when the
reason has not changed."""

_STUCK_LOGGED: dict[str, tuple[tuple[str, str, int | None], datetime]] = {}
"""The state file's path -> what was last logged for it (the kind of reason, the exception's type
and its errno) and when. A file kept for the next scan is looked at again every tick: it is logged
at ERROR when it first happens, when that changes, and once per :data:`STUCK_LOG_REPEAT` after
that. The text of the exception is in the line but not in the key, since a message that carries a
pid or a counter would be new every time and the throttle would never hold."""


def _log_stuck(path: Path, kind: str, exc: BaseException, message: str, when: datetime) -> None:
    """Log ``message`` (why ``path`` is kept) at ERROR unless this kind of failure was logged for
    the file within :data:`STUCK_LOG_REPEAT`. A clock that stepped back (``when`` earlier than
    the last line) makes the line due, so the log is not muted until time catches up."""
    key = str(path)
    signature = (kind, type(exc).__name__, exc.errno if isinstance(exc, OSError) else None)
    kept = _STUCK_LOGGED.get(key)
    if (
        kept is not None
        and kept[0] == signature
        and timedelta(0) <= when - kept[1] < STUCK_LOG_REPEAT
    ):
        return
    _STUCK_LOGGED[key] = (signature, when)
    logger.error("%s", message)


def _live_worker_state(queue_dir: Path, task_id: str, raw: str) -> TaskState | None:
    """A state parked with the task's still-running worker on record, or
    ``None`` when no worker of the task runs."""
    candidate = TaskState.model_validate(
        {"task_id": task_id, "status": "running", **_salvage_worker(raw)}
    )
    live = dispatcher_mod.live_worker_record(candidate, queue_dir)
    if live is None:
        return None
    return dispatcher_mod.park_live_worker(live, why="and its state file was unreadable")


def quarantine_corrupt_state_files(
    queue_dir: Path,
    *,
    now: datetime | None = None,
) -> list[CorruptQuarantineResult]:
    """Detect and quarantine unparseable ``TaskState`` YAMLs.

    Returns one :class:`CorruptQuarantineResult` per quarantined file
    (empty when the state dir is clean). Safe to call repeatedly: a
    parseable file is left untouched, and a quarantined file is gone from
    the next scan. Never raises on a single bad file.

    A copy of the corrupt file is kept in the quarantine dir, and the file is replaced by
    a rebuilt state (a live worker's, or a finished task's) or removed, so the task reads as
    pending. **A file is left where it is, uncopied and looked at again on the next scan,
    when what it holds cannot be dealt with:** the look for its worker failed (it may be
    running), a worker was found and its state could not be written (the task would read
    as pending with that worker running), the copy failed, the file could not be removed, or
    its lock (:func:`queue.store.state_write_lock`) could not be had or it could not be read
    under it. A file found unparseable is
    read again under that lock, and dealt with under it, so a state another writer put in its
    place meanwhile is left alone.
    Each is logged at ERROR, and one stuck file does not stop the sweep. A file that stays
    stuck is logged when it first happens, when the kind of failure changes (the step that
    failed, the exception's type or its errno), and once an hour after that
    (:data:`STUCK_LOG_REPEAT`), not on every scan.
    """
    when = now or datetime.now(UTC)
    stamp = when.strftime("%Y%m%dT%H%M%SZ")
    stuck: set[str] = set()
    sdir = state_dir(queue_dir)
    corrupt_dir = sdir / CORRUPT_DIRNAME
    results: list[CorruptQuarantineResult] = []

    for sp in list_state_files(queue_dir):
        try:
            load_state(sp)
            continue  # parseable — healthy, leave it alone
        except QueueIOError as exc:
            # Transient read error (file vanished mid-walk, permissions).
            # NOT corruption — leave it for the next tick.
            logger.debug("corrupt-state scan: transient read error on %s: %s", sp, exc)
            continue
        except Exception as exc:  # QueueSchemaError + any other parse failure
            corruption = exc

        with try_state_write_lock(sp) as lock_exc:
            if lock_exc is not None:
                stuck.add(str(sp))
                _log_stuck(
                    sp,
                    "lock",
                    lock_exc,
                    f"corrupt-state quarantine: could not lock {sp} ({lock_exc}); the file is "
                    "kept and looked at again on the next scan",
                    when,
                )
                continue
            try:
                load_state(sp)
                continue  # another writer replaced it since it was read
            except QueueIOError as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    continue  # gone since it was read
                # Found unparseable, then unreadable under the lock (permissions, I/O):
                # what it holds cannot be looked at, so it stays for the next scan.
                stuck.add(str(sp))
                _log_stuck(
                    sp,
                    "read",
                    exc.__cause__ if isinstance(exc.__cause__, OSError) else exc,
                    f"corrupt-state quarantine: could not read {sp} again ({exc}); the file is "
                    "kept and looked at again on the next scan",
                    when,
                )
                continue
            except Exception as exc:
                corruption = exc

            task_id = sp.stem
            try:
                raw = sp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw = ""
            salvaged = _salvage_status(raw)

            if lease_on_record(queue_dir, task_id):
                # An agent may still run the task's worker on that lease; rebuilt as
                # pending, the task would be dispatched again beside it.
                stuck.add(str(sp))
                _log_stuck(
                    sp,
                    "lease",
                    RuntimeError("a lease of the task is on record"),
                    f"corrupt-state quarantine: {task_id} has a lease on record, so an agent "
                    "may still run its worker; the file is kept and looked at again on the "
                    "next scan (settle the lease, then fix or move the state file)",
                    when,
                )
                continue

            # What the task is left with is worked out before the corrupt file is touched, and
            # written before it is retired: a failure on the way leaves the file for the next scan
            # instead of a task that reads as pending with a worker still running.
            parked: TaskState | None = None
            try:
                parked = _live_worker_state(queue_dir, task_id, raw)
            except Exception as exc:
                stuck.add(str(sp))
                _log_stuck(
                    sp,
                    "look",
                    exc,
                    f"corrupt-state quarantine: could not look for {task_id}'s worker ({exc}); the "
                    "file is kept and looked at again on the next scan",
                    when,
                )
                continue
            rebuilt: TaskState | None = None
            if parked is not None:
                rebuilt = parked
            elif salvaged in _SALVAGE_STATUSES:
                # A minimal valid state so a finished task is not redone. Run history /
                # session_id can't be trusted from a corrupt file, so they are dropped.
                rebuilt = TaskState(
                    task_id=task_id,
                    status="completed",
                    stop_reason=CORRUPT_STOP_REASON,
                )

            # The corrupt copy is kept in the quarantine dir first (a unique suffix avoids
            # clobbering an earlier one).
            try:
                corrupt_dir.mkdir(parents=True, exist_ok=True)
                dest = corrupt_dir / f"{task_id}.{stamp}.yaml"
                n = 1
                while dest.exists():
                    dest = corrupt_dir / f"{task_id}.{stamp}.{n}.yaml"
                    n += 1
                shutil.copy2(sp, dest)
            except OSError as exc:
                stuck.add(str(sp))
                _log_stuck(
                    sp,
                    "copy",
                    exc,
                    f"corrupt-state quarantine: FAILED to copy {sp} ({exc}); leaving in place",
                    when,
                )
                continue

            preserved: str | None = None
            if rebuilt is not None:
                try:
                    write_state_atomic(rebuilt, sp)  # replaces the corrupt file in one step
                    preserved = rebuilt.status
                except Exception as exc:
                    if parked is not None:
                        # A worker is running and its state cannot be recorded: removing the file
                        # would put the task back to pending with the worker still running.
                        stuck.add(str(sp))
                        _log_stuck(
                            sp,
                            "write",
                            exc,
                            f"corrupt-state quarantine: could not write {task_id}'s rebuilt state "
                            f"({exc}) although its worker pid={parked.pid} runs; the file is kept "
                            "and looked at again on the next scan",
                            when,
                        )
                        with contextlib.suppress(OSError):
                            dest.unlink()  # a copy per scan would pile up
                        continue
                    logger.error(
                        "corrupt-state quarantine: could not write %s's rebuilt state (%s); "
                        "task reverts to pending",
                        task_id,
                        exc,
                    )
            if preserved is None:
                try:
                    sp.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    stuck.add(str(sp))
                    _log_stuck(
                        sp,
                        "remove",
                        exc,
                        f"corrupt-state quarantine: copied {sp} to {dest} but could not remove it "
                        f"({exc}); it will be found again",
                        when,
                    )
                    continue
                # Its lock goes with it, while it is held (store.remove_state_lock); one
                # left behind is removed by the next start's orphan-lock sweep.
                try:
                    remove_state_lock(sp)
                except OSError as exc:
                    logger.warning(
                        "corrupt-state quarantine: could not remove the lock file of %s (%s); "
                        "the next start removes it",
                        sp,
                        exc,
                    )

            logger.warning(
                "corrupt-state quarantine: %s was unparseable (%s); moved to %s; %s",
                task_id,
                corruption,
                dest,
                (
                    f"rebuilt minimal status={preserved}"
                    + (f" (worker pid={parked.pid} still runs)" if parked is not None else "")
                    if preserved
                    else "task reverts to pending and will re-dispatch"
                ),
            )
            results.append(
                CorruptQuarantineResult(
                    task_id=task_id,
                    quarantined_path=str(dest),
                    preserved_status=preserved,
                )
            )

    # A file that is no longer stuck (dealt with, or gone) is forgotten, so a later failure of
    # the same file is logged as the first.
    for key in [k for k in _STUCK_LOGGED if Path(k).parent == sdir and k not in stuck]:
        del _STUCK_LOGGED[key]
    return results
