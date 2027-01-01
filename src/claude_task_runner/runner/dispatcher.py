"""Dispatch a task as a ``claude`` subprocess and stream its output.

This is the top of the runner stack. It composes:

* :mod:`runner.session` to decide RESUME vs. FRESH spawn strategy.
* :mod:`runner.stream` to parse the NDJSON event stream.
* :mod:`runner.caps` to enforce per-task token/duration ceilings.
* :mod:`runner.heartbeat` to surface silent / hung subprocesses.
* :mod:`runner.hooks` to run pre/post-dispatch shell commands.
* :mod:`queue.store` to persist :class:`TaskState` updates atomically.

Subprocess lifecycle:

1. ``run_pre_dispatch`` — a non-zero exit spawns no worker: exit 1 parks the
   task ``deferred`` with a back-off cooldown, 66 and 79 park it on an input
   or review hold, anything else is a failed run
   (:func:`runner.hooks.classify_pre_dispatch`, ADR-0042).
2. Build argv through the account's backend (:meth:`backends.base.Backend.build_argv`,
   from the :class:`SpawnPlan`).
3. ``Popen`` with ``stdout=PIPE``, line-buffered text mode, and
   ``start_new_session=True`` so a cap-kill can signal the whole
   process group. The pid is then persisted to state for the
   silent-orphan reaper, and a background :class:`_DispatcherAliveMonitor`
   ticks ``dispatcher_alive_at`` independently of event arrival.
4. Each line is parsed by :func:`parse_lines`, which updates the
   :class:`StreamSummary` (cumulative usage, session id, final result)
   as a side effect; every event also refreshes the in-memory
   last-heartbeat time.
5. After every event, evaluate :func:`runner.caps.evaluate_caps` and
   :func:`runner.heartbeat.evaluate`; ``_terminate`` (SIGTERM→SIGKILL
   on the group) fires on cap breach or kill-level silence. The
   heartbeat is also written back to state, rate-limited to one write
   per ``heartbeat_persist_interval_s``.
6. On EOF, drain the remainder (stats-only re-parse), then build a
   :class:`RunRecord` from the final ResultEvent.
7. ``_finalize_state`` classifies completed/failed, applies the
   circuit-breaker and the ADR-0020 output-evidence gate, and persists.
8. ``run_post_dispatch`` (warning on failure, never task-failing).

The function is **synchronous and blocking** — one subprocess at a
time. The supervisor calls :func:`dispatch` in a thread (or
ProcessPoolExecutor) when ``target_concurrency > 1``.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import logging
import os
import re
import select
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, TypeVar

from claude_task_runner import process_signals
from claude_task_runner.atomic_file import write_atomic
from claude_task_runner.backends.base import (
    Backend,
    BackendUnavailable,
    ModelResolution,
    SpawnRequest,
)
from claude_task_runner.clock import Clock, utc_from_timestamp
from claude_task_runner.clock import boot_id as clock_boot_id
from claude_task_runner.config.linux_user import (
    SECRET_NAMES,
    SudoUnavailable,
    needs_sudo,
    sudo_command,
    sudo_problem,
)
from claude_task_runner.config.linux_user import current_username as _resolve_self_user
from claude_task_runner.config.paths import ConfigDirError, TaskPathError, user_home
from claude_task_runner.config.schema import (
    DEFAULT_DEFERRAL_MAX_COOLDOWN_S,
    DispatchSettings,
    FailureClassifierSettings,
    HookSettings,
    Settings,
    TaskCapsSettings,
)
from claude_task_runner.file_mtime import file_mtime_utc
from claude_task_runner.once import first_time
from claude_task_runner.queue.schema import (
    DEFAULT_MODEL,
    ProviderRefusal,
    RunRecord,
    Task,
    TaskState,
    TokenUsage,
)
from claude_task_runner.queue.sidecar import list_open_sidecars
from claude_task_runner.queue.store import (
    QueueIOError,
    load_state,
    recheck_state,
    state_path_for,
    try_state_write_lock,
    write_state_atomic,
)
from claude_task_runner.runner import add_dirs as add_dirs_mod
from claude_task_runner.runner import caps as caps_mod
from claude_task_runner.runner import heartbeat as hb_mod
from claude_task_runner.runner import holds as holds_mod
from claude_task_runner.runner import hooks as hooks_mod
from claude_task_runner.runner import retry as retry_mod
from claude_task_runner.runner import terminal_gate as terminal_gate_mod
from claude_task_runner.runner.git_as import WorkspaceGitError, run_git
from claude_task_runner.runner.session import (
    ResumeStrategy,
    SpawnPlan,
)
from claude_task_runner.runner.spawn_gate import SpawnGate, StopRequested
from claude_task_runner.runner.stream import (
    StreamSummary,
    parse_lines,
)
from claude_task_runner.runner.worker_tmpdir import (
    create_worker_tmpdir,
    remove_worker_tmpdir,
    tmpdir_env,
    worker_tmpdir_path,
)
from claude_task_runner.runner.workspace import attempt_workspace
from claude_task_runner.supervisor import account_pause as account_pause_mod

if TYPE_CHECKING:
    from claude_task_runner.backends.routing import Serving

ParseLines = Callable[..., Iterator[Any]]
"""``Backend.parse_lines``: ``(lines, *, summary) -> events``."""

logger = logging.getLogger(__name__)

# After this many heartbeat-persist failures within a single dispatch
# loop, escalate the per-failure log from WARNING to ERROR. One stray
# failure is a transient hiccup (a momentarily-busy disk); a run of them
# points at a real, sustained problem (disk full, read-only filesystem)
# the operator needs to see at ERROR level.
_HEARTBEAT_PERSIST_FAIL_ESCALATE_AFTER = 5


class DispatchError(RuntimeError):
    """Dispatcher could not produce a usable RunRecord."""


class StartRefused(DispatchError):
    """The attempt was not started, and nothing was written: the task's state
    changed on disk after the dispatch read it, its lock could not be had, or
    it could not be read again (:func:`_write_start_state`). The supervisor
    looks at the task again on a later tick, and re-files a forced request
    (:func:`runner.orchestrator._dispatch_one_safely`); ``queue
    force-dispatch`` run with no supervisor reports it and changes nothing."""


WORKSPACE_GIT_STOP_REASON = "workspace_git_failed"
"""The ``stop_reason`` of a run whose workspace could not be inspected afterwards
(:class:`WorkspaceGitError`)."""

PROVIDER_REFUSED_STOP_REASON = "provider_refused"
"""The ``stop_reason`` of a run its provider refused (ADR-0045, update of 2026-12-18): the
backend's stream named a refusal of the prompt (``ResultEvent.provider_refusal``). The
task goes back to ``pending`` with no session and the refusal recorded
(``TaskState.provider_refusals``), so routing gives it to another backend, pool or model;
the run does not count toward the circuit breaker."""

LEASE_ENDED_STOP_REASON = "lease_ended"
"""The ``stop_reason`` of a run whose worker an agent ran (ADR-0048) and which has no
result of the worker's own: its lease ended first (given back or expired), or the agent
stopped the worker (at its deadline, or for a stale lease). ``error`` says which."""


@dataclass(frozen=True)
class DispatchOutcome:
    """Result of one ``dispatch()`` invocation.

    Attributes
    ----------
    run_record
        The :class:`RunRecord` to append to the task's state.
    new_state
        The updated :class:`TaskState`. Already persisted by ``dispatch``;
        returned so the supervisor can react in-memory.
    summary
        Aggregated stream-json totals (session id, cumulative usage,
        final result event).
    """

    run_record: RunRecord
    new_state: TaskState
    summary: StreamSummary


def _read_lines(stream: Iterable[str | None]) -> Iterable[str | None]:
    """Trivial pass-through; isolated for monkey-patching in tests.

    A ``for`` loop, not ``yield from``: closing this generator, as a raise
    in the dispatch loop's body does, would otherwise close ``stream`` too,
    and a stream closed under its reader loses the lines it had read ahead.
    """
    for line in stream:  # noqa: UP028 - yield from would close stream with this generator
        yield line


_CAP_TICK_S = 10.0
"""Longest a line source waits for a line before it yields a tick (``None``),
on which the dispatch loop checks the caps only the clock can trip
(ADR-0037). Module-level so tests can shorten it."""


class _PipeLines:
    """A worker's stdout pipe as lines, with a tick when none comes for ``tick_s``.

    Iterating yields each line with its newline, at end of file a last line
    without one, and ``None`` after ``tick_s`` with no line. It reads the
    descriptor itself and decodes each line as UTF-8 with replacement
    characters, as the file tailer does. What it has read and not yielded
    stays here, for :meth:`unread`; ``process.stdout``'s own buffer, which
    nothing reads, stays empty.
    """

    def __init__(self, stream: IO[str], *, tick_s: float | None) -> None:
        self._stream = stream
        self._tick_s = tick_s
        self._pending: deque[str] = deque()
        self._partial = b""
        self._eof = False

    def __iter__(self) -> Iterator[str | None]:
        fd = self._stream.fileno()
        while True:
            while self._pending:
                yield self._pending.popleft()
            if self._eof:
                return
            ready, _, _ = select.select([fd], [], [], self._tick_s)
            if not ready:
                yield None
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                self._eof = True
                if self._partial:
                    self._pending.append(self._partial.decode("utf-8", errors="replace"))
                    self._partial = b""
                continue
            *complete, self._partial = (self._partial + chunk).split(b"\n")
            self._pending.extend(line.decode("utf-8", errors="replace") + "\n" for line in complete)

    def unread(self) -> str:
        """What it has read and not yielded, which it then forgets."""
        rest = "".join(self._pending) + self._partial.decode("utf-8", errors="replace")
        self._pending.clear()
        self._partial = b""
        return rest


# Poll cadence for the file tailer's no-data wait. Small enough that a
# worker exit is noticed promptly, large enough not to busy-spin a core
# while a quiet agent thinks. Module-level so tests can monkeypatch it
# to drive the loop deterministically without real sleeps.
_TAIL_POLL_INTERVAL_S = 0.1


def tail_lines(
    path: Path,
    *,
    alive: Callable[[], bool],
    poll_interval_s: float = _TAIL_POLL_INTERVAL_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    read_fn: Callable[[Path, int], tuple[str, int]] | None = None,
    tick_s: float | None = None,
    start_offset: int = 0,
) -> Iterator[str | None]:
    r"""Tail ``path`` line-by-line until the producer is gone.

    Yields only **complete, newline-terminated** lines (the trailing
    ``\n`` is included, matching what iterating ``process.stdout`` would
    produce so :func:`_read_lines` and this tailer are interchangeable
    inputs to :func:`_dispatch_loop`). A partial trailing line — bytes
    written without a terminating newline yet — is buffered and only
    emitted once its newline arrives.

    The ``alive`` predicate is the producer's liveness signal: the owned
    path passes ``lambda: process.poll() is None``; the adopted path
    passes ``lambda: <pid still alive>``. While ``alive()`` is True and
    no new data is available, the tailer sleeps ``poll_interval_s`` and
    retries (no busy-spin). Once ``alive()`` returns False the tailer
    does **one** final read of whatever has been flushed since the last
    poll, emits any remaining complete lines, and stops — so it never
    hangs after the worker exits but also never drops output written in
    the worker's final moments.

    The file may not exist yet when the tailer starts (the worker's
    ``Popen`` and the first write race the supervisor thread); a missing
    file reads as empty and is polled for, subject to the same
    ``alive()`` exit. Any bytes left un-terminated when the producer
    dies are intentionally **not** emitted — a half-written final line
    is corrupt and parsing it would risk a spurious event.

    The read offset is tracked across polls so each byte is read exactly
    once (the file is re-opened per poll rather than holding a handle for
    the whole — possibly multi-hour — run, so a long adoption never pins
    a file descriptor). ``read_fn`` / ``sleep_fn`` are injection seams
    for unit tests; the defaults read the real file from a byte offset
    and use ``time.sleep``.

    With ``tick_s``, the tailer also yields ``None`` each time it has
    polled that long (counted in ``poll_interval_s`` steps) without a line,
    for the dispatch loop's time caps.

    Reading starts at byte ``start_offset``, the start of a line: the
    caller has taken the lines before it (:func:`_log_backlog`).
    """
    if read_fn is None:
        read_fn = _read_from_offset

    buffer = ""
    offset = start_offset
    idle_s = 0.0

    while True:
        producer_alive = alive()
        try:
            chunk, offset = read_fn(path, offset)
        except OSError as exc:
            # A transient read error (e.g. the file was rotated out from
            # under us) is logged and retried; a persistent one keeps the
            # loop polling until alive() goes False, which then exits.
            logger.warning("tail_lines: read of %s failed (%s); retrying", path, exc)
            chunk = ""

        if chunk:
            buffer += chunk
            while True:
                idx = buffer.find("\n")
                if idx == -1:
                    break
                line = buffer[: idx + 1]
                buffer = buffer[idx + 1 :]
                idle_s = 0.0
                yield line

        if not producer_alive:
            # Producer was already gone before this read; the read above
            # was the final drain. Stop without sleeping so we don't hang.
            return

        if tick_s is not None and idle_s >= tick_s:
            idle_s = 0.0
            yield None
        sleep_fn(poll_interval_s)
        idle_s += poll_interval_s


def _read_from_offset(path: Path, offset: int) -> tuple[str, int]:
    """Read ``path`` from byte ``offset`` to EOF; return ``(text, new_offset)``.

    A missing file (the worker hasn't created it yet) reads as empty with
    the offset unchanged. Errors mode ``replace`` so a momentarily torn
    multi-byte sequence at a flush boundary doesn't raise — the parser
    already tolerates garbage lines (see :func:`runner.stream.parse_line`).
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            handle.seek(offset)
            chunk = handle.read()
            return chunk, handle.tell()
    except FileNotFoundError:
        return "", offset


# Bytes of the stderr file retained for the RunRecord error tail —
# matches the pipe-path's historical ``stderr[-500:]`` slice.
_STDERR_TAIL_BYTES = 500


def task_logs_dir(queue_dir: Path, task_id: str) -> Path:
    """``<queue>/.claude_task_runner/logs/<task_id>``, where a task's
    attempts write their stream logs (ADR-0025). Not created here."""
    return queue_dir / ".claude_task_runner" / "logs" / task_id


def _attempt_log_paths(queue_dir: Path, task_id: str, attempt: int) -> tuple[Path, Path]:
    """Return ``(stdout_log, stderr_log)`` for one file-backed attempt.

    Layout (ADR-0025): ``<queue>/.claude_task_runner/logs/<task_id>/
    attempt-<attempt>.stream.jsonl`` for stdout (the parsed NDJSON
    stream) and ``attempt-<attempt>.stderr`` beside it. The per-task
    directory is created if missing. ``attempt`` is the 1-based attempt
    number already stored on ``TaskState.attempts`` for this run.
    """
    logs_dir = task_logs_dir(queue_dir, task_id)
    logs_dir.mkdir(parents=True, exist_ok=True)
    stdout_log = logs_dir / f"attempt-{attempt}.stream.jsonl"
    stderr_log = _stderr_path_for_stdout_log(stdout_log)
    return stdout_log, stderr_log


def _stderr_path_for_stdout_log(stdout_log: Path) -> Path:
    """Map ``attempt-N.stream.jsonl`` → its sibling ``attempt-N.stderr``.

    The adopt path only has the stdout ``log_path`` recorded in state;
    this reconstructs the paired stderr file by stripping the
    ``.stream.jsonl`` double-suffix and appending ``.stderr``. Robust to
    the double extension (``Path.with_suffix`` only handles one level).
    """
    name = stdout_log.name
    base = name[: -len(".stream.jsonl")] if name.endswith(".stream.jsonl") else stdout_log.stem
    return stdout_log.with_name(f"{base}.stderr")


def _log_backlog(path: Path) -> tuple[list[bytes], int]:
    """The complete lines ``path`` holds now, and the byte offset just past them.

    An adopted worker's log so far (:func:`adopt_worker`). A last line
    without its newline is left for :func:`tail_lines`, which starts at the
    offset. Lines end at ``\n`` only, as the tailer's do: a JSON string may
    hold a raw U+2028, which ``str.splitlines`` would split at. A log that
    is missing, or cannot be read, has no backlog, and the tailer reads it
    from the start.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return [], 0
    except OSError as exc:
        logger.warning(
            "could not read %s before tailing it (%s); tailing it from the start", path, exc
        )
        return [], 0
    end = data.rfind(b"\n") + 1
    return io.BytesIO(data[:end]).readlines(), end


def _reparse_stdout_file(path: Path, parse: ParseLines = parse_lines) -> StreamSummary:
    """Re-parse the complete stdout log into a fresh :class:`StreamSummary`.

    Used by the file-backed finalize so the summary reflects every event
    the worker wrote, including any final flush the live tailer raced
    past. Parsing from a clean ``StreamSummary`` (rather than mutating
    the loop's) guarantees cumulative usage is counted exactly once.
    A missing / unreadable file yields an empty summary — the finalize
    then classifies it as a crash-without-result (failed), which is the
    correct outcome for a worker that produced no parseable output.
    """
    summary = StreamSummary()
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for _ in parse(handle, summary=summary):
                pass
    except OSError as exc:
        logger.warning("could not re-read stdout log %s for finalize: %s", path, exc)
    return summary


def _read_stderr_tail(path: Path, *, max_bytes: int = _STDERR_TAIL_BYTES) -> str:
    """Return the last ``max_bytes`` of the stderr log as text.

    Mirrors the pipe path's ``stderr[-500:]`` slice. Reads only the tail
    (seeks from the end) so a pathologically large stderr file is never
    slurped whole. A missing / unreadable file yields an empty string.
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            data = handle.read()
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


_T = TypeVar("_T")

RECORD_TICK_LIMIT_S = 1800.0
"""How long after its worker exits a dispatch's monitor keeps ticking while
the dispatch has not recorded the run. Recording takes under a second, but a
host short of memory and CPU can stretch it to minutes, so the limit is far
above that. Past it, the monitor stops and logs a WARNING, so a dispatch that
hangs before its record is parked by the reaper like any silent task rather
than holding the task ``running`` for good."""


class _DispatcherAliveMonitor:
    """Background thread that ticks ``dispatcher_alive_at`` on a fixed cadence.

    The dispatch loop blocks on ``process.stdout`` reads — when the
    subprocess emits no stream-json events, the loop's own heartbeat
    persist callback never fires and ``last_heartbeat_at`` goes stale.
    A monitor thread sidesteps this by writing ``dispatcher_alive_at``
    every ``interval_s`` independently of event arrival, so the
    supervisor's per-tick reaper can tell "agent quiet but dispatcher
    alive" (HEALTHY) from "dispatcher and agent both silent" (suspect
    zombie, fall through to filesystem verification).

    It ticks until the dispatch has written its record of the run
    (:meth:`record_final`), not only while the worker runs: after the
    worker exits, its thread still reads the log and checks the worktree,
    and a reaper that saw no tick then would park a task whose dispatch is
    about to record it (ADR-0037). Once told the worker has exited
    (:meth:`worker_exited`), it ticks for :data:`RECORD_TICK_LIMIT_S` at
    most.

    The thread is a daemon so a supervisor crash doesn't leak it; on
    a normal dispatch return the ``stop()`` call joins with a short
    timeout. A persist failure inside the loop is logged and the
    monitor keeps going — observability is best-effort and must never
    take down the parent dispatch.
    """

    def __init__(
        self,
        *,
        persist_fn: Callable[[datetime], None],
        clock: Clock,
        interval_s: float,
        task_id: str,
    ) -> None:
        self._persist_fn = persist_fn
        self._clock = clock
        self._interval_s = interval_s
        self._task_id = task_id
        self._stop_event = threading.Event()
        # Held across each tick's write and the final write, so no tick
        # lands between the final write and the stop.
        self._write_lock = threading.Lock()
        self._worker_exited_at: datetime | None = None
        self._thread = threading.Thread(
            target=self._run,
            name=f"dispatcher-alive-monitor:{task_id}",
            daemon=True,
        )

    def start(self) -> None:
        """Persist the initial ``dispatcher_alive_at`` write and start the loop.

        The initial write happens on the caller's thread so the YAML
        field is non-None before ``dispatch()`` returns control to the
        loop — otherwise a very-fast subprocess could finalize before
        the monitor thread's first wake-up, leaving the field unset for
        the entire run.
        """
        try:
            self._persist_fn(self._clock.now())
        except Exception as exc:
            logger.warning(
                "task %s: initial dispatcher_alive persist failed (%s); continuing",
                self._task_id,
                exc,
            )
        self._thread.start()

    def stop(self) -> None:
        """Signal the thread to exit and wait briefly for it to join. After a
        :meth:`start` that failed there is no thread to wait for."""
        self._stop_event.set()
        if not self._thread.is_alive():
            return
        # The wait is capped at one interval, so a persist that hangs does
        # not block the dispatch (record_final caps its wait the same way).
        self._thread.join(timeout=self._interval_s + 1.0)

    def worker_exited(self) -> None:
        """Start the :data:`RECORD_TICK_LIMIT_S` the monitor ticks for while
        the dispatch records the run of a worker that has exited. It takes no
        lock, so a tick whose persist hangs does not hold it up; a tick reads
        the field once."""
        if self._worker_exited_at is None:
            self._worker_exited_at = self._clock.now()

    def record_final(self, write: Callable[[], _T]) -> _T:
        """Run ``write``, the dispatch's write of its record of the run, with
        no tick after it, then stop; return what ``write`` returns.

        A tick reads the state and writes it back while it says ``running``,
        so one that read before the final write and wrote after it would put
        the task back to ``running``. Here no tick runs during ``write``, and
        none after it.

        A tick already writing is waited for one interval and a second at
        most, as :meth:`stop` waits: past that its persist is taken to hang,
        a WARNING says so, and ``write`` runs without it rather than leave the
        run unrecorded.
        """
        self._stop_event.set()  # no tick starts from here
        wait_s = self._interval_s + 1.0
        acquired = self._write_lock.acquire(timeout=wait_s)
        try:
            if not acquired:
                logger.warning(
                    "task %s: a dispatcher-alive write has not finished after %.0fs; "
                    "recording the run without waiting for it",
                    self._task_id,
                    wait_s,
                )
            return write()
        finally:
            if acquired:
                self._write_lock.release()
            self.stop()

    def _tick(self) -> bool:
        """Write one tick unless the monitor is stopping, or the run of a
        worker that exited :data:`RECORD_TICK_LIMIT_S` ago is still not
        recorded; whether it wrote."""
        with self._write_lock:
            if self._stop_event.is_set():
                return False
            now = self._clock.now()
            exited_at = self._worker_exited_at
            if exited_at is not None and (now - exited_at).total_seconds() > RECORD_TICK_LIMIT_S:
                self._stop_event.set()
                logger.warning(
                    "task %s: its worker exited at %s and its run is still not recorded "
                    "after %.0fs; the dispatcher-alive tick stops, so the silent-orphan "
                    "reaper can park the task",
                    self._task_id,
                    exited_at.isoformat(),
                    RECORD_TICK_LIMIT_S,
                )
                return False
            try:
                self._persist_fn(now)
            except Exception as exc:
                logger.warning(
                    "task %s: dispatcher_alive persist failed (%s); continuing",
                    self._task_id,
                    exc,
                )
            return True

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval_s) and self._tick():
            pass


def _pid_alive(pid: int) -> bool:
    """True iff ``pid`` is still a live process.

    ``os.kill(pid, 0)`` is the standard liveness probe. ``ESRCH``
    (``ProcessLookupError``) means the pid is genuinely gone → dead.
    ``EPERM`` (``PermissionError``) means the pid exists but is owned by
    another user (a Linux-user dispatch under ``sudo``) → treat as alive;
    we just can't signal it. Any other ``OSError`` is conservatively
    treated as alive so the adopt monitor doesn't finalize a worker
    prematurely on a transient probe failure (ADR-0025).

    A pid no worker can have, 1 or less, this process's own, or above
    :data:`~claude_task_runner.process_signals.PID_T_MAX`, is refused by
    :mod:`claude_task_runner.process_signals` and reported dead: probing
    pid 1 fails with EPERM, which would otherwise read as a live worker
    and lead the reapers to signal its process group, every process the
    user owns, and ``os.kill`` raises ``OverflowError`` above ``PID_T_MAX``.
    """
    try:
        process_signals.kill(pid, 0)
    except process_signals.UnsafeSignalTarget:
        return False
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        # ESRCH ⇒ genuinely gone; anything else ⇒ conservatively alive.
        return exc.errno != errno.ESRCH
    return True


class WorkerProbe(StrEnum):
    """What :func:`probe_worker` found at a recorded worker's pid."""

    ALIVE = "alive"
    """The recorded worker is running, or the host gives no way to tell it
    from another process with its pid (no ``/proc``, or the process is
    hidden from this user), in which case the pid's existence decides."""

    DEAD = "dead"
    """No process has the pid, or only the worker's zombie has it."""

    REUSED = "reused"
    """A live process has the pid but is not the recorded worker: the worker
    exited and the kernel gave its pid to another process. The worker is
    gone, and the pid must not be signalled."""


_PROC_ROOT = Path("/proc")
"""Linux ``/proc``, read by :func:`probe_worker`. Tests point it elsewhere."""

WORKER_START_SLACK_BEFORE_S = 60.0
"""How long before the attempt's ``last_started_at`` its worker's process
start may read and still be its worker. A process cannot start before the
dispatch that spawned it, so this only absorbs the start time's error: the
boot time it is computed from is truncated to the second and moves with
clock steps."""

WORKER_START_SLACK_AFTER_S = 300.0
"""How long after the attempt's ``last_started_at`` its worker's process
start may read and still be its worker. :func:`dispatch` records
``last_started_at`` and starts the worker within a second or two; the rest
absorbs clock steps."""


def probe_worker(
    pid: int,
    *,
    log_path: str | None,
    started_at: datetime | None,
    boot_id: str | None = None,
    start_ticks: int | None = None,
) -> WorkerProbe:
    """Whether the worker recorded as ``pid`` still runs.

    Every pass that acts on a recorded worker asks this, through
    :func:`probe_recorded_worker` where it has the task's state, so they
    agree on whether it runs: the startup exited-worker finalize and
    adoption, an adoption monitor's tail, the silent-orphan reapers,
    ``reconcile_orphans``, the parked-worker pass, the dispatch guards and
    the orchestrator's leak check. :func:`_pid_alive` says only that some
    process has the pid. After a reboot, or once pids wrap, that can be a
    different process, which a reaper would then signal and adoption would
    watch in place of the worker.

    The checks, in order, after :func:`_pid_alive`:

    1. A zombie (``/proc/<pid>/stat`` state ``Z`` or ``X``) is :attr:`~WorkerProbe.DEAD`.
    2. With ``log_path``: the dispatcher hands the worker its attempt's log
       as stdout (ADR-0025), so ``/proc/<pid>/fd/1`` and ``log_path`` are
       the same file (device and inode) for the worker and not for anything
       else. This settles it when both can be read, which needs the worker
       to run as this user.
    3. With ``boot_id`` and ``start_ticks`` (recorded at the spawn): the
       process must be in that boot and have started at exactly that tick.
       This covers a worker under another Linux user (``sudo``, whose fd
       table is unreadable) and a pipe-backed one (no log), and no clock
       step moves either value.
    4. Otherwise, with ``started_at`` (the state's ``last_started_at``),
       for a state recorded without (3): the process must have started in
       the current boot, within :data:`WORKER_START_SLACK_BEFORE_S` before
       and :data:`WORKER_START_SLACK_AFTER_S` after it.

    A check that fails proves :attr:`~WorkerProbe.REUSED`, logged at
    WARNING. When ``/proc/<pid>/stat`` cannot be read (no ``/proc``, or
    ``hidepid`` hides another user's process) only existence is known, and
    the answer is :attr:`~WorkerProbe.ALIVE`.
    """
    if not _pid_alive(pid):
        return WorkerProbe.DEAD
    stat = _read_proc_stat(pid)
    if stat is None:
        return WorkerProbe.ALIVE
    proc_state, proc_ticks = stat
    if proc_state in ("Z", "X"):
        return WorkerProbe.DEAD
    if log_path is not None:
        same_file = _stdout_is(pid, log_path)
        if same_file is not None:
            if same_file:
                return WorkerProbe.ALIVE
            logger.warning(
                "pid %s is not the worker that wrote %s: its stdout is another file, "
                "so the worker exited and its pid now belongs to another process",
                pid,
                log_path,
            )
            return WorkerProbe.REUSED
    mismatch: str | None = None
    current_boot = (
        clock_boot_id(_PROC_ROOT) if boot_id is not None and start_ticks is not None else None
    )
    if current_boot is not None:
        if current_boot != boot_id:
            mismatch = f"the worker started in boot {boot_id}, and this is boot {current_boot}"
        elif proc_ticks != start_ticks:
            mismatch = (
                f"the process started {proc_ticks} ticks after boot, "
                f"the worker {start_ticks} ticks after it"
            )
    elif started_at is not None:
        mismatch = _start_mismatch(proc_ticks, started_at)
    if mismatch is not None:
        logger.warning(
            "pid %s is not the worker of the attempt started at %s (log %s): %s, "
            "so the worker exited and its pid now belongs to another process",
            pid,
            started_at.isoformat() if started_at is not None else None,
            log_path,
            mismatch,
        )
        return WorkerProbe.REUSED
    return WorkerProbe.ALIVE


def probe_recorded_worker(state: TaskState, queue_dir: Path) -> WorkerProbe:
    """:func:`probe_worker` on the worker ``state`` records: its pid, log and
    start time, with the spawn identity from its attempt's identity file
    (:func:`read_worker_identity`). :attr:`~WorkerProbe.DEAD` with no pid."""
    if state.pid is None:
        return WorkerProbe.DEAD
    identity = read_worker_identity(queue_dir, state)
    return probe_worker(
        state.pid,
        log_path=state.log_path,
        started_at=state.last_started_at,
        boot_id=identity[0] if identity is not None else None,
        start_ticks=identity[1] if identity is not None else None,
    )


def worker_identity_path(queue_dir: Path, task_id: str, attempt: int) -> Path:
    """``<task logs>/attempt-<attempt>.worker``: the spawn identity of that
    attempt's worker, beside its stream log."""
    return task_logs_dir(queue_dir, task_id) / f"attempt-{attempt}.worker"


def write_worker_identity(path: Path, pid: int) -> None:
    """Record running process ``pid``'s boot id and start tick at ``path``.

    A small JSON file, written atomically (:func:`atomic_file.write_atomic`). Kept out of
    the state YAML so a runner without this field still reads every state.
    Nothing is written when ``/proc`` cannot say (the probe then falls back
    to the start-time window). ``OSError`` propagates.
    """
    boot_id, start_ticks = _process_identity(pid)
    if boot_id is None or start_ticks is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": pid, "boot_id": boot_id, "start_ticks": start_ticks}
    write_atomic(path, lambda out: json.dump(payload, out))


def read_worker_identity(queue_dir: Path, state: TaskState) -> tuple[str, int] | None:
    """``(boot_id, start_ticks)`` recorded for ``state``'s worker, or ``None``.

    Read from the identity file of the state's current attempt, and used only
    when it names the state's pid: a file for another pid is another
    worker's. ``None`` when the file is missing or unreadable (a worker
    spawned before identity files existed, or where ``/proc`` could not say).
    """
    if state.pid is None:
        return None
    path = worker_identity_path(queue_dir, state.task_id, state.attempts)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("pid") != state.pid:
        return None
    boot_id, start_ticks = data.get("boot_id"), data.get("start_ticks")
    if not isinstance(boot_id, str) or not isinstance(start_ticks, int):
        return None
    return boot_id, start_ticks


LIVE_WORKER_STOP_REASON = "worker_still_running"
"""Stop reason recorded on a task parked ``possibly_hung`` because its
worker still runs with no supervisor thread monitoring it: not adopted at
startup, alive after a reaper's terminate, or found running when its task
was about to be dispatched again. ``possibly_hung`` is never dispatched,
so the task gets no second worker. Each tick, the parked worker holds a
slot of the account it runs on, and once it exits its run is recorded
from its log (``supervisor.adoption.ParkedWorkerTracker``)."""


SILENT_STOP_REASON = "silent_on_restart"
"""``stop_reason`` written on tasks demoted to ``possibly_hung`` by
the startup reaper. Operators can grep journals (and the
``queue states --json`` output) for this string to find restart-
orphaned tasks that need human inspection."""

STEADY_SILENT_STOP_REASON = "silent_steady_state"
"""``stop_reason`` written on tasks the per-tick reaper demotes to
``possibly_hung`` while the supervisor is live. Distinct from
:data:`SILENT_STOP_REASON` so the operator can tell at a glance
whether the orphan came from a supervisor restart (the original
PR #55 case) or from a silent-but-alive subprocess inside a live
supervisor (the 2026-06-12 ``frompeople-680-yu_2017`` case). Both
demote to ``possibly_hung``; only the audit trail differs."""

_SILENT_PARK_STOP_REASONS = frozenset({SILENT_STOP_REASON, STEADY_SILENT_STOP_REASON})


def _same_attempt(current: TaskState, attempt: TaskState) -> bool:
    """Whether ``current`` is of the attempt ``attempt`` is: the same attempt
    number and start."""
    return (
        current.attempts == attempt.attempts and current.last_started_at == attempt.last_started_at
    )


def is_silent_park_of(current: TaskState, attempt: TaskState) -> bool:
    """Whether ``current`` is a reaper's silent park (``silent_on_restart``
    or ``silent_steady_state``) of the attempt ``attempt`` records: the
    same attempt number and start. Such a park says only that the reaper
    saw no sign of life and no worker; the attempt's own record of how
    its worker ended replaces it (ADR-0025). Anything written since, a
    later attempt or an operator's edit, no longer matches."""
    return (
        current.status == "possibly_hung"
        and current.stop_reason in _SILENT_PARK_STOP_REASONS
        and current.last_started_at is not None
        and _same_attempt(current, attempt)
    )


def park_live_worker(state: TaskState, *, why: str) -> TaskState:
    """``state`` parked ``possibly_hung`` because its worker, ``state.pid``,
    still runs. ``why`` completes "worker pid=N is still running ...".

    Keeps ``pid``, ``log_path`` and ``attempts``: they are how the parked
    worker is probed each tick and its run recorded once it exits.
    """
    return state.model_copy(
        update={
            "status": "possibly_hung",
            "stop_reason": LIVE_WORKER_STOP_REASON,
            "error": (
                f"worker pid={state.pid} is still running {why}; parked so the task "
                f"is not dispatched again while it runs"
            ),
        }
    )


def is_parked_live_worker(state: TaskState) -> bool:
    """Whether ``state`` was parked by :func:`park_live_worker` and still
    records the worker's pid."""
    return (
        state.status == "possibly_hung"
        and state.stop_reason == LIVE_WORKER_STOP_REASON
        and state.pid is not None
    )


def live_worker_record(state: TaskState, queue_dir: Path) -> TaskState | None:
    """``state`` with a still-running worker of its task on record, or
    ``None`` when no worker of the task runs.

    The recorded worker, when :func:`probe_recorded_worker` says it runs.
    Otherwise a worker no state records, whose pid was never written (the
    ``UNTRACKED-PID`` case in :func:`dispatch`) or whose state was lost:
    a process whose stdout is one of the task's stream logs
    (:func:`find_live_log_writer`). That one is returned with its pid and
    log, its attempt number from the log's name
    (``attempt-<N>.stream.jsonl``, kept when the state already counts more
    attempts, so a later attempt never reuses an existing log), and its own
    process start time as ``last_started_at``, so it can be parked, probed
    and recorded like any other. Only this user's processes can be found
    that way.
    """
    if probe_recorded_worker(state, queue_dir) is WorkerProbe.ALIVE:
        return state
    found = find_live_log_writer(task_logs_dir(queue_dir, state.task_id))
    if found is None:
        return None
    pid, log_path = found
    update: dict[str, object] = {"pid": pid, "log_path": log_path}
    match = _ATTEMPT_LOG_RE.fullmatch(os.path.basename(log_path))
    if match is not None:
        update["attempts"] = max(state.attempts, int(match.group(1)))
    started = _process_started_at(pid)
    if started is not None:
        update["last_started_at"] = started
    return state.model_copy(update=update)


_ATTEMPT_LOG_RE = re.compile(r"attempt-(\d+)\.stream\.jsonl")
"""A stream log's name: :func:`_attempt_log_paths`."""


def _process_started_at(pid: int) -> datetime | None:
    """When the running process ``pid`` started, from ``/proc``; ``None``
    when ``/proc`` cannot say."""
    stat = _read_proc_stat(pid)
    boot = _boot_time()
    if stat is None or boot is None:
        return None
    return boot + timedelta(seconds=stat[1] / os.sysconf("SC_CLK_TCK"))


def find_live_log_writer(log_dir: Path) -> tuple[int, str] | None:
    """``(pid, log path)`` of a running process whose stdout is a stream log
    in ``log_dir``, or ``None``.

    Walks ``/proc/<pid>/fd/1`` for every process; one this user may not
    read (another user's, under ``sudo``) is skipped. A match is confirmed
    with :func:`probe_worker`, so a zombie does not count.
    """
    if not _PROC_ROOT.is_dir():
        return None
    wanted = os.path.realpath(log_dir)
    try:
        entries = list(os.scandir(_PROC_ROOT))
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            target = os.readlink(os.path.join(entry.path, "fd", "1"))
        except OSError:
            continue
        if not target.endswith(".stream.jsonl"):
            continue
        if os.path.realpath(os.path.dirname(target)) != wanted:
            continue
        pid = int(entry.name)
        if probe_worker(pid, log_path=target, started_at=None) is WorkerProbe.ALIVE:
            return pid, target
    return None


def _process_identity(pid: int) -> tuple[str | None, int | None]:
    """``(boot_id, start_ticks)`` of the running process ``pid``, for
    :func:`probe_worker`; ``(None, None)`` when ``/proc`` cannot say."""
    stat = _read_proc_stat(pid)
    boot_id = clock_boot_id(_PROC_ROOT)
    if stat is None or boot_id is None:
        return None, None
    return boot_id, stat[1]


def _read_proc_stat(pid: int) -> tuple[str, int] | None:
    """``(state, starttime)`` from ``/proc/<pid>/stat``, or ``None`` if unreadable.

    ``starttime`` is clock ticks after boot. The command name (field 2) is
    in parentheses and may itself contain spaces and ``)``, so the fields
    are counted from the last ``)``: state is field 3, starttime field 22.
    """
    try:
        text = (_PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields = text[text.rfind(")") + 1 :].split()
    try:
        return fields[0], int(fields[19])
    except (IndexError, ValueError):
        return None


def _stdout_is(pid: int, log_path: str) -> bool | None:
    """Whether ``pid``'s fd 1 is the file at ``log_path``; ``None`` when either
    cannot be stat'ed (another user's process, fd 1 closed, the log deleted)."""
    try:
        stdout = os.stat(_PROC_ROOT / str(pid) / "fd" / "1")
        log = os.stat(log_path)
    except OSError:
        return None
    return (stdout.st_dev, stdout.st_ino) == (log.st_dev, log.st_ino)


def _start_mismatch(start_ticks: int, started_at: datetime) -> str | None:
    """Why a process started ``start_ticks`` after boot cannot be the worker of
    an attempt started at ``started_at``, or ``None`` when it can be, or when
    the boot time is unreadable."""
    boot = _boot_time()
    if boot is None:
        return None
    if boot > started_at:
        return f"this boot began at {boot.isoformat()}, after the attempt started"
    started = boot + timedelta(seconds=start_ticks / os.sysconf("SC_CLK_TCK"))
    offset_s = (started - started_at).total_seconds()
    if -WORKER_START_SLACK_BEFORE_S <= offset_s <= WORKER_START_SLACK_AFTER_S:
        return None
    return f"the process started {offset_s:+.0f}s from the attempt's start"


def _boot_time() -> datetime | None:
    """The boot time from ``/proc/stat``'s ``btime`` line, or ``None``."""
    try:
        text = (_PROC_ROOT / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        if name == "btime":
            try:
                return utc_from_timestamp(int(value))
            except ValueError:  # int() refusing the text, or TimestampOutOfRange
                return None
    return None


def _build_run_record(
    *,
    task_id: str,
    attempt: int,
    started_at: datetime,
    finished_at: datetime,
    plan: SpawnPlan,
    summary: StreamSummary,
    cap_violation: caps_mod.CapViolation | None,
    process_exit_code: int,
    stderr_tail: str,
    account: str | None = None,
    pid: int | None = None,
) -> RunRecord:
    """Assemble a RunRecord from the dispatch loop's accumulated state.

    ``pid`` is the OS pid of the subprocess this run spawned, recorded
    in the historical run record so the orchestrator's tick-level reap
    can re-check liveness post-finalize and refuse to free the slot
    when the subprocess survived its kill (subprocess leak detection).
    """
    duration_s = (finished_at - started_at).total_seconds()

    final = summary.final_result
    if cap_violation is not None:
        stop_reason = "killed_by_cap"
        error: str | None = (
            f"{cap_violation.which} cap exceeded: "
            f"{cap_violation.observed:.0f} > {cap_violation.cap:.0f}"
        )
        usage = summary.cumulative_usage
        killed = cap_violation.which
    elif final is not None:
        stop_reason = final.stop_reason
        error = stderr_tail.strip() if final.is_error else None
        # Final result usage is authoritative; cumulative is a
        # secondary metric for in-flight tracking.
        usage = final.final_usage if final.final_usage.total_tokens else summary.cumulative_usage
        killed = None
    else:
        stop_reason = "process_exit_nonzero" if process_exit_code != 0 else "no_result"
        error = stderr_tail.strip() or (
            f"claude exited with code {process_exit_code} and no result event"
        )
        usage = summary.cumulative_usage
        killed = None

    cost = final.cost_usd if final is not None else 0.0

    if summary.skipped_lines:
        unknown = dict(sorted(summary.unknown_event_types.items()))
        unusable = dict(sorted(summary.unusable_event_types.items()))
        logger.warning(
            "task %s attempt %d: skipped %d stream-json line(s): %d malformed, "
            "%sunknown event types %s",
            task_id,
            attempt,
            summary.skipped_lines,
            summary.skipped_lines - sum(unknown.values()) - sum(unusable.values()),
            f"unusable known event types {unusable}, " if unusable else "",
            unknown or "none",
        )
    if summary.unusable_values:
        logger.warning(
            "task %s attempt %d: unusable stream-json values %s (token counts taken "
            "as 0, a cost recorded as unknown, is_error taken from subtype)",
            task_id,
            attempt,
            dict(sorted(summary.unusable_values.items())),
        )

    return RunRecord(
        attempt=attempt,
        started_at=started_at,
        finished_at=finished_at,
        stop_reason=stop_reason,
        error=error,
        usage=usage,
        cost_usd=cost,
        duration_s=duration_s,
        resumed_from_session=plan.session_id if plan.strategy is ResumeStrategy.RESUME else None,
        killed_by_cap=killed,
        pid=pid,
        account=account,
        skipped_stream_lines=summary.skipped_lines,
    )


@dataclass
class _CapKill:
    """The cap :func:`_dispatch_loop` stops its worker at, set before the
    kill, so a caller still has it when the kill raises."""

    violation: caps_mod.CapViolation | None = None


def _dispatch_loop(
    *,
    lines: Iterable[str | None],
    terminate: Callable[[], None],
    settings_caps: TaskCapsSettings,
    clock: Clock,
    task: Task,
    started_at: datetime,
    heartbeat_persist_fn: Callable[[datetime], None] | None = None,
    summary: StreamSummary | None = None,
    cap_kill: _CapKill | None = None,
    session_persist_fn: Callable[[str], None] | None = None,
    backlog: Iterable[str | bytes] = (),
    backlog_written_at: datetime | None = None,
    parse: ParseLines = parse_lines,
) -> tuple[StreamSummary, caps_mod.CapViolation | None]:
    """Run the consume-and-monitor loop until the stream ends or we kill it.

    Returns the StreamSummary and any cap violation observed. A caller that
    passes ``summary`` gets it filled in place, so what the loop parsed
    before it raised (the session id, the usage so far) is still there; one
    that passes ``cap_kill`` gets the cap a kill was for, though the kill
    raised.

    The loop is decoupled from how its events arrive: ``lines`` is any
    iterable of NDJSON lines and ``terminate`` is the side-effect that
    stops the underlying worker on a cap/silence KILL. A ``None`` in
    ``lines`` is a tick, which a source yields when no line has come for a
    while (:data:`_CAP_TICK_S`): on a tick the loop checks the caps only the
    clock can trip, the duration cap and ``heartbeat_silence_kill_s``, so a
    worker that writes nothing at all is still stopped (ADR-0037). The
    silence the kill measures runs from the last line of any kind, a
    ``tool_progress`` heartbeat included. The owned path
    (same-incarnation ``Popen``) passes a :class:`_PipeLines` reader of
    ``process.stdout`` or :func:`tail_lines` over the stdout log, plus
    ``lambda: _terminate(process)``; the adopted path (a worker this
    supervisor did not spawn) passes :func:`tail_lines` over the
    recorded log file plus a ``killpg``-by-pid terminate. The per-event
    and per-tick logic below is the same for all three; only the source
    of lines and the kill mechanism differ (ADR-0025).

    ``heartbeat_persist_fn``, when supplied, is invoked at most once
    per ``settings_caps.heartbeat_persist_interval_s`` seconds with
    the latest heartbeat timestamp. The caller writes that timestamp
    into the task's state YAML so the supervisor's per-tick silent-
    orphan reaper sees fresh liveness for healthy long-running tasks.
    The rate limit keeps a chatty subprocess (multiple events per
    second) from thrashing the filesystem — one write per interval
    is enough since the interval is well below
    ``heartbeat_silence_alert_s``.

    ``session_persist_fn``, when supplied, is invoked with each session id
    claude reports that it was not yet invoked with (in practice, once, at
    the init event), so the running state names the session before the
    run ends: a re-dispatch after a supervisor that died mid-run resumes it.
    A failure is logged, and the run records the session when it ends.

    ``backlog`` holds the lines the worker wrote before the loop started:
    an adopted worker's log so far. Their events fill the summary, record
    the session and meet the per-event caps, but they are no heartbeat,
    since they say nothing of whether the worker is alive now; the running
    state keeps the heartbeat the last supervisor wrote. The silence the
    kill measures runs from ``backlog_written_at``, when the backlog's last
    line was written, or from the loop's start without one.
    """
    summary = summary if summary is not None else StreamSummary()
    cap_kill = cap_kill if cap_kill is not None else _CapKill()
    last_heartbeat: datetime | None = None
    last_persist_at: datetime | None = None
    persist_interval_s = settings_caps.heartbeat_persist_interval_s
    heartbeat_persist_failures = 0
    # When the last stream line came, an event or not: the silence the kill
    # measures. A tool_progress line counts, so a long tool call is not
    # silence; the stuck-sleep-loop reaper deals with a stuck one.
    last_line_at = clock.now() if backlog_written_at is None else backlog_written_at
    recorded_session_id: str | None = None

    def _lines_until_a_time_cap() -> Iterator[str]:
        nonlocal last_line_at
        for line in _read_lines(lines):
            if line is not None:
                last_line_at = clock.now()
                yield line
                continue
            # A tick: no line for a while. Only the clock can trip a cap now.
            now = clock.now()
            if now < started_at or now < last_line_at:
                continue  # the clock stepped back; the next tick measures again
            violation = caps_mod.evaluate_caps(
                settings=settings_caps,
                task=task,
                cumulative_tokens=summary.cumulative_usage.total_tokens,
                started_at=started_at,
                now=now,
            )
            if violation is not None:
                logger.warning(
                    "task %s exceeded %s cap (%.0f > %.0f); SIGTERM",
                    task.id,
                    violation.which,
                    violation.observed,
                    violation.cap,
                )
            else:
                status = hb_mod.evaluate(
                    settings=settings_caps,
                    last_heartbeat_at=last_line_at,
                    started_at=started_at,
                    now=now,
                )
                if status.verdict is not hb_mod.HeartbeatVerdict.KILL:
                    continue
                logger.warning(
                    "task %s wrote no stream output for %.0fs; SIGTERM", task.id, status.silence_s
                )
                violation = caps_mod.CapViolation(
                    which="duration",
                    observed=status.silence_s,
                    cap=float(settings_caps.heartbeat_silence_kill_s),
                )
            cap_kill.violation = violation
            terminate()
            return

    def _after_an_event() -> bool:
        """Record a new session id, and stop the worker at a cap the event
        took it past. Whether it was stopped."""
        nonlocal recorded_session_id
        if (
            session_persist_fn is not None
            and summary.session_id is not None
            and summary.session_id != recorded_session_id
        ):
            recorded_session_id = summary.session_id
            try:
                session_persist_fn(summary.session_id)
            except Exception as exc:
                logger.warning(
                    "task %s: could not record session %s in its running state (%s); "
                    "the run records it when it ends",
                    task.id,
                    summary.session_id,
                    exc,
                )

        # An event is no silence, so the silence kill waits for a tick.
        now = clock.now()
        if now < started_at:
            return False  # the clock stepped back; no cap has been exceeded
        violation = caps_mod.evaluate_caps(
            settings=settings_caps,
            task=task,
            cumulative_tokens=summary.cumulative_usage.total_tokens,
            started_at=started_at,
            now=now,
        )
        if violation is None:
            return False
        logger.warning(
            "task %s exceeded %s cap (%.0f > %.0f); SIGTERM",
            task.id,
            violation.which,
            violation.observed,
            violation.cap,
        )
        cap_kill.violation = violation
        terminate()
        return True

    for _event in parse(backlog, summary=summary):
        if _after_an_event():
            return summary, cap_kill.violation

    for _event in parse(_lines_until_a_time_cap(), summary=summary):
        # Every typed event ticks the in-memory heartbeat; the
        # in-process kill check below uses the un-coalesced value so a
        # KILL fires as soon as the threshold is crossed, even when the
        # YAML persist is still inside its rate-limit window.
        last_heartbeat = clock.now()

        # Persist the heartbeat to the state YAML so the supervisor's
        # per-tick reaper sees the freshness. Rate-limited to one write
        # per ``heartbeat_persist_interval_s`` because a chatty
        # subprocess (many events per second) would otherwise produce
        # one atomic write per event — needless I/O when one per
        # interval is enough for the reaper's threshold comparison.
        should_persist = heartbeat_persist_fn is not None and (
            last_persist_at is None
            or (last_heartbeat - last_persist_at).total_seconds() >= persist_interval_s
        )
        if should_persist:
            assert heartbeat_persist_fn is not None  # narrowed by guard above
            try:
                heartbeat_persist_fn(last_heartbeat)
            except Exception as exc:
                # First few failures are WARNING (likely transient); a
                # sustained run escalates to ERROR so a real disk problem
                # isn't lost in a sea of warnings.
                heartbeat_persist_failures += 1
                log = (
                    logger.error
                    if heartbeat_persist_failures >= _HEARTBEAT_PERSIST_FAIL_ESCALATE_AFTER
                    else logger.warning
                )
                log(
                    "task %s: heartbeat persist failed (%s); continuing [failure %d this dispatch]",
                    task.id,
                    exc,
                    heartbeat_persist_failures,
                )
            last_persist_at = last_heartbeat

        if _after_an_event():
            break

    return summary, cap_kill.violation


_MAX_ADD_DIRS_LOG_CHARS = 300


def _truncate_paths_for_log(paths: list[Path]) -> str:
    """Format a list of paths for a single log line, truncating if long.

    The dispatch log is one-line-per-attempt; an operator skimming
    ``journalctl`` for "what scope did this task get" wants the list
    inline rather than chasing a separate trace event. A pathological
    YAML with two dozen entries would still dominate the line, so
    cap the rendered string at ~300 chars and indicate truncation.
    """
    if not paths:
        return "[]"
    rendered = "[" + ", ".join(str(p) for p in paths) + "]"
    if len(rendered) <= _MAX_ADD_DIRS_LOG_CHARS:
        return rendered
    truncated = rendered[: _MAX_ADD_DIRS_LOG_CHARS - 4]
    return f"{truncated}...]"


def _signal_group_by_pid(pid: int, sig: int) -> None:
    """Send ``sig`` to the process group led by ``pid``.

    Workers are spawned with ``start_new_session=True`` so the worker is
    a session/group leader; signalling the group (rather than just
    ``pid``) reaches the ``claude`` process *and* any children it forked
    (MCP servers, shelled-out ``git``/``Rscript``). Without this a
    cap-kill would SIGTERM only the parent and leave its children
    running as orphans.

    A vanished group (``ProcessLookupError``) is benign — the process
    already exited between our check and the signal. Any other
    ``OSError`` (e.g. EPERM) is logged rather than swallowed so a
    genuinely failed signal-send surfaces in the journal. This is the
    shared core of both the owned-path :func:`_signal_group` and the
    adopted-path terminate (ADR-0025).

    Raises :class:`~claude_task_runner.process_signals.UnsafeSignalTarget`,
    having sent nothing, when ``pid`` or its group is one the runner must
    never signal: pid 1's group is every process the user owns.
    """
    try:
        process_signals.signal_group_of(pid, sig)
    except ProcessLookupError:
        # Group already gone; nothing to signal.
        pass
    except OSError as exc:
        logger.error("terminate signal failed pid=%s sig=%s: %s", pid, sig, exc)


def _signal_group(process: subprocess.Popen[str], sig: int) -> None:
    """Send ``sig`` to ``process``'s whole group (see :func:`_signal_group_by_pid`).

    Nothing, once ``Popen`` has reaped ``process``: its pid may be another
    process's by now.
    """
    if process.returncode is not None:
        return
    _signal_group_by_pid(process.pid, sig)


class TerminateFailed(RuntimeError):
    """``_terminate`` could not confirm the subprocess actually died.

    Raised by :func:`_terminate` when either the escalation SIGKILL
    raised a non-``ProcessLookupError`` ``OSError`` (the signal-send
    itself failed — EPERM, EINVAL, etc.) or the post-SIGKILL
    ``process.wait(timeout=2)`` timed out (the parent survived
    SIGKILL, suggesting a TASK_UNINTERRUPTIBLE kernel-level issue).
    Callers must not treat the attempt as over when this is raised. From
    a cap or silence kill it ends the dispatch loop: :func:`dispatch`
    then tries the stop once more and, once the worker is gone, records
    the run as killed by the cap; a worker the retry cannot stop either is
    parked ``possibly_hung`` with its pid (:func:`park_live_worker`), and
    :class:`DispatchError` is raised. A worker that may still run is never
    recorded as finished, which would free its slot.
    """


def _stop_group_as_user(
    linux_user: str | None, pgid: int, *, sleep_fn: Callable[[float], None], what: str
) -> None:
    """Make sure no member of process group ``pgid`` is left that ``linux_user`` runs.

    For a worker started through ``sudo -n -u <linux_user>``. The recorded pid is
    ``sudo``'s, the leader of the group; ``sudo`` is the supervisor's process, so the
    supervisor's own ``killpg`` reaches it, but the command belongs to ``linux_user`` and
    only that user can signal it. A group that is still there after the supervisor's kill
    is therefore SIGKILLed as that user, and asked again. Anything that leaves it unknown
    whether the group is gone (``sudo`` refusing, a timeout) or leaves it there is a
    :class:`TerminateFailed`, never a quiet fall back: the caller keeps the task held.
    The group is the recorded one and nothing else. A no-op for the supervisor's own user.
    """
    if not needs_sudo(linux_user):
        return
    assert linux_user is not None
    try:
        if not process_signals.group_alive_as_user(linux_user, pgid):
            return
        logger.warning(
            "%s: process group %d still has a member of %r after the supervisor's kill; "
            "sending SIGKILL as that user",
            what,
            pgid,
            linux_user,
        )
        process_signals.signal_group_as_user(linux_user, pgid, signal.SIGKILL)
        for _ in range(20):
            sleep_fn(0.1)
            if not process_signals.group_alive_as_user(linux_user, pgid):
                return
    except (process_signals.UserSignalFailed, process_signals.UnsafeSignalTarget) as exc:
        logger.error("%s: could not stop process group %d as %r: %s", what, pgid, linux_user, exc)
        raise TerminateFailed(f"{what}: process group {pgid} as {linux_user!r}: {exc}") from exc
    logger.error(
        "%s: process group %d survived SIGKILL as %r; its run is not recorded while it "
        "may still be running",
        what,
        pgid,
        linux_user,
    )
    raise TerminateFailed(f"{what}: process group {pgid} survived SIGKILL as {linux_user!r}")


def _terminate(
    process: subprocess.Popen[str],
    *,
    linux_user: str | None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """:func:`_terminate_supervisors_group`, then, for a worker run as ``linux_user``, its group.

    ``sudo`` (``process``) is the supervisor's and the worker is the user's, so after the
    supervisor's escalation the group is checked and, if a member is left, killed as that
    user (:func:`_stop_group_as_user`). The group is ``process.pid``'s: the worker is
    spawned ``start_new_session=True``.
    """
    pgid = process.pid
    _terminate_supervisors_group(process)
    _stop_group_as_user(linux_user, pgid, sleep_fn=sleep_fn, what=f"task pid {pgid}")


def _terminate_supervisors_group(process: subprocess.Popen[str]) -> None:
    """SIGTERM the subprocess's process group, escalate to SIGKILL, verify dead.

    SIGTERM/SIGKILL go to the PROCESS GROUP (resolved once via
    :func:`os.getpgid`), not just the parent pid. Bash subprocesses
    launched by ``claude --print`` for tool calls inherit the parent's
    process group; signalling only the parent leaves Bash children
    alive and blocking the parent's exit. See the 2026-06-13 zombie
    post-mortem: ``frompeople-903-farrell_2013`` was marked
    ``killed_by_cap=duration`` by the dispatcher but the subprocess
    survived 30+ hours afterward, locking the slot.

    Verifies the parent actually died via a post-SIGKILL
    ``process.wait`` (SIGKILL is uncatchable, so a surviving parent
    indicates a kernel-level issue). On any verifiable kill failure
    raises :class:`TerminateFailed` — the caller MUST NOT mark the
    slot free when the subprocess might still be alive.

    Sequence:

    0. ``process.returncode`` already set ⇒ ``Popen`` has reaped the
       parent (the file tailer's ``poll`` does as the worker exits), so
       its pid may be another process's by now; return without a signal.
    1. ``getpgid`` once. ``ProcessLookupError`` ⇒ the parent is
       already gone; return cleanly.
    2. ``killpg(pgid, SIGTERM)``. ``ProcessLookupError`` ⇒ the group
       raced its own exit; return cleanly. Other ``OSError`` ⇒ log
       WARNING and fall through to SIGKILL (the SIGTERM-send failure
       may itself be transient).
    3. ``process.wait(timeout=5)``. Success ⇒ return.
    4. ``killpg(pgid, SIGKILL)``. ``ProcessLookupError`` ⇒ raced its
       own exit; return cleanly. Other ``OSError`` ⇒ log ERROR and
       raise — the signal-send genuinely failed.
    5. ``process.wait(timeout=2)``. ``TimeoutExpired`` ⇒ log ERROR and
       raise — the kernel did not reap the parent.

    A group the runner must never signal (1 or less, or the supervisor's
    own, as when a worker was started without its own session) raises
    :class:`TerminateFailed` at step 2, with nothing sent.
    """
    if process.returncode is not None:
        return
    try:
        pgid = os.getpgid(process.pid)
    except ProcessLookupError:
        return  # parent already gone

    try:
        process_signals.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return  # group vanished between getpgid and killpg
    except process_signals.UnsafeSignalTarget as exc:
        raise TerminateFailed(f"task pid {process.pid}: {exc}") from exc
    except OSError as exc:
        logger.warning(
            "SIGTERM to PG %d (task pid %d) failed: %s; falling through to SIGKILL",
            pgid,
            process.pid,
            exc,
        )

    try:
        process.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass

    try:
        process_signals.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return  # raced its own exit between the wait timeout and the kill
    except OSError as exc:
        logger.error(
            "SIGKILL to PG %d (task pid %d) failed: %s — subprocess may "
            "survive; its run is not recorded while it may still be running",
            pgid,
            process.pid,
            exc,
        )
        raise TerminateFailed(
            f"SIGKILL to PG {pgid} (task pid {process.pid}) failed: {exc}"
        ) from exc

    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired as exc:
        logger.error(
            "task pid %d survived SIGKILL to PG %d — kernel-level issue "
            "(TASK_UNINTERRUPTIBLE?); its run is not recorded while it may "
            "still be running",
            process.pid,
            pgid,
        )
        raise TerminateFailed(f"task pid {process.pid} survived SIGKILL to PG {pgid}") from exc


DISPATCH_LOOP_ERROR_STOP_REASON = "dispatch_loop_error"
"""``stop_reason`` of a run whose dispatch loop raised (or the monitor thread
started with it could not start), and whose worker was then stopped before it
wrote its terminal result. The run's ``error`` names the exception. It is a
failure like any other: it counts toward the circuit breaker, and the task is
dispatched again."""


class _AfterLoopError(StrEnum):
    """What :func:`_stop_after_loop_error` found its worker to be, or made it."""

    EXITED = "exited"
    """Gone before the stop: it exited on its own, and nothing was signalled."""
    STOPPED = "stopped"
    """Gone after the stop."""
    RUNNING = "running"
    """Still running: the stop failed."""


def _stop_after_loop_error(
    task_id: str,
    pid: int,
    exc: Exception,
    *,
    stop: Callable[[], None],
    gone: Callable[[], bool],
) -> _AfterLoopError:
    """Stop a worker whose dispatch loop raised ``exc``; say what became of it.

    Logs the loop's failure with its traceback. A worker already gone has
    exited on its own: it is not signalled, since its pid may be another
    process's by now, and its own record of the run stands. Otherwise calls
    ``stop``; a ``stop`` that raises is logged.
    :attr:`_AfterLoopError.RUNNING` means the worker still runs, so the
    caller must not record the attempt as over.
    """
    if gone():
        logger.error(
            "task %s: dispatch loop raised %s: %s; worker pid=%s had already exited",
            task_id,
            type(exc).__name__,
            exc,
            pid,
            exc_info=exc,
        )
        return _AfterLoopError.EXITED
    logger.error(
        "task %s: dispatch loop raised %s: %s; stopping worker pid=%s",
        task_id,
        type(exc).__name__,
        exc,
        pid,
        exc_info=exc,
    )
    try:
        stop()
    except Exception as stop_exc:
        logger.error(
            "task %s: could not stop worker pid=%s after its dispatch loop failed: %s",
            task_id,
            pid,
            stop_exc,
        )
    return _AfterLoopError.STOPPED if gone() else _AfterLoopError.RUNNING


def _loop_error_text(exc: Exception) -> str:
    return f"dispatch loop raised {type(exc).__name__}: {exc}"


def _name_loop_error(
    run: RunRecord, loop_error: Exception | None, summary: StreamSummary
) -> RunRecord:
    """``run``, failed with :data:`DISPATCH_LOOP_ERROR_STOP_REASON` when the
    worker was stopped mid-run after the dispatch loop raised ``loop_error``.

    The exit code then records the stop, not its cause. ``loop_error`` is
    ``None`` when the loop did not raise, or when the worker had exited on
    its own before the stop (:attr:`_AfterLoopError.EXITED`): its own exit
    stands. A worker that wrote its terminal result before the loop raised
    finished its work, and the run its result built stands. So does a run
    killed by a cap: the loop raised from that kill (:class:`TerminateFailed`),
    and the stop after it finished the kill.
    """
    if loop_error is None or summary.final_result is not None or run.killed_by_cap is not None:
        return run
    return run.model_copy(
        update={
            "stop_reason": DISPATCH_LOOP_ERROR_STOP_REASON,
            "error": _loop_error_text(loop_error),
        }
    )


_LOOP_ERROR_PARK = "after its dispatch loop failed and it could not be stopped"
"""The ``why`` of a park after a loop error (:func:`park_live_worker`)."""


def _park_unstopped_worker(
    state: TaskState,
    state_path: Path,
    pid: int,
    on_park: Callable[[TaskState, str], None] | None,
) -> str:
    """Park ``state``'s worker ``pid``, which its loop error left running,
    and say what became of the park, for :func:`_unstopped_after_loop_error`.

    Through the recheck guard, so a record another writer made first
    stands (:func:`_write_unless_finalized`). A park that is written goes
    to ``on_park``.
    """
    parked = park_live_worker(state, why=_LOOP_ERROR_PARK)
    try:
        on_disk, wrote = _write_unless_finalized(parked, state_path, worker_pid=pid)
    except OSError as exc:
        return _park_not_written(state.task_id, pid, exc)
    if not wrote:
        return f"another writer had already recorded its task as {on_disk.status}"
    if on_park is not None:
        on_park(parked, _LOOP_ERROR_PARK)
    return "is parked"


def _park_not_written(task_id: str, pid: int, exc: OSError) -> str:
    """Log that the park of a worker that could not be stopped could not be
    written, as :func:`runner.orchestrator._park_live_worker` does; the
    outcome for the error the dispatch raises."""
    logger.error(
        "task %s: worker pid=%s could not be stopped, and its park could not be written (%s)",
        task_id,
        pid,
        exc,
    )
    return f"its park could not be written ({exc})"


def _unstopped_after_loop_error(
    task_id: str, pid: int, loop_error: Exception, *, outcome: str
) -> DispatchError:
    """The error a dispatch raises, from ``loop_error``, when it could not
    stop its worker; ``outcome`` says what became of the task."""
    return DispatchError(
        f"task {task_id}: {_loop_error_text(loop_error)}; "
        f"worker pid={pid} could not be stopped and {outcome}"
    )


def _read_rest(stream: IO[str], into: list[str]) -> None:
    """Append what is left on ``stream`` to ``into`` a line at a time, so a
    reader given up on keeps what it read, then close it."""
    try:
        with stream:
            for line in stream:
                into.append(line)
    except (OSError, ValueError) as exc:
        # ValueError: the stream was already closed, so whatever it had read
        # ahead, a terminal result perhaps, is lost.
        logger.error("could not read the rest of a stopped worker's pipe: %s", exc)


def _drain_pipes(
    process: subprocess.Popen[str], *, task_id: str, timeout_s: float
) -> tuple[str, str]:
    """What is left on a reaped worker's stdout and stderr pipes.

    Read through the file objects, so whatever a file object had already
    read is kept, each pipe on its own thread. A pipe still open after
    ``timeout_s``, held by a process the stop did not end, is left to its
    thread, and the text read from it so far is returned; that thread and
    the pipe's descriptor stay until the holder exits, then end. A pipe
    with no thread to read it ("can't start new thread") is left unread.
    Nothing is signalled: the worker is reaped, so its pid is no longer
    provably its own.
    """
    out: list[str] = []
    err: list[str] = []
    readers: list[threading.Thread] = []
    for stream, into in ((process.stdout, out), (process.stderr, err)):
        if stream is None:
            continue
        reader = threading.Thread(
            target=_read_rest, args=(stream, into), name=f"drain-{task_id}", daemon=True
        )
        try:
            reader.start()
        except RuntimeError as exc:
            logger.error(
                "task %s: no thread could read the rest of worker pid=%s's output (%s); "
                "recording its run without it",
                task_id,
                process.pid,
                exc,
            )
            continue
        readers.append(reader)
    deadline = time.monotonic() + timeout_s
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    if any(reader.is_alive() for reader in readers):
        logger.warning(
            "task %s: worker pid=%s's output is still open %.0fs after it stopped; "
            "recording its run from what was read",
            task_id,
            process.pid,
            timeout_s,
        )
    return "".join(out), "".join(err)


def _terminate_by_pid(
    pid: int,
    *,
    alive: Callable[[], bool],
    sleep_fn: Callable[[float], None],
    linux_user: str | None,
) -> None:
    """:func:`_terminate_supervisors_group_by_pid`, then, for a worker run as ``linux_user``,
    its group (:func:`_stop_group_as_user`). The group is ``pid``'s, the recorded ``sudo``'s."""
    _terminate_supervisors_group_by_pid(pid, alive=alive, sleep_fn=sleep_fn)
    _stop_group_as_user(linux_user, pid, sleep_fn=sleep_fn, what=f"worker pid {pid}")


def _terminate_supervisors_group_by_pid(
    pid: int,
    *,
    alive: Callable[[], bool],
    sleep_fn: Callable[[float], None],
) -> None:
    """SIGTERM the group led by ``pid``, escalate to SIGKILL, verify.

    The adopted-worker analogue of :func:`_terminate`. Because we did
    NOT spawn the worker we have no ``Popen`` to ``wait()`` on; instead
    we poll the supplied ``alive`` predicate for up to the grace period
    and SIGKILL the group if it's still alive. Used as the ``terminate``
    callback in :func:`_dispatch_loop` for the adopted path so a cap or
    silence KILL still reaps a worker this supervisor never forked
    (ADR-0025).

    Post-kill verify: after the SIGKILL we poll ``alive`` for up to 2s.
    A worker that's still alive at that point is in
    ``TASK_UNINTERRUPTIBLE`` (D-state); we log ERROR so the supervisor
    can pick up the leak from the journal.

    A ``pid`` the runner must never signal raises
    :class:`~claude_task_runner.process_signals.UnsafeSignalTarget` from
    the first step, before anything is sent or polled.
    """
    _signal_group_by_pid(pid, signal.SIGTERM)
    deadline = 5.0
    waited = 0.0
    step = 0.1
    while waited < deadline:
        if not alive():
            return
        sleep_fn(step)
        waited += step
    if not alive():
        return
    _signal_group_by_pid(pid, signal.SIGKILL)
    verify_deadline = 2.0
    waited = 0.0
    while waited < verify_deadline:
        if not alive():
            return
        sleep_fn(step)
        waited += step
    if alive():
        logger.error(
            "subprocess leak: adopted worker pid=%s did not exit within 2s of "
            "group SIGKILL; likely TASK_UNINTERRUPTIBLE (D-state). Supervisor "
            "will refuse to free the dispatch slot until the kernel releases "
            "the process.",
            pid,
        )
        raise TerminateFailed(f"adopted worker pid {pid} survived SIGKILL to its group")


def _git_user(backend: Backend, linux_user: str | None) -> str | None:
    """The user the supervisor's git calls on a task's workspace run as, or ``None``.

    A backend whose worker owns its workspace (``requires_linux_user``) is judged as
    that user (:func:`runner.git_as.run_git`); any other backend's workspace is the supervisor's own.
    Raises :class:`DispatchError` for such a backend with no user, since the only
    alternative is to run git on the worker's clone as the supervisor.
    """
    if not backend.requires_linux_user:
        return None
    if not linux_user:
        raise DispatchError(
            f"the {backend.name} backend runs its workers as their own Linux user, but "
            "no linux_user is known for this account: git is not run on its workspace "
            "as the supervisor"
        )
    return linux_user


def _snapshot_pre_dispatch_sha(
    working_dir: Path | None, *, git_user: str | None = None
) -> str | None:
    """Return the current ``HEAD`` SHA inside ``working_dir``, or ``None``.

    Used by the output-evidence gate (ADR-0020) to compare commits
    before vs. after dispatch. Failures (cwd not a git repo, ``git``
    missing, subprocess error) are swallowed with a warning — the gate
    falls back to skipping the commit check rather than blocking
    dispatch.

    With ``git_user`` (:func:`runner.git_as.run_git`) a failure is a :class:`WorkspaceGitError` and
    dispatch is deferred: the one answer that is not an error is a repository with no
    commit yet, which has no ``HEAD`` to compare against.
    """
    if working_dir is None:
        return None
    if git_user is not None:
        completed = run_git(
            working_dir,
            ["rev-parse", "--verify", "--quiet", "HEAD"],
            timeout=5,
            git_user=git_user,
            ok_codes=(0, 1),
        )
        if completed.returncode == 1:
            if completed.stderr.strip():
                raise WorkspaceGitError(
                    f"git rev-parse as {git_user!r} in {working_dir} exited 1: "
                    f"{completed.stderr.strip()}"
                )
            return None  # no commit yet
        return completed.stdout.strip() or None
    try:
        completed = run_git(working_dir, ["rev-parse", "HEAD"], timeout=5, git_user=None)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("pre-dispatch SHA snapshot failed for %s: %s", working_dir, exc)
        return None
    if completed.returncode != 0:
        logger.warning(
            "pre-dispatch SHA snapshot non-zero exit for %s (rc=%d): %s",
            working_dir,
            completed.returncode,
            completed.stderr.strip(),
        )
        return None
    sha = completed.stdout.strip()
    return sha or None


def _new_commit_since(working_dir: Path, pre_sha: str, *, git_user: str | None = None) -> bool:
    """True iff ``HEAD`` has moved past ``pre_sha`` since dispatch start."""
    try:
        completed = run_git(
            working_dir,
            ["rev-list", "--count", f"{pre_sha}..HEAD"],
            timeout=5,
            git_user=git_user,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("post-dispatch commit check failed for %s: %s", working_dir, exc)
        return False
    if completed.returncode != 0:
        return False
    try:
        return int(completed.stdout.strip() or "0") > 0
    except ValueError:
        return False


def _sidecar_refile_decision(
    prior_count: int, made_progress: bool, threshold: int
) -> tuple[int, bool]:
    """Sidecar re-file loop-guard arithmetic (ADR-0027).

    Returns ``(new_count, tripped)``. ``new_count`` resets to 0 when the
    run made progress (committed) and otherwise increments ``prior_count``;
    ``tripped`` is True once ``new_count`` reaches ``threshold``, at which
    point the dispatcher gives up to ``failed_circuit_breaker`` instead of
    re-dispatching the task and letting it re-file the same blocker.
    """
    new_count = 0 if made_progress else prior_count + 1
    return new_count, new_count >= threshold


def _apply_open_sidecar(
    final_state: TaskState,
    *,
    task: Task,
    pre_sha: str | None,
    settings_failure_classifier: FailureClassifierSettings | None,
) -> TaskState:
    """Park a finalized run that left an open sidecar, unless it is stuck.

    Stop-and-ask override: if the agent wrote a sidecar request that has
    no matching response, the agent has paused for an operator decision.
    Mark the task awaiting_sidecar regardless of how the subprocess
    exited — clean exit, error, or cap. The orchestrator's eligibility
    check skips awaiting_sidecar tasks, so the slot frees for the next
    pending task while this one waits for the operator.

    Sidecar re-file loop guard (ADR-0027). A task that keeps filing
    sidecars without ever committing is stuck — the operator's answers
    are not unblocking it (e.g. an answer that needs an upstream fix
    which never lands, or the agent re-asking the same unresolved
    question). Count consecutive no-progress re-files; at the threshold,
    give up to ``failed_circuit_breaker`` (operator intervention) rather
    than re-dispatch forever. A run that committed resets the counter, so
    a legitimate ask->build->ask flow is never penalised.

    Shared by the owned and the adopted finalize. ``final_state`` still
    carries the attempt's ``sidecar_refile_count``: finalizing does not
    change it.
    """
    made_progress = (
        task.working_dir is not None
        and pre_sha is not None
        and _new_commit_since(task.working_dir, pre_sha)
    )
    threshold = (
        settings_failure_classifier.sidecar_refile_loop_threshold
        if settings_failure_classifier is not None
        else None
    )
    if threshold is not None:
        refiles, tripped = _sidecar_refile_decision(
            final_state.sidecar_refile_count, made_progress, threshold
        )
    else:
        # No failure-classifier configured (edge/test path): leave the
        # counter untouched and never trip — the guard is a no-op.
        refiles, tripped = final_state.sidecar_refile_count, False
    if tripped:
        logger.warning(
            "task %s tripped the sidecar re-file loop guard "
            "(%d consecutive no-progress sidecars >= threshold %d); "
            "giving up to failed_circuit_breaker",
            task.id,
            refiles,
            threshold,
        )
        return final_state.model_copy(
            update={
                "status": "failed_circuit_breaker",
                "stop_reason": "sidecar_refile_loop",
                "error": (
                    f"sidecar re-file loop: {refiles} consecutive sidecars "
                    f"filed with no commit (>= threshold {threshold}); "
                    f"operator intervention required"
                ),
                "sidecar_refile_count": refiles,
            }
        )
    return final_state.model_copy(
        update={
            "status": "awaiting_sidecar",
            "sidecar_refile_count": refiles,
        }
    )


def _run_post_dispatch_hook(
    settings_hooks: HookSettings,
    task: Task,
    *,
    attempt: int,
    session_id: str | None,
    backend: str,
    account: str | None,
    linux_user: str | None,
    model: str | None,
    source_working_dir: Path | None,
) -> None:
    """Run the post-dispatch hook, best-effort: log a failure, never raise.

    The run is already recorded when this runs, so neither a non-zero exit
    nor a hook that cannot start (an unparseable command, a missing
    executable or ``working_dir``) may fail the finalize that called it.
    """
    try:
        post = hooks_mod.run_post_dispatch(
            settings_hooks,
            task,
            attempt=attempt,
            session_id=session_id,
            cwd=task.working_dir,
            backend=backend,
            account=account,
            linux_user=linux_user,
            model=model,
            source_working_dir=source_working_dir,
        )
    except (hooks_mod.HookError, OSError, ValueError) as exc:
        logger.warning("post-dispatch hook for %s could not run: %s", task.id, exc)
        return
    if post is not None and (post.timed_out or post.exit_code != 0):
        logger.warning(
            "post-dispatch hook for %s exited %d (timed_out=%s): %s",
            task.id,
            post.exit_code,
            post.timed_out,
            post.stderr.strip(),
        )


@dataclass(frozen=True)
class OutputEvidence:
    """Why a clean-exit run is (or isn't) judged to have produced output.

    Set by :func:`_verify_output_evidence` and consumed in
    :func:`_finalize_state` to either pass the ``completed`` gate or
    flip the status to ``failed`` with stop_reason
    ``end_turn_no_output``.
    """

    has_commit: bool
    has_sidecar: bool
    has_deliverable: bool
    uncommitted: tuple[str, ...] = ()
    unpushed: tuple[str, ...] = ()

    @property
    def any(self) -> bool:
        return self.has_commit or self.has_sidecar or self.has_deliverable

    @property
    def left_work_uncommitted(self) -> bool:
        """True when the run ended with work still uncommitted in the worktree.

        Distinct from ``any``: a clean SKIP legitimately produces a deliverable
        and no commit, and leaves the worktree CLEAN. Work sitting uncommitted
        means the run is not actually finished, whatever the report says.
        """
        return bool(self.uncommitted)

    @property
    def left_commits_unpushed(self) -> bool:
        """True when the branch carries commits that exist on no remote.

        The sibling of :attr:`left_work_uncommitted`, one step further along.
        ``has_commit`` is satisfied the moment the worker commits, so a run
        that commits as a CHECKPOINT and then ends its turn waiting on a slow
        gate (``buildModelDb()``, ``devtools::check()``, the vignette render)
        passes the ADR-0020 evidence gate and is marked ``completed`` -- even
        though it never pushed and said so in its own final message.

        ``completed`` is not in the orchestrator's dispatchable set, so the
        task is never re-selected and the only copy of the work is a local
        branch tip, one ``git worktree remove``/``git branch -D`` from loss.

        Observed on the nlmixr2lib queue 2026-08-20: 51 branches carrying
        complete extractions (model files, vignettes, NEWS entries,
        regenerated registry artifacts), spanning three weeks, none of which
        ever ran ``git push`` -- and 19 of them reached that state via an
        earlier attempt that failed ``uncommitted_work_left``, i.e. the
        uncommitted-work guard converted a loud failure into a silent one.
        """
        return bool(self.unpushed)

    def missed_gates(self) -> str:
        misses: list[str] = []
        if not self.has_commit:
            misses.append("no new commit on branch")
        if not self.has_sidecar:
            misses.append("no open sidecar")
        if not self.has_deliverable:
            misses.append("no declared deliverable on disk")
        return "; ".join(misses)


def _uncommitted_paths(working_dir: Path, *, git_user: str | None = None) -> list[str]:
    """Return uncommitted (modified/untracked, non-ignored) paths in the worktree.

    A clean-exit run that leaves work uncommitted is the failure mode ADR-0020's
    original gate could not see: the worker writes its deliverable REPORT, so
    ``has_deliverable`` is True and the run is judged ``completed``, while the
    actual product -- new model files, edited registers -- sits untracked in the
    worktree forever. The task is never re-dispatched (it is "done"), and the
    work is one ``git worktree remove`` from silent loss. Observed twice on the
    nlmixr2lib queue: 23 models across 5 worktrees (2026-07-27) and 2 more
    (2026-07-30), every one of them marked ``completed``.
    """
    try:
        completed = run_git(
            working_dir,
            ["status", "--porcelain", "--untracked-files=normal"],
            timeout=10,
            git_user=git_user,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("post-dispatch dirty check failed for %s: %s", working_dir, exc)
        return []
    if completed.returncode != 0:
        return []
    return [ln[3:].strip() for ln in completed.stdout.splitlines() if ln.strip()]


def _unpushed_commits(
    working_dir: Path, *, git_user: str | None = None, pushed: str | None = None
) -> list[str]:
    """Return one-line summaries of commits on HEAD that no remote ref contains.

    Uses ``git rev-list HEAD --not --remotes``, the canonical "not pushed
    anywhere" query. Remote-tracking refs are updated by ``git push`` itself,
    so a branch pushed during the run is seen as pushed without needing a
    fetch.

    ``pushed`` names a commit pushed from another copy of the repository, which no
    remote-tracking ref here shows: what it holds counts as pushed.

    Returns ``[]`` -- explicitly NOT flagging -- when the repository has no
    remote-tracking refs at all. Without that guard every commit in a
    remote-less checkout would count as unpushed and the gate would fail
    every run in local-only queues.
    """
    try:
        remotes = run_git(
            working_dir,
            ["for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes/"],
            timeout=10,
            git_user=git_user,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("post-dispatch remote-ref probe failed for %s: %s", working_dir, exc)
        return []
    if remotes.returncode != 0 or not remotes.stdout.strip():
        # No remotes configured (or the probe failed): nothing to push TO, so
        # "unpushed" is not a meaningful judgement. Stay silent.
        return []

    try:
        completed = run_git(
            working_dir,
            ["rev-list", "--oneline", "HEAD", "--not", "--remotes", *([pushed] if pushed else [])],
            timeout=15,
            git_user=git_user,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("post-dispatch unpushed check failed for %s: %s", working_dir, exc)
        return []
    if completed.returncode != 0:
        return []
    return [ln.strip() for ln in completed.stdout.splitlines() if ln.strip()]


def _verify_output_evidence(
    *,
    task: Task,
    pre_sha: str | None,
    has_open_sidecar: bool,
    git_user: str | None = None,
    pushed: str | None = None,
) -> OutputEvidence:
    """Check whether a clean-exit run left an observable artifact behind.

    See ADR-0020. Returns an ``OutputEvidence`` describing which gates
    matched. The caller decides the consequence: at least one True ⇒
    ``completed``; all False ⇒ ``failed`` with stop_reason
    ``end_turn_no_output``.

    When ``task.working_dir is None`` the dispatcher caller skips
    calling this function entirely (existing non-worktree-task
    behavior is preserved). ``pushed`` is a commit pushed from a copy of the
    workspace (an agent's push, ADR-0048 section 6): what it holds is pushed.
    """
    working_dir = task.working_dir
    assert working_dir is not None  # caller ensures

    has_commit = pre_sha is not None and _new_commit_since(working_dir, pre_sha, git_user=git_user)

    has_deliverable = False
    for rel in task.deliverable_paths:
        candidate = rel if rel.is_absolute() else working_dir / rel
        if candidate.exists():
            has_deliverable = True
            break

    # A declared deliverable written INTO the worktree (a report, say) is a
    # legitimate uncommitted file -- it is the run's output, not abandoned
    # product. Exclude it so the gate below fires only on real leftover work.
    deliverable_rel: set[str] = set()
    for rel in task.deliverable_paths:
        try:
            candidate = rel if rel.is_absolute() else working_dir / rel
            deliverable_rel.add(str(candidate.resolve().relative_to(working_dir.resolve())))
        except (ValueError, OSError):
            continue
    leftover = tuple(
        pth
        for pth in _uncommitted_paths(working_dir, git_user=git_user)
        if pth not in deliverable_rel
    )

    return OutputEvidence(
        has_commit=has_commit,
        has_sidecar=has_open_sidecar,
        has_deliverable=has_deliverable,
        uncommitted=leftover,
        unpushed=tuple(_unpushed_commits(working_dir, git_user=git_user, pushed=pushed)),
    )


def _after_run(
    backend: Backend,
    *,
    config_dir: str,
    account: str | None,
    backend_settings: Settings | None,
    run_record: RunRecord,
    task_id: str,
    queue_dir: Path,
    linux_user: str | None,
) -> RunRecord:
    """``run_record``, failed as :data:`GUARD_TAMPERED_STOP_REASON` when the backend finds the
    guard the worker ran under is not as it was built (ADR-0045 section 8), and the account
    paused until the operator clears it. Every path that records a worker's run applies it:
    an owned worker, one an agent ran on a lease, one adopted after a restart, and one that
    finished in the gap (which is how reconcile records one from its log).

    It is also where the backend repairs what the worker left that the operator cannot use
    (:meth:`Backend.repair_after_run`); a failure there is a warning and changes nothing of
    the run."""
    try:
        for failure in backend.repair_after_run(
            task_id, queue_dir, linux_user, backend_settings, run_record.started_at
        ):
            logger.warning("task %s: the file modes could not be repaired: %s", task_id, failure)
    except Exception as exc:
        logger.warning("task %s: the file modes could not be repaired: %s", task_id, exc)
    tampered = backend.after_run(config_dir, account, backend_settings)
    if tampered is None:
        return run_record
    logger.error("task %s: account %s: %s", task_id, account, tampered)
    if account is not None:
        try:
            account_pause_mod.set_paused(queue_dir, account, paused=True)
        except OSError as exc:
            logger.error("could not pause account %s after a guard change: %s", account, exc)
    return run_record.model_copy(
        update={"stop_reason": GUARD_TAMPERED_STOP_REASON, "error": tampered}
    )


@dataclass(frozen=True)
class _Prepared:
    """An attempt ready to start: what :func:`_prepare_attempt` worked out."""

    pre_sha: str | None
    argv: list[str]
    add_dirs: list[Path]
    git_user: str | None
    spawn_env: dict[str, str] | None
    secret_stdin: str | None
    unstartable: _UnstartableContext
    task: Task
    """The task as the attempt runs it: with the backend's workspace in place of its
    ``working_dir`` when it has one (:func:`runner.workspace.attempt_workspace`)."""
    workspace: Path | None
    """That workspace, recorded on the running state; ``None`` for the task's own."""
    source_working_dir: Path | None
    """The task's own ``working_dir`` (the hooks' ``TASK_SOURCE_WORKING_DIR``)."""
    worker_tmpdir: Path | None = None
    """Per-task on-disk temp directory for a worker run as another Linux user."""


def _prepare_attempt(
    *,
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    queue_dir: Path,
    clock: Clock,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None,
    settings_dispatch: DispatchSettings | None,
    claude_executable: str,
    claude_config_dir: str,
    linux_user: str | None,
    account: str | None,
    persist_state: bool,
    backend: Backend,
    backend_settings: Settings | None,
    resolution: ModelResolution,
    for_agent: bool,
    model: str,
) -> _Prepared | DispatchOutcome:
    """Everything before a worker starts: the account's checks, the pre-dispatch hook
    and its verdict, the HEAD snapshot and the worker's command line.

    Returns the outcome to record instead when the attempt does not start (the hook
    turned it back or failed, or the worker cannot be started). ``for_agent`` builds the
    command line an agent runs as the account's user itself (ADR-0048): no ``sudo``
    prefix, and only an environment that may be shown (:func:`_agent_env`). ``model``
    is the model the attempt asks for (:func:`_ask`), which the hook is told.
    """
    # A worker that cannot be started parks the task (_defer_unstartable):
    # the checks run before the ``running`` write below, and a process that
    # fails to start after it replaces that write, so no task is left
    # ``running`` with no worker.
    unstartable = _UnstartableContext(
        task=task,
        state=state,
        plan=plan,
        queue_dir=queue_dir,
        clock=clock,
        persist_state=persist_state,
        settings_failure_classifier=settings_failure_classifier,
        account=account,
    )
    if shutil.which(claude_executable) is None:
        return _defer_unstartable(
            unstartable, f"{backend.name} binary not found: {claude_executable}"
        )
    # A backend that runs the task somewhere of its own (``agy``) has that directory in
    # place of ``working_dir`` for the whole attempt: hooks, worker, git checks, gate.
    try:
        workspace = attempt_workspace(task, state, plan, backend, backend_settings, account)
    except Exception as exc:
        return _defer_unstartable(unstartable, exc)
    source_working_dir = task.working_dir
    if workspace is not None:
        task = task.model_copy(update={"working_dir": workspace})
    elif for_agent and task.working_dir is None:
        return _defer_unstartable(
            unstartable,
            "an agent runs a worker in its backend's workspace for the task or in the "
            "task's working_dir; it has neither",
        )
    # The account's checks run before the pre-dispatch hook, so an account
    # that cannot start a worker does not run the hook for every task.
    spawn_env: dict[str, str] | None
    worker_tmpdir: Path | None = None
    try:
        if for_agent:
            spawn_env, sudo_prefix, secret_stdin = _agent_env(
                backend,
                claude_config_dir,
                task.id,
                working_dir=task.working_dir,
                linux_user=linux_user,
            )
        else:
            spawn_env, sudo_prefix, secret_stdin = _account_spawn(
                backend,
                claude_config_dir,
                linux_user,
                task.id,
                working_dir=task.working_dir,
                account=account,
                settings=backend_settings,
            )
            worker_tmpdir = _resolve_worker_tmpdir(
                backend, claude_config_dir, linux_user, task.id, task.working_dir
            )
    except Exception as exc:
        return _defer_unstartable(unstartable, exc)

    # Pre-dispatch hook. Run with cwd=queue_dir (or None), NOT
    # task.working_dir: the hook's job is often to *create*
    # task.working_dir (e.g. `git worktree add`), so requiring it to
    # already exist would be a chicken-and-egg failure. The hook reads
    # $TASK_WORKING_DIR from its env (see HookEnv) when it needs to know
    # the target path.
    pre_hook_cwd = queue_dir if queue_dir.exists() else None
    # Wall clock, not ``clock``: an input hold compares it with the ctimes
    # the kernel stamps on the files the hook names (runner.holds.fingerprint).
    hook_started_ns = _wall_clock_ns()
    hook_result = hooks_mod.run_pre_dispatch(
        settings_hooks,
        task,
        attempt=state.attempts + 1,
        session_id=state.session_id,
        cwd=pre_hook_cwd,
        backend=backend.name,
        account=account,
        linux_user=linux_user,
        model=model,
        source_working_dir=source_working_dir,
    )
    # The hook's exit code says what it asks for (runner.hooks, ADR-0026 and
    # ADR-0042). A wait, an input hold and a review hold park the task
    # `deferred` and never count toward the circuit breaker; anything else
    # non-zero, a timeout, and a 66 or 79 without the stdout lines the
    # contract asks for, are hard failures counted toward it, so a
    # permanently broken hook stops being re-dispatched.
    verdict = hooks_mod.classify_pre_dispatch(hook_result)
    if hook_result is not None and verdict.kind != "proceed":
        if verdict.kind == "failed":
            if verdict.reason:
                logger.error(
                    "task %s: the pre-dispatch hook broke its exit-code contract (ADR-0042): "
                    "%s; recorded as a hard failure",
                    task.id,
                    verdict.reason,
                )
            return _record_pre_dispatch_failure(
                task=task,
                state=state,
                plan=plan,
                queue_dir=queue_dir,
                hook_result=hook_result,
                clock=clock,
                persist_state=persist_state,
                settings_failure_classifier=settings_failure_classifier,
                account=account,
                contract_violation=verdict.reason or None,
            )
        return _record_pre_dispatch_deferral(
            task=task,
            state=state,
            plan=plan,
            queue_dir=queue_dir,
            hook_result=hook_result,
            clock=clock,
            persist_state=persist_state,
            settings_failure_classifier=settings_failure_classifier,
            account=account,
            verdict=verdict,
            hook_started_ns=hook_started_ns,
        )

    # Snapshot HEAD before spawning so the post-run output-evidence
    # gate (ADR-0020) can detect a new commit. Failure here is a
    # warning, not an error — the gate degrades gracefully to checking
    # only sidecar/deliverable evidence. The running state records it,
    # so a supervisor that adopts or finalizes this attempt after a
    # restart (ADR-0025) can apply the same gates.
    try:
        git_user = _git_user(backend, linux_user)
        pre_sha = _snapshot_pre_dispatch_sha(task.working_dir, git_user=git_user)
        argv, resolved_add_dirs = _task_spawn(
            task,
            plan,
            queue_dir,
            settings_dispatch=settings_dispatch,
            claude_executable=claude_executable,
            claude_config_dir=claude_config_dir,
            sudo_prefix=sudo_prefix,
            backend=backend,
            account=account,
            backend_settings=backend_settings,
            resolution=resolution,
            linux_user=linux_user,
        )
    except Exception as exc:
        return _defer_unstartable(unstartable, exc)
    return _Prepared(
        pre_sha=pre_sha,
        argv=argv,
        add_dirs=resolved_add_dirs,
        git_user=git_user,
        spawn_env=spawn_env,
        secret_stdin=secret_stdin,
        unstartable=unstartable,
        task=task,
        workspace=workspace,
        source_working_dir=source_working_dir,
        worker_tmpdir=worker_tmpdir,
    )


def _finish_attempt(
    *,
    task: Task,
    plan: SpawnPlan,
    new_state: TaskState,
    started_at: datetime,
    finished_at: datetime,
    summary: StreamSummary,
    cap_violation: caps_mod.CapViolation | None,
    exit_code: int,
    stderr_tail: str,
    pid: int | None,
    stopped_for: Exception | None,
    backend: Backend,
    pushed: str | None = None,
    lease_end: str | None = None,
    claude_config_dir: str,
    account: str | None,
    backend_settings: Settings | None,
    queue_dir: Path,
    settings_failure_classifier: FailureClassifierSettings | None,
    settings_dispatch: DispatchSettings | None,
    settings_hooks: HookSettings,
    git_user: str | None,
    linux_user: str | None,
    clock: Clock,
    pre_sha: str | None,
    alive_monitor: _DispatcherAliveMonitor | None,
    source_working_dir: Path | None,
    worker_tmpdir: Path | None = None,
) -> DispatchOutcome:
    """Record an attempt whose worker has exited: its run, the guard check, the
    output-evidence gates, an open sidecar, the final write and the post-dispatch hook.

    ``pid`` is the worker's, or ``None`` for one an agent ran (ADR-0048), whose task no
    reaper parks; ``pushed`` is then the commit the agent pushed, which the
    output-evidence gate counts as pushed, and ``lease_end`` why its lease ended with
    no outcome from the worker, which fails the run as :data:`LEASE_ENDED_STOP_REASON`
    unless a cap was reached first (the cap's stop ended it then) or the dispatch loop
    raised (``stopped_for``: its stop ended it).
    ``alive_monitor`` ``None`` keeps no state (``persist_state=False``).
    ``task`` carries the workspace the attempt ran in, and ``source_working_dir`` is
    the task's own ``working_dir``, which the post-dispatch hook is told.
    """
    run_record = _build_run_record(
        task_id=task.id,
        attempt=new_state.attempts,
        started_at=started_at,
        finished_at=finished_at,
        plan=plan,
        summary=summary,
        cap_violation=cap_violation,
        process_exit_code=exit_code,
        stderr_tail=stderr_tail,
        account=account,
        pid=pid,
    )
    run_record = _name_loop_error(run_record, stopped_for, summary)
    if (
        lease_end is not None
        and summary.final_result is None
        and cap_violation is None
        # A loop that raised asked for the stop: its error says why (_name_loop_error).
        and stopped_for is None
    ):
        run_record = run_record.model_copy(
            update={"stop_reason": LEASE_ENDED_STOP_REASON, "error": lease_end}
        )

    # The backend's check that the guard the worker ran under is as it was built
    # (ADR-0045 §8). A worker that changed it ran its later tool calls under another
    # guard: the run fails with the reason and the account takes no more tasks until
    # the operator clears the pause.
    run_record = _after_run(
        backend,
        config_dir=claude_config_dir,
        account=account,
        backend_settings=backend_settings,
        run_record=run_record,
        task_id=task.id,
        queue_dir=queue_dir,
        linux_user=linux_user,
    )

    # Detect open sidecar once and thread it through finalization. The
    # output-evidence gate (ADR-0020) consults it when deciding whether
    # a clean exit really produced anything; the awaiting_sidecar
    # override below uses the same answer.
    has_open_sidecar = any(tid == task.id for tid, _seq, _path in list_open_sidecars(queue_dir))

    final_state, run_record = _finalize_state(
        prior=new_state,
        plan=plan,
        task=task,
        run=run_record,
        summary=summary,
        cap_violation=cap_violation,
        settings_failure_classifier=settings_failure_classifier,
        pre_sha=pre_sha,
        has_open_sidecar=has_open_sidecar,
        queue_dir=queue_dir,
        settings_dispatch=settings_dispatch,
        git_user=git_user,
        clock=clock,
        pushed=pushed,
        # Every attempt recorded here started a worker, its own or an agent's.
        started=True,
        pool=None if backend_settings is None else backend_settings.pool_of(account),
    )

    if has_open_sidecar:
        final_state = _apply_open_sidecar(
            final_state,
            task=task,
            pre_sha=pre_sha,
            settings_failure_classifier=settings_failure_classifier,
        )

    # The hook gets this attempt's session whoever records the attempt.
    attempt_session_id = final_state.session_id
    if alive_monitor is not None:
        # A reaper may have recorded the attempt while the worker ran (a
        # stuck sleep loop it killed, say). Its record wins, as on the
        # adopted path, but a park of this worker gives way to its run.
        # The monitor ticks until this write (``record_final``), so a
        # reaper does not take the time spent since the worker exited for
        # silence. It is there exactly when ``persist_state`` is.
        recorded = final_state
        final_state, _wrote = alive_monitor.record_final(
            lambda: _write_unless_finalized(
                recorded, state_path_for(queue_dir, task.id), worker_pid=pid, record=True
            )
        )

    _run_post_dispatch_hook(
        settings_hooks,
        task,
        attempt=run_record.attempt,
        session_id=attempt_session_id,
        backend=backend.name,
        account=account,
        linux_user=linux_user,
        # What the attempt asked for, which its running state holds.
        model=new_state.model,
        source_working_dir=source_working_dir,
    )

    if worker_tmpdir is not None and linux_user:
        remove_worker_tmpdir(linux_user, worker_tmpdir)

    return DispatchOutcome(
        run_record=run_record,
        new_state=final_state,
        summary=summary,
    )


@dataclass(frozen=True)
class _Ask:
    """What an attempt asks its backend for (ADR-0046): the tier, if any, and the model
    and effort, and how the backend serves them (``resolution``)."""

    tier: str | None
    model: str
    effort: str
    resolution: ModelResolution


def _ask(
    task: Task, asked: Serving | None, resolution: ModelResolution | None, backend: Backend
) -> _Ask:
    """The attempt's ask: what ``asked`` (the row that serves the task's tier) asks for,
    else the task's own model (or the default) and effort. ``resolution`` defaults to the
    ask itself. Both differences, a tier served by a model and a backend serving a model
    as another, are logged."""
    if asked is not None:
        tier, model, effort = asked.tier, asked.ask.model, asked.ask.effort
    else:
        tier, model, effort = None, task.model or DEFAULT_MODEL, task.effort
    resolution = resolution if resolution is not None else ModelResolution(model, effort)
    if tier is not None:
        logger.info(
            "task %s: tier %r is served by model %r at effort %r on the %s backend",
            task.id,
            tier,
            model,
            effort,
            backend.name,
        )
    if (resolution.model, resolution.effort) != (model, effort):
        logger.info(
            "task %s: the %s backend serves model %r at effort %r as model %r at effort %r",
            task.id,
            backend.name,
            model,
            effort,
            resolution.model,
            resolution.effort,
        )
    return _Ask(tier, model, effort, resolution)


def _running_state(
    state: TaskState,
    *,
    started_at: datetime,
    pre_sha: str | None,
    backend: Backend,
    ask: _Ask,
    workspace: Path | None,
) -> TaskState:
    """``state`` as an attempt starting at ``started_at`` writes it: ``running``, one
    more attempt, what it asks for, the backend's ``workspace`` it runs in (``None``:
    the task's own ``working_dir``), and no worker or log on record yet."""
    return state.model_copy(
        update={
            "status": "running",
            "attempts": state.attempts + 1,
            "last_started_at": started_at,
            "pre_dispatch_sha": pre_sha,
            # What reads this worker's stream if the supervisor restarts. Only a
            # backend other than claude is written (``queue.schema.TaskState.backend``).
            "backend": None if backend.name == "claude" else backend.name,
            # What the attempt asked the backend for, copied into its run record and,
            # when it makes a session, into the session's (ADR-0046 section 4).
            "tier": ask.tier,
            "model": ask.model,
            "effort": ask.effort,
            "workspace": None if workspace is None else str(workspace),
            # A state demoted at a restart keeps its old worker's pid and
            # log. Until this attempt's own are recorded, the state must not
            # point at that worker.
            "pid": None,
            "log_path": None,
            # The task is dispatching, so any deferral has ended. A worker
            # that then fails to start defers from the prior state, which keeps
            # the count of deferrals in a row and the turn-back marks.
            "deferral_count": 0,
            "deferred_reason": None,
            "next_eligible_at": None,
            "consecutive_hook_deferrals": 0,
            "last_turned_back_at": None,
            "hold": None,
        }
    )


def dispatch(
    *,
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    queue_dir: Path,
    clock: Clock,
    settings_caps: TaskCapsSettings,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None = None,
    settings_dispatch: DispatchSettings | None = None,
    claude_executable: str = "claude",
    claude_config_dir: str = "",
    linux_user: str | None = None,
    account: str | None = None,
    persist_state: bool = True,
    adopt_workers: bool = False,
    spawn_gate: SpawnGate | None = None,
    on_park: Callable[[TaskState, str], None] | None = None,
    backend: Backend,
    backend_settings: Settings | None = None,
    resolution: ModelResolution | None = None,
    asked: Serving | None = None,
) -> DispatchOutcome:
    """Run one attempt for ``task`` and return the resulting state delta.

    ``backend_settings`` is the merged settings, for a backend whose argv depends
    on its own table or model rows; ``claude`` ignores it.

    ``asked`` is what the account serves of the task's request (ADR-0046): the tier and
    the row's model and effort, recorded on the state and the run. ``None``: the task's
    own model (or :data:`queue.schema.DEFAULT_MODEL`) and effort.

    ``backend`` is the agent CLI the account runs (ADR-0045). ``resolution`` is how that
    backend serves the task's (model, effort)
    (:meth:`backends.base.Backend.resolve_model`), which the worker is
    started with and the log names when it differs from the task's; ``None`` is
    the task's own pair. ``claude_executable`` and ``claude_config_dir`` keep their names
    and mean the backend's executable and the account's state root.

    Side effects (when ``persist_state=True``, the default):

    * Writes pre-run state with ``status="running"``, unless the state on
      disk is no longer ``state``: then :class:`StartRefused` is raised, with
      nothing written and no worker started (:func:`_write_start_state`).
    * Writes the session id and its host account into the running state
      as soon as claude reports a new one, so a re-dispatch after a
      supervisor that died mid-run resumes the session.
    * Writes post-run state with appended :class:`RunRecord`, updated
      ``status``, and refreshed ``session_id``, unless a reaper recorded
      the attempt while the worker ran: its record stands, as on the
      adopted path, except a park of this same worker
      (:func:`_write_unless_finalized`).
    * When the worker cannot be started (no ``claude`` binary,
      :func:`_account_spawn`'s and :func:`_task_spawn`'s checks, or opening the log files or
      ``Popen`` raising), writes ``deferred`` instead, from ``state`` as
      it was, and returns that outcome (:func:`_defer_unstartable`); no
      attempt is counted.
    * When the dispatch loop raises (a bug, a clock step, a cap kill that
      cannot confirm the worker died) or its monitor thread cannot start,
      stops the worker rather than leave it unwatched, and records the
      run: failed with :data:`DISPATCH_LOOP_ERROR_STOP_REASON` when the
      stop ended it mid-run; killed by the cap when the loop raised from
      that cap's kill; and the worker's own record when it had written
      its terminal result or exited on its own. A worker that cannot be
      stopped may still run, so no run is recorded: the task is parked
      ``possibly_hung`` with its pid (:func:`park_live_worker`), unless
      another writer recorded the attempt first, the park goes to
      ``on_park``, and :class:`DispatchError` is raised.

    The supervisor wraps this call with the throttling / concurrency
    decisions from :mod:`claude_task_runner.throttle.decision`.

    ``adopt_workers`` (ADR-0025): when True, the worker's stdout/stderr
    are redirected to per-attempt files under
    ``<queue>/.claude_task_runner/logs/<task_id>/`` and the dispatch
    loop tails the stdout file instead of reading a supervisor-owned
    pipe. The stdout log path is persisted to ``TaskState.log_path`` so
    a fresh supervisor can re-tail and *adopt* a still-running worker
    after a restart. When False (the default and the kill-switch path),
    the legacy pipe-backed behaviour is preserved bit-for-bit: pipes,
    drain on stop, demote-on-restart. ``persist_state=False`` (in-memory
    force-dispatch) forces the pipe path regardless, since there is no
    state YAML to record ``log_path`` for an adopter to find.

    ``spawn_gate``: the supervisor's :class:`runner.spawn_gate.SpawnGate`.
    The attempt holds it from just before its log files are opened until
    the worker's pid is on record, so a stopping supervisor waits for
    that, and after the supervisor has closed it a daemon thread starts
    no worker. ``None`` (callers outside the supervisor) skips it.

    ``on_park`` receives the park of a worker this dispatch could not stop
    after its loop failed, with its ``why``, so the supervisor reports it as
    it reports its other parks.
    """
    ask = _ask(task, asked, resolution, backend)
    resolution = ask.resolution
    prepared = _prepare_attempt(
        task=task,
        state=state,
        plan=plan,
        queue_dir=queue_dir,
        clock=clock,
        settings_hooks=settings_hooks,
        settings_failure_classifier=settings_failure_classifier,
        settings_dispatch=settings_dispatch,
        claude_executable=claude_executable,
        claude_config_dir=claude_config_dir,
        linux_user=linux_user,
        account=account,
        persist_state=persist_state,
        backend=backend,
        backend_settings=backend_settings,
        resolution=resolution,
        for_agent=False,
        model=ask.model,
    )
    if isinstance(prepared, DispatchOutcome):
        return prepared
    pre_sha, argv, resolved_add_dirs = prepared.pre_sha, prepared.argv, prepared.add_dirs
    git_user, spawn_env, secret_stdin = prepared.git_user, prepared.spawn_env, prepared.secret_stdin
    unstartable = prepared.unstartable
    task = prepared.task

    started_at = clock.now()
    new_state = _running_state(
        state,
        started_at=started_at,
        pre_sha=pre_sha,
        backend=backend,
        ask=ask,
        workspace=prepared.workspace,
    )
    # ADR-0025: file-backed output. When adoption is on (and we have a
    # state YAML to record the log path on), redirect the worker's
    # stdout/stderr to per-attempt files so the worker is independent of
    # the supervisor's pipe lifetime — a supervisor exit can't EPIPE it,
    # and a fresh supervisor can re-tail the log to adopt the still-
    # running worker. ``persist_state=False`` (in-memory force-dispatch)
    # keeps the pipe path because there's no state YAML for an adopter
    # to find ``log_path`` on.
    use_files = adopt_workers and persist_state
    stdout_log_path: Path | None = None
    stderr_log_path: Path | None = None
    stdout_fh: IO[bytes] | None = None
    stderr_fh: IO[bytes] | None = None
    # PIPE for the legacy path, a real file fd for the file-backed path.
    # Keep ``text=True`` in both cases: ``text`` only governs decoding of
    # Popen-created PIPE streams, so it's a no-op for the file fds (the
    # child writes raw bytes through them either way) and lets ``process``
    # stay a uniform ``Popen[str]``.
    stdout_sink: IO[bytes] | int = subprocess.PIPE
    stderr_sink: IO[bytes] | int = subprocess.PIPE

    # From here until the pid is on record, a stopping supervisor waits for
    # this thread (runner.spawn_gate). Once the stop is asked for, the gate
    # refuses instead, before anything is written: the task stays as the
    # dispatch found it, and the next supervisor selects it afresh. Anything
    # that raises before the worker's start below leaves the gate, and puts
    # the state back when the running write was made.
    _enter_spawn_gate(spawn_gate, task.id)
    written = False
    try:
        if persist_state:
            _write_start_state(state, new_state, state_path_for(queue_dir, task.id))
            written = True
        logger.info(
            "[dispatch] task_id=%s model=%s effort=%s attempt=%d add_dirs=%s",
            task.id,
            ask.model,
            ask.effort,
            new_state.attempts,
            _truncate_paths_for_log(resolved_add_dirs),
        )
    except BaseException:
        if written:
            _put_back(state, new_state, state_path_for(queue_dir, task.id))
        if spawn_gate is not None:
            spawn_gate.leave(task.id)
        raise

    tmpdir_created = False
    try:
        if prepared.worker_tmpdir is not None and linux_user:
            create_worker_tmpdir(linux_user, prepared.worker_tmpdir)
            tmpdir_created = True
        if use_files:
            stdout_log_path, stderr_log_path = _attempt_log_paths(
                queue_dir, task.id, new_state.attempts
            )
            # Open in binary write mode: the worker writes here for its whole
            # life and we tail it separately. We hold the write handles only
            # long enough to hand the fds to Popen, then close our copies (in
            # the finally below) — the child keeps its own dup'd fds. A
            # ``with`` block can't express this fd hand-off, hence the noqa.
            stdout_fh = open(stdout_log_path, "wb")  # noqa: SIM115 - fd handed to Popen, closed in finally
            stderr_fh = open(stderr_log_path, "wb")  # noqa: SIM115 - fd handed to Popen, closed in finally
            stdout_sink = stdout_fh
            stderr_sink = stderr_fh
        process = subprocess.Popen(  # caller-controlled
            argv,
            stdout=stdout_sink,
            stderr=stderr_sink,
            text=True,
            # As the file tailer reads: a line that is not UTF-8 is a
            # malformed line, not an exception in the dispatch loop.
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(task.working_dir) if task.working_dir else None,
            env=spawn_env,
            # The pipe the account's secrets are handed over on, when it has any (and the
            # supervisor's own stdin otherwise).
            stdin=subprocess.PIPE if secret_stdin is not None else None,
            # New session ⇒ the subprocess is a process-group leader, so a
            # cap-kill (`_terminate`) can `os.killpg` the whole group and
            # reap children `claude` forked (MCP servers, shelled-out
            # git/Rscript). Without this the children survive as orphans.
            start_new_session=True,
        )
        if secret_stdin is not None:
            _hand_over_secrets(process, secret_stdin)
    except Exception as exc:
        # No worker started: a working_dir that is not there, a log file
        # that cannot be opened (OSError), an argument Popen refuses
        # (ValueError). The deferral replaces the ``running`` write.
        if tmpdir_created and prepared.worker_tmpdir is not None and linux_user:
            remove_worker_tmpdir(linux_user, prepared.worker_tmpdir)
        if spawn_gate is not None:
            spawn_gate.leave(task.id)
        return _defer_unstartable(unstartable, exc, on_disk=new_state)
    except BaseException:
        # No worker started, so there is no pid to wait for.
        if tmpdir_created and prepared.worker_tmpdir is not None and linux_user:
            remove_worker_tmpdir(linux_user, prepared.worker_tmpdir)
        if spawn_gate is not None:
            spawn_gate.leave(task.id)
        raise
    finally:
        # The child has dup'd the fds; our copies are no longer needed.
        # Closing them lets the tailer (and the worker) own the file
        # without us pinning extra descriptors for the whole run.
        if stdout_fh is not None:
            stdout_fh.close()
        if stderr_fh is not None:
            stderr_fh.close()

    # Record the subprocess pid (and, for file-backed runs, the stdout
    # log path) on the TaskState so the supervisor's startup reaper /
    # adopter can find this worker after a restart. The original
    # "status=running" write above didn't carry the pid because Popen
    # hadn't fired yet; do a second atomic write now they're known.
    #
    # A failure here means this attempt is *untrackable*: the reaper
    # can't find the pid to clean up if the supervisor dies ungracefully
    # mid-run. We do NOT abort the dispatch — the subprocess has already
    # been spawned, so raising now would either leak the running child
    # (the very orphan pid-tracking exists to catch) or force us to kill
    # in-flight work over what is usually a transient disk hiccup.
    # Instead escalate to ERROR with an unmistakable UNTRACKED-PID marker
    # so an operator grepping the journal sees that this attempt won't be
    # reapable by pid.
    if persist_state:
        # The spawn identity goes beside the stream log, written before the
        # pid so that a worker whose pid write fails is still identified.
        try:
            write_worker_identity(
                worker_identity_path(queue_dir, task.id, new_state.attempts), process.pid
            )
        except OSError as exc:
            logger.warning(
                "task %s: could not record worker pid=%s's spawn identity (%s); its "
                "probe falls back to its start time",
                task.id,
                process.pid,
                exc,
            )
        try:
            # log_path is always written, None for a pipe-backed worker:
            # the worker probe compares a recorded log with the pid's
            # stdout, so an earlier attempt's log must not stay on record.
            pid_update: dict[str, object] = {
                "pid": process.pid,
                "log_path": str(stdout_log_path) if stdout_log_path is not None else None,
            }
            started_state = new_state
            new_state = new_state.model_copy(update=pid_update)
            _write_dispatch_state(
                started_state,
                new_state,
                state_path_for(queue_dir, task.id),
                f"its worker pid={process.pid}",
            )
        except Exception as exc:
            logger.error(
                "task %s: UNTRACKED-PID — failed to persist pid=%s for reap "
                "tracking (%s); dispatch continues but this attempt is not "
                "pid-reapable if the supervisor dies ungracefully",
                task.id,
                process.pid,
                exc,
            )
    if spawn_gate is not None:
        spawn_gate.leave(task.id)

    # Persist heartbeats into the running-state YAML so the
    # supervisor's per-tick silent-orphan reaper sees fresh liveness.
    # The dispatcher's in-process kill check is event-driven and is
    # blind to a subprocess that wedges with zero events (the
    # 2026-06-12 ``frompeople-680-yu_2017`` zombie pattern); the
    # YAML-mediated reaper is the steady-state safety net.
    #
    # Two writers share the state YAML for the duration of the dispatch
    # loop:
    #
    # 1. ``heartbeat_persist_fn`` (in-loop, fires on stream-json events)
    #    updates ``last_heartbeat_at``.
    # 2. The dispatcher-alive monitor thread (below) updates
    #    ``dispatcher_alive_at`` on a fixed cadence regardless of events.
    #
    # The state lock serializes the read-modify-write so neither writer
    # clobbers the other's field. Both update the state ``_RunningWrites``
    # holds (the local source of truth) and atomic-write the YAML, but only while the YAML
    # still says ``running``: once a reaper has moved the task off it,
    # they stand down rather than write it back (``_write_running``).
    #
    # Only persist when ``persist_state`` is True — the dispatch
    # function's normal path. When the caller has opted into in-memory
    # mode (e.g. force_dispatch) there is no state YAML to update and
    # the reaper does not look for them.
    heartbeat_persist_fn: Callable[[datetime], None] | None
    alive_monitor: _DispatcherAliveMonitor | None
    writes: _RunningWrites | None = None
    if persist_state:
        writes = _RunningWrites(new_state, state_path_for(queue_dir, task.id), account=account)
        heartbeat_persist_fn = writes.heartbeat
        session_persist_fn: Callable[[str], None] | None = writes.session
        alive_monitor = _DispatcherAliveMonitor(
            persist_fn=writes.alive,
            clock=clock,
            interval_s=settings_caps.dispatcher_alive_write_interval_s,
            task_id=task.id,
        )
    else:
        heartbeat_persist_fn = None
        session_persist_fn = None
        alive_monitor = None

    def _current() -> TaskState:
        return writes.state if writes is not None else new_state

    # Build the line source + terminate callback for the loop. Both
    # owned paths kill via the live Popen group; only the source of
    # lines differs (a file tailer when file-backed, the stdout pipe
    # otherwise). The terminate is wrapped so the loop stays oblivious
    # to whether it's reading a pipe or a file (ADR-0025).
    lines: Iterable[str | None]
    pipe_lines: _PipeLines | None = None
    if use_files:
        assert stdout_log_path is not None
        lines = tail_lines(
            stdout_log_path, alive=lambda: process.poll() is None, tick_s=_CAP_TICK_S
        )
    else:
        assert process.stdout is not None
        lines = pipe_lines = _PipeLines(process.stdout, tick_s=_CAP_TICK_S)

    def _terminate_owned() -> None:
        _terminate(process, linux_user=linux_user)

    summary = StreamSummary()
    cap_kill = _CapKill()
    loop_error: Exception | None = None
    try:
        try:
            if alive_monitor is not None:
                alive_monitor.start()
            _dispatch_loop(
                lines=lines,
                terminate=_terminate_owned,
                settings_caps=settings_caps,
                clock=clock,
                task=task,
                started_at=started_at,
                heartbeat_persist_fn=heartbeat_persist_fn,
                summary=summary,
                cap_kill=cap_kill,
                session_persist_fn=session_persist_fn,
                parse=backend.parse_lines,
            )
        except Exception as exc:
            # Escaping here would leave the worker running unsupervised and its
            # task "running" with no run recorded. Stop the worker and record
            # the attempt below, or park a worker that cannot be stopped.
            loop_error = exc
        cap_violation = cap_kill.violation

        # The loop's exception, when the stop after it ended the worker mid-run.
        stopped_for: Exception | None = None
        if loop_error is not None:
            after = _stop_after_loop_error(
                task.id,
                process.pid,
                loop_error,
                stop=_terminate_owned,
                gone=lambda: process.poll() is not None,
            )
            if after is _AfterLoopError.RUNNING:
                # No tick may write the running state back over the park.
                if alive_monitor is not None:
                    alive_monitor.stop()
                outcome = "is not parked: this dispatch keeps no state"
                if persist_state:
                    outcome = _park_unstopped_worker(
                        _current(), state_path_for(queue_dir, task.id), process.pid, on_park
                    )
                raise _unstopped_after_loop_error(
                    task.id, process.pid, loop_error, outcome=outcome
                ) from loop_error
            if after is _AfterLoopError.STOPPED:
                stopped_for = loop_error

        # The worker has exited, or is being drained after a stop: the tick
        # goes on while the run is recorded, for RECORD_TICK_LIMIT_S at most.
        if alive_monitor is not None:
            alive_monitor.worker_exited()

        # Drain remaining output and stderr. If the process won't finish
        # within the grace period, SIGKILL its whole group (so any forked
        # children die too) and drain again. `_signal_group` logs rather
        # than swallowing an OSError, so a kill that races the process
        # exiting is still surfaced.
        if use_files:
            # File-backed: there are no pipes to ``communicate`` over. Wait
            # for the worker (it writes its own log files), SIGKILL the
            # group on timeout. The tailer has already drained the stdout
            # file up to the worker's exit; any final bytes are re-read from
            # the file below. The stderr tail comes from the stderr file.
            assert stdout_log_path is not None
            assert stderr_log_path is not None
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _signal_group(process, signal.SIGKILL)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    logger.error(
                        "task %s: worker pid=%s did not exit after SIGKILL; finalizing anyway",
                        task.id,
                        process.pid,
                    )
            # Re-read the complete stdout log into a FRESH summary so the
            # result reflects every event the worker wrote — the live tailer
            # stops the instant the worker exits and can miss the very last
            # flush. Reparsing the whole file into a new ``StreamSummary``
            # (rather than appending to the loop's) keeps cumulative usage
            # counted exactly once.
            summary = _reparse_stdout_file(stdout_log_path, backend.parse_lines)
            stderr_tail = _read_stderr_tail(stderr_log_path)
        else:
            if loop_error is None and process.returncode is None:
                try:
                    stdout_remainder, stderr = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    _signal_group(process, signal.SIGKILL)
                    stdout_remainder, stderr = process.communicate()
            else:
                # A loop error's stop, or a cap kill's wait, has reaped the
                # worker: communicate()'s timeout path would signal nothing by its
                # pid and then wait on a process still holding a pipe for as long
                # as it runs.
                stdout_remainder, stderr = _drain_pipes(process, task_id=task.id, timeout_s=10)
            # The pipe reader's own read-ahead: lines it read and the loop never took.
            assert pipe_lines is not None
            stdout_remainder = pipe_lines.unread() + (stdout_remainder or "")

            # Re-parse any remainder lines. parse_lines updates `summary`
            # (cumulative usage, session id, final result) as a side effect;
            # we iterate purely to drive that aggregation. Per-event handling
            # (heartbeat persist, cap/silence checks) is intentionally NOT
            # repeated here — the subprocess has already exited, so there is
            # nothing left to kill and the heartbeat is about to be
            # overwritten by `_finalize_state`. Remainder parsing is
            # stats-only.
            if stdout_remainder:
                # Split at newlines only: splitlines() also splits at U+2028 and
                # the other line separators a JSON string may hold unescaped.
                for _ in backend.parse_lines(stdout_remainder.split("\n"), summary=summary):
                    pass
            stderr_tail = (stderr or "")[-500:] if stderr else ""

        finished_at = clock.now()

        return _finish_attempt(
            task=task,
            plan=plan,
            new_state=_current(),
            started_at=started_at,
            finished_at=finished_at,
            summary=summary,
            cap_violation=cap_violation,
            exit_code=process.returncode if process.returncode is not None else -1,
            stderr_tail=stderr_tail,
            pid=process.pid,
            stopped_for=stopped_for,
            backend=backend,
            claude_config_dir=claude_config_dir,
            account=account,
            backend_settings=backend_settings,
            queue_dir=queue_dir,
            settings_failure_classifier=settings_failure_classifier,
            settings_dispatch=settings_dispatch,
            settings_hooks=settings_hooks,
            git_user=git_user,
            linux_user=linux_user,
            clock=clock,
            pre_sha=pre_sha,
            alive_monitor=alive_monitor,
            source_working_dir=prepared.source_working_dir,
            worker_tmpdir=prepared.worker_tmpdir,
        )
    finally:
        # Every way out of the dispatch stops the ticks; after a
        # ``record_final`` or a stop above, this does nothing.
        if alive_monitor is not None:
            alive_monitor.stop()


def adopt_worker(
    *,
    task: Task,
    state: TaskState,
    queue_dir: Path,
    clock: Clock,
    settings_caps: TaskCapsSettings,
    settings_dispatch: DispatchSettings,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None = None,
    account: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_park: Callable[[TaskState, str], None] | None = None,
    backend: Backend,
    linux_user: str | None,
    claude_config_dir: str,
    backend_settings: Settings | None,
) -> DispatchOutcome:
    """Monitor a worker this supervisor did NOT spawn, to completion.

    ``linux_user`` is the account's: a worker run as another user is stopped, when it must
    be, as that user too (:func:`_stop_group_as_user`).

    ``backend`` is the one that wrote the worker's stream log; it reads the log back.

    ADR-0025 startup adoption. Given a ``state`` that is ``"running"``
    with a live ``pid`` and a present ``log_path``, this re-attaches to
    the orphaned ``claude --print`` worker without a ``Popen``:

    * liveness is :func:`probe_worker`: the pid exists and is still this
      attempt's worker, not a process that was given the pid after the
      worker exited;
    * the recorded stdout log is tailed via :func:`tail_lines` and fed
      through the SAME :func:`_dispatch_loop` as an owned worker, so the
      per-event cap / heartbeat / silence enforcement is identical. The
      lines already in the log are the loop's backlog
      (:func:`_log_backlog`): they fill the summary and meet the caps but
      stamp no heartbeat, so the state keeps the heartbeat the last
      supervisor wrote, and the silence the kill measures runs from the
      log's last write;
    * a cap/silence KILL terminates the worker by pid
      (:func:`_terminate_by_pid` → ``killpg``);
    * the heartbeat + ``dispatcher_alive_at`` are refreshed on the state
      YAML while tailing, so the per-tick reaper sees HEALTHY and never
      demotes the adopted task out from under us. Should a reaper move the
      task off ``running`` all the same, the refreshes stop rather than
      write it back (:func:`_write_running`).

    On completion (the pid is gone) the outcome is **inferred** from the
    terminal stream-json ``result`` event captured in the
    :class:`StreamSummary` — there is no ``returncode`` for a process we
    did not fork. If the pid vanished with no terminal result event the
    run is finalized as failed (the worker crashed mid-run). The
    finalize re-reads the on-disk status immediately before writing and
    stands down if a concurrent reaper already moved the task off
    ``"running"`` (the :func:`_demote_if_still_running` race guard),
    mirroring the reaper's own TOCTOU mitigation so neither clobbers the
    other.

    When the monitor's loop raises, or its monitor thread cannot start,
    the worker is stopped through the identity-checked kill and the run
    recorded as :func:`dispatch` records it. A worker that cannot be
    stopped is parked ``possibly_hung`` with its pid, under the same
    guard, so a reaper's record stands, and :class:`DispatchError` is
    raised.

    ``settings_dispatch`` and ``settings_hooks`` are required, not
    defaulted: the finalize applies the owned path's gates with them (see
    :func:`_finalize_adopted`), and a caller that leaves one out must fail
    rather than silently skip a gate.

    ``on_park`` receives the park of a worker this monitor could not stop
    after its loop failed, with its ``why``, so the supervisor reports it
    as it reports its other parks.
    """
    started_at = state.last_started_at if state.last_started_at is not None else clock.now()
    log_path = Path(state.log_path) if state.log_path is not None else None
    pid = state.pid

    if pid is None or log_path is None:
        # Defensive: the caller (startup adoption) only adopts tasks with
        # both fields present. If we somehow get here, finalize as a
        # crash so the task isn't left stuck "running".
        logger.warning(
            "adopt_worker: task %s missing pid/log_path (pid=%s log_path=%s); "
            "finalizing as crashed",
            task.id,
            pid,
            log_path,
        )
        return _finalize_adopted(
            task=task,
            prior=state,
            summary=StreamSummary(),
            cap_violation=None,
            started_at=started_at,
            finished_at=clock.now(),
            stderr_tail="",
            account=account,
            queue_dir=queue_dir,
            settings_failure_classifier=settings_failure_classifier,
            settings_dispatch=settings_dispatch,
            settings_hooks=settings_hooks,
            backend=backend,
            linux_user=linux_user,
            claude_config_dir=claude_config_dir,
            backend_settings=backend_settings,
            clock=clock,
        )

    logger.info(
        "[adopt] task_id=%s pid=%s log=%s attempt=%d",
        task.id,
        pid,
        log_path,
        state.attempts,
    )

    # The same running-state writes as dispatch()'s (_RunningWrites).
    state_path = state_path_for(queue_dir, task.id)
    writes = _RunningWrites(state, state_path, account=account)

    alive_monitor = _DispatcherAliveMonitor(
        persist_fn=writes.alive,
        clock=clock,
        interval_s=settings_caps.dispatcher_alive_write_interval_s,
        task_id=task.id,
    )

    def _alive() -> bool:
        return probe_recorded_worker(state, queue_dir) is WorkerProbe.ALIVE

    def _terminate_adopted() -> None:
        # The pid may have passed to another process since the last poll.
        if _alive():
            _terminate_by_pid(pid, alive=_alive, sleep_fn=sleep_fn, linux_user=linux_user)

    cap_kill = _CapKill()
    loop_error: Exception | None = None
    try:
        try:
            alive_monitor.start()
            # The log so far is the worker's past: no heartbeat, and the silence
            # the kill measures runs from its last write, not from this restart.
            backlog, backlog_end = _log_backlog(log_path)
            _dispatch_loop(
                lines=tail_lines(
                    log_path,
                    alive=_alive,
                    sleep_fn=sleep_fn,
                    tick_s=_CAP_TICK_S,
                    start_offset=backlog_end,
                ),
                terminate=_terminate_adopted,
                settings_caps=settings_caps,
                clock=clock,
                task=task,
                started_at=started_at,
                heartbeat_persist_fn=writes.heartbeat,
                cap_kill=cap_kill,
                session_persist_fn=writes.session,
                parse=backend.parse_lines,
                backlog=backlog,
                backlog_written_at=_last_log_write_at(
                    log_path,
                    started_at=started_at,
                    now=clock.now(),
                    consequence="counting its silence from now",
                ),
            )
        except Exception as exc:
            # As in dispatch(): escaping here would leave the worker unwatched
            # and its task "running" until the next restart. The stop goes
            # through the identity-checked kill, so a pid now held by another
            # process is never signalled.
            loop_error = exc
        cap_violation = cap_kill.violation

        # The loop's exception, when the stop after it ended the worker mid-run.
        stopped_for: Exception | None = None
        if loop_error is not None:
            after = _stop_after_loop_error(
                task.id, pid, loop_error, stop=_terminate_adopted, gone=lambda: not _alive()
            )
            if after is _AfterLoopError.RUNNING:
                # No tick may write the running state back over the park.
                alive_monitor.stop()
                outcome = _park_unstopped_worker(writes.state, state_path, pid, on_park)
                raise _unstopped_after_loop_error(
                    task.id, pid, loop_error, outcome=outcome
                ) from loop_error
            if after is _AfterLoopError.STOPPED:
                stopped_for = loop_error

        # The worker is gone: the tick goes on while the run is recorded, for
        # RECORD_TICK_LIMIT_S at most.
        alive_monitor.worker_exited()

        # The tailer exits once the pid is gone; re-read the full log so the
        # summary reflects the worker's final flush (the live tailer may stop
        # one read short of the terminal result event).
        summary = _reparse_stdout_file(log_path, backend.parse_lines)
        stderr_tail = _read_stderr_tail(_stderr_path_for_stdout_log(log_path))
        finished_at = clock.now()

        return _finalize_adopted(
            task=task,
            prior=writes.state,
            summary=summary,
            cap_violation=cap_violation,
            started_at=started_at,
            finished_at=finished_at,
            stderr_tail=stderr_tail,
            account=account,
            queue_dir=queue_dir,
            settings_failure_classifier=settings_failure_classifier,
            settings_dispatch=settings_dispatch,
            settings_hooks=settings_hooks,
            backend=backend,
            linux_user=linux_user,
            claude_config_dir=claude_config_dir,
            backend_settings=backend_settings,
            clock=clock,
            loop_error=stopped_for,
            alive_monitor=alive_monitor,
        )
    finally:
        # Every way out stops the ticks; after the final write's
        # ``record_final`` or the stop above, this does nothing.
        alive_monitor.stop()


def finalize_exited_worker(
    *,
    task: Task,
    state: TaskState,
    queue_dir: Path,
    clock: Clock,
    settings_dispatch: DispatchSettings,
    settings_hooks: HookSettings,
    settings_failure_classifier: FailureClassifierSettings | None = None,
    account: str | None = None,
    require_result: bool = True,
    cap_violation: caps_mod.CapViolation | None = None,
    backend: Backend,
    linux_user: str | None,
    claude_config_dir: str,
    backend_settings: Settings | None,
) -> DispatchOutcome | None:
    """Record the run of a file-backed worker that exited with no supervisor watching.

    ``backend`` is the one that wrote the worker's stream log; it reads the log back.

    ADR-0025 startup adoption covers a worker that is still alive when the
    next supervisor starts. A worker can also *finish* in the restart gap:
    its task is still ``"running"`` on disk and its pid is gone, but its
    stream log ends with the terminal ``result`` event. That log is the
    evidence :func:`adopt_worker` finalizes from once an adopted pid
    disappears, so this re-parses it and finalizes through
    :func:`_finalize_adopted`: the same RunRecord, the same classification
    (a success or error result, the ADR-0020 output gate, an open sidecar)
    and the same recheck guard against a concurrent writer.

    Returns ``None`` and writes nothing when the log holds no terminal
    ``result`` event. That worker crashed or was killed mid-run, and the
    startup reaper and ``reconcile_orphans`` handle it as they always have.
    With ``require_result=False``, for a worker parked by
    :func:`park_live_worker` (no later pass handles a parked task), such a
    run is recorded as a crash instead, as :func:`adopt_worker` records a
    worker whose pid vanished; a worker with no log (pipe-backed) is
    recorded the same way. ``cap_violation`` records a worker the caller
    stopped at its cap as killed by that cap.

    The caller has established that ``state.pid`` is dead, so nothing here
    signals or waits on a process. It applies no cap itself: a caller that
    stopped the worker at its cap passes ``cap_violation``.
    """
    log_path = Path(state.log_path) if state.log_path is not None else None
    summary = (
        _reparse_stdout_file(log_path, backend.parse_lines)
        if log_path is not None
        else StreamSummary()
    )
    if require_result and summary.final_result is None:
        return None

    now = clock.now()
    started_at = state.last_started_at if state.last_started_at is not None else now
    return _finalize_adopted(
        task=task,
        prior=state,
        summary=summary,
        cap_violation=cap_violation,
        started_at=started_at,
        finished_at=(
            _last_log_write_at(
                log_path,
                started_at=started_at,
                now=now,
                consequence="dating the run that wrote it at now",
            )
            if log_path is not None
            else now
        ),
        stderr_tail=(
            _read_stderr_tail(_stderr_path_for_stdout_log(log_path)) if log_path is not None else ""
        ),
        account=account,
        queue_dir=queue_dir,
        settings_failure_classifier=settings_failure_classifier,
        settings_dispatch=settings_dispatch,
        settings_hooks=settings_hooks,
        backend=backend,
        linux_user=linux_user,
        claude_config_dir=claude_config_dir,
        backend_settings=backend_settings,
        clock=clock,
    )


def _last_log_write_at(
    log_path: Path, *, started_at: datetime, now: datetime, consequence: str
) -> datetime:
    """When the worker last wrote its stdout log: the log's mtime.

    It dates an exited worker's finish, since the terminal ``result`` event
    is the worker's last stdout write, and an adopted worker's last line
    before the restart; ``now`` only dates the restart, which can be hours
    later. The mtime is capped at ``now`` and floored at ``started_at``, the
    floor winning if the two conflict, since a negative duration fails
    RunRecord validation. ``now`` when the log can't be stat'ed, and for an
    mtime no datetime can hold (past year 9999, which tmpfs stores as
    given), as for any mtime after ``now``; ``consequence`` says what that
    means in the WARNING an mtime no datetime can hold gets.
    """
    mtime = file_mtime_utc(log_path, consequence=consequence)
    if mtime is None:
        return now
    return max(started_at, min(mtime, now))


class _RunningWrites:
    """The writes into a running task's state while its worker runs: the heartbeat,
    the dispatcher-alive tick and a new session id.

    :attr:`state` is the local source of truth, written only while the YAML still
    says ``running`` (:func:`_write_running`). One lock serializes the
    read-modify-writes, so the heartbeat and the monitor's tick do not clobber each
    other's field. After :meth:`close` none writes.
    """

    def __init__(self, state: TaskState, state_path: Path, *, account: str | None) -> None:
        self.state = state
        self._state_path = state_path
        self._account = account
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> TaskState:
        """Stop writing, once a write in progress has landed, and return the state on
        disk as the last write left it: what a write that replaces the running state
        (a deferral) compares the file with. A monitor stopped with its tick still
        writing (its join is capped) cannot change the file after this returns. The
        wait is bounded by the write's own lock wait
        (:data:`queue.store.STATE_LOCK_WAIT_S`)."""
        with self._lock:
            self._closed = True
            return self.state

    def heartbeat(self, when: datetime) -> None:
        with self._lock:
            if self._closed:
                return
            self.state = _write_running(self.state, self._state_path, {"last_heartbeat_at": when})

    def alive(self, when: datetime) -> None:
        with self._lock:
            if self._closed:
                return
            self.state = _write_running(self.state, self._state_path, {"dispatcher_alive_at": when})

    def session(self, session_id: str) -> None:
        with self._lock:
            if self._closed:
                return
            if session_id == self.state.session_id:
                return  # a resumed session, already on record
            # A new session is hosted on the account it runs on (ADR-0024), and
            # keeps the backend, model and effort that made it (ADR-0046), as
            # _finalize_state records it at the end.
            self.state = _write_running(
                self.state,
                self._state_path,
                _new_session_fields(self.state, session_id, self._account),
            )


def _write_unless_finalized(
    state: TaskState, state_path: Path, *, worker_pid: int | None, record: bool | None = None
) -> tuple[TaskState, bool]:
    """Persist ``state`` unless another writer recorded the attempt first;
    return what is on disk afterwards, and whether this wrote it.

    The ADR-0025 recheck guard: a per-tick reaper can move the task off
    ``running`` between a verdict and this write, and its record wins.
    The write goes ahead while the task is still ``running`` in this same
    attempt (a later attempt's run is not this write's), parked on
    this same worker (:func:`is_parked_live_worker`, ``worker_pid``) or
    parked silent for this same attempt (:func:`is_silent_park_of`), and
    when the recheck cannot load the file. ``worker_pid`` is given by the
    writes of an attempt's record only: with it None the write goes ahead
    only while the task is ``running``, so a write of the running state
    never turns a park back into a run (:func:`_write_running`). A
    stand-down is logged once per attempt and status, since the
    running-state writes repeat.

    The recheck and the write run under the state file's lock
    (:func:`queue.store.state_write_lock`), which the reaper takes for its
    own recheck and write, so neither lands between the other's. When the
    lock cannot be had, a running-state write is skipped with a WARNING
    (the next tick writes again), and a record of the run is written
    without it, with an ERROR, rather than lost. ``record`` says which this
    write is; ``None`` takes a write with a ``worker_pid`` for a record. A
    worker an agent ran (ADR-0048) has no pid here, so its record says so.
    """
    if record is None:
        record = worker_pid is not None
    with try_state_write_lock(state_path) as exc:
        if exc is not None:
            if not record:
                logger.warning(
                    "task %s: could not lock its state (%s); skipping this write",
                    state.task_id,
                    exc,
                )
                return state, False
            logger.error(
                "task %s: could not lock its state (%s); recording the run without the lock",
                state.task_id,
                exc,
            )
        return _recheck_and_write(state, state_path, worker_pid=worker_pid)


def _enter_spawn_gate(spawn_gate: SpawnGate | None, task_id: str) -> None:
    """Enter ``spawn_gate`` for ``task_id``'s start, or raise :class:`StartRefused`
    when the supervisor is stopping (:class:`runner.spawn_gate.StopRequested`)."""
    if spawn_gate is None:
        return
    try:
        spawn_gate.enter(task_id)
    except StopRequested as exc:
        raise StartRefused(f"{exc}; its state is left as it is") from exc


def _put_back(before: TaskState, on_disk: TaskState, state_path: Path) -> TaskState:
    """Write ``before``, the state a dispatch was handed, over its own ``running``
    write, ``on_disk``, when the attempt did not start after all (the supervisor
    stopped while it was on offer, or something raised before its worker or lease
    began); a state another writer put there meanwhile stands
    (:func:`_write_record_state`). Returns what the file holds afterwards."""
    return _write_record_state(on_disk, before, state_path, "the state it had before its start")


def _write_dispatch_state(seen: TaskState, state: TaskState, state_path: Path, what: str) -> None:
    """Write ``state``, built from ``seen``, the dispatch's own start, under
    the state file's lock (:func:`queue.store.state_write_lock`), so no other
    writer's read and write straddle it. It records ``what`` happened to the
    attempt (its worker's pid), which nothing else records and whose worker
    already runs, so it is written all the same, with an ERROR naming
    ``what``, when the lock is refused, when the file cannot be read again,
    and when another writer changed the state since the start
    (:func:`_changed_since`). An error from the write itself propagates."""
    task_id = state.task_id
    with try_state_write_lock(state_path) as exc:
        if exc is not None:
            logger.error(
                "task %s: could not lock its state (%s); recording %s without the lock",
                task_id,
                exc,
                what,
            )
        else:
            try:
                changed = _changed_since(seen, state_path, what)
            except QueueIOError as load_exc:
                logger.error(
                    "task %s: could not read its state again (%s); recording %s all the same",
                    task_id,
                    load_exc,
                    what,
                )
            else:
                if changed is not None:
                    logger.error(
                        "task %s: its state changed since its start (status %s); recording "
                        "%s over it, since the worker runs",
                        task_id,
                        changed.status,
                        what,
                    )
        write_state_atomic(state, state_path)


def _changed_since(seen: TaskState, state_path: Path, what: str) -> TaskState | None:
    """Read the state file again, under its lock, and return ``None`` while it
    still holds ``seen``, or the state that replaced it.

    The dispatch's policy over :func:`queue.store.recheck_state`: a missing
    file holds ``seen`` when ``seen`` is a new task's empty state; otherwise it
    was removed, and a new task's empty state is returned, which is what no
    file means. A file that does not parse holds ``seen``, logged at WARNING
    as replaced by ``what``: there is nothing in it to keep. A file that
    cannot be read raises its :class:`queue.store.QueueIOError`; the caller
    decides.
    """
    recheck = recheck_state(state_path, seen, missing_as_empty=True)
    if isinstance(recheck.error, QueueIOError):
        raise recheck.error
    if recheck.error is not None:
        logger.warning(
            "task %s: its state does not load (%s); %s replaces it",
            seen.task_id,
            recheck.error,
            what,
        )
        return None
    return None if recheck.same else recheck.current


def _write_start_state(seen: TaskState, new_state: TaskState, state_path: Path) -> None:
    """Write the attempt's start, ``new_state``, built from ``seen``, the state
    the dispatch was handed, only when the file still holds ``seen``.

    Between the read and this write the pre-dispatch hook runs, and an
    operator's ``queue release`` or ``queue restart-fresh``, or another
    writer's park, can land; ``new_state`` would overwrite it. So the file is
    read again under its lock (:func:`queue.store.state_write_lock`,
    :func:`_changed_since`), and a state other than ``seen`` raises
    :class:`StartRefused` with nothing written and no worker started. A lock
    that cannot be had, or a file that cannot be read, refuses the start too,
    since nothing has run yet.
    """
    with try_state_write_lock(state_path) as exc:
        if exc is not None:
            raise StartRefused(
                f"task {seen.task_id}: could not lock its state ({exc}); not started"
            )
        try:
            changed = _changed_since(seen, state_path, "its start")
        except QueueIOError as load_exc:
            raise StartRefused(
                f"task {seen.task_id}: could not read its state again ({load_exc}); not started"
            ) from load_exc
        if changed is not None:
            raise StartRefused(
                f"task {seen.task_id}: its state changed after the dispatch read it; "
                "not started, and the state is left as it is now"
            )
        write_state_atomic(new_state, state_path)


def _write_record_state(
    seen: TaskState, new_state: TaskState, state_path: Path, what: str
) -> TaskState:
    """Write ``what`` happened to an attempt that started no worker (a deferral,
    a failure of the pre-dispatch hook), ``new_state``, only when the file
    still holds ``seen``, and return the state the file holds afterwards.

    ``seen`` is the state on disk when the dispatch decided: the one it was
    handed, or its own ``running`` write when the worker then failed to start.
    The file is read again under its lock (:func:`_changed_since`); a state
    another writer put there meanwhile (an operator's ``queue release`` made
    while the hook ran) stands, is returned, and the record is not written,
    with a WARNING. Nothing else records the attempt, so a lock that cannot be
    had, or a file that cannot be read again, writes the record all the same,
    with an ERROR.
    """
    task_id = seen.task_id
    with try_state_write_lock(state_path) as exc:
        if exc is not None:
            logger.error(
                "task %s: could not lock its state (%s); recording %s without the lock",
                task_id,
                exc,
                what,
            )
        else:
            try:
                changed = _changed_since(seen, state_path, what)
            except QueueIOError as load_exc:
                logger.error(
                    "task %s: could not read its state again (%s); recording %s all the same",
                    task_id,
                    load_exc,
                    what,
                )
                changed = None
            if changed is not None:
                logger.warning(
                    "task %s: its state changed after the dispatch read it; %s is not "
                    "written, and the state is left as it is now",
                    task_id,
                    what,
                )
                return changed
        write_state_atomic(new_state, state_path)
    return new_state


def _recheck_and_write(
    state: TaskState, state_path: Path, *, worker_pid: int | None
) -> tuple[TaskState, bool]:
    """:func:`_write_unless_finalized`'s recheck and write, with or without
    the lock."""
    try:
        current = load_state(state_path)
    except Exception as exc:
        logger.warning(
            "task %s: recheck-load of %s failed (%s); persisting anyway",
            state.task_id,
            state_path,
            exc,
        )
        write_state_atomic(state, state_path)
        return state, True
    if (current.status == "running" and _same_attempt(current, state)) or (
        worker_pid is not None
        and (
            (is_parked_live_worker(current) and current.pid == worker_pid)
            or is_silent_park_of(current, state)
        )
    ):
        if current.status != "running":
            logger.info(
                "task %s: recording attempt %d over its %s park (%s)",
                state.task_id,
                state.attempts,
                current.stop_reason,
                state.status,
            )
        write_state_atomic(state, state_path)
        return state, True
    if first_time("write_unless_finalized", state.task_id, state.attempts, current.status):
        logger.info(
            "task %s: status changed to %s; standing down so the concurrent writer's record wins",
            state.task_id,
            current.status,
        )
    return current, False


def _write_running(state: TaskState, state_path: Path, update: dict[str, object]) -> TaskState:
    """Write a monitor's ``update`` into its task's running ``state``; return
    the state it now holds.

    The heartbeat, the monitor's tick and the session are written while the
    worker runs, from a copy of the state the dispatch started with, which
    says ``running``. Once another writer, such as a reaper marking the task
    ``possibly_hung``, has moved it off ``running``, writing that copy would
    put the task back, so the write stands down and ``state`` comes back
    unchanged (:func:`_write_unless_finalized`, with no worker pid). The
    run's finalize then decides between that record and its own.
    """
    updated = state.model_copy(update=update)
    _on_disk, wrote = _write_unless_finalized(updated, state_path, worker_pid=None)
    return updated if wrote else state


def _finalize_adopted(
    *,
    task: Task,
    prior: TaskState,
    summary: StreamSummary,
    cap_violation: caps_mod.CapViolation | None,
    started_at: datetime,
    finished_at: datetime,
    stderr_tail: str,
    account: str | None,
    queue_dir: Path,
    settings_failure_classifier: FailureClassifierSettings | None,
    settings_dispatch: DispatchSettings,
    settings_hooks: HookSettings,
    backend: Backend,
    linux_user: str | None,
    claude_config_dir: str,
    backend_settings: Settings | None,
    clock: Clock,
    loop_error: Exception | None = None,
    alive_monitor: _DispatcherAliveMonitor | None = None,
) -> DispatchOutcome:
    """Build the RunRecord + persist terminal state for an adopted worker.

    Shared by :func:`adopt_worker` and :func:`finalize_exited_worker` (a
    worker that exited before any supervisor could adopt it). It applies
    the owned path's post-run steps: the ADR-0020 output gate with the
    attempt's recorded ``pre_dispatch_sha``, the ADR-0033 terminal-close
    gate, the ADR-0027 sidecar re-file guard, and the post-dispatch hook.

    Exit code is inferred, not measured: a terminal ``result`` event in
    ``summary`` drives the classification (its ``stop_reason`` / error),
    exactly as the owned path would once ``_build_run_record`` consults
    ``summary.final_result``. With NO terminal result event we pass a
    non-zero ``process_exit_code`` so ``_build_run_record`` records a
    ``process_exit_nonzero`` failure — the correct outcome for a worker
    that vanished mid-run (crash, OOM-kill, or a kill we issued).

    ``alive_monitor`` is the adoption's tick, which stops at the terminal
    write (:meth:`_DispatcherAliveMonitor.record_final`); ``None`` for an
    exited worker, which has none.

    The terminal write uses the same recheck guard as the silent-orphan
    reaper: if the on-disk status is no longer ``"running"`` a concurrent
    reaper finalized first, so we stand down rather than clobber its
    record (ADR-0025 concurrency note). A task parked by
    :func:`park_live_worker` for this same worker is the exception: the
    park only waited for the worker to exit, so its run is recorded.

    The gates look where the attempt ran: the workspace the state records, when its
    backend had one (:meth:`queue.schema.TaskState.in_its_workspace`).
    """
    source_working_dir = task.working_dir
    task = prior.in_its_workspace(task)
    # No terminal result ⇒ infer a crash via a non-zero synthetic exit
    # code so _build_run_record records ``process_exit_nonzero``. A present result
    # event makes the exit code irrelevant (it branches on final_result).
    inferred_exit = 0 if summary.final_result is not None else -1

    # A "running" task always has attempts >= 1 (the dispatch that spawned
    # the worker bumped it). max(1, ...) is a defensive floor so a
    # hand-seeded / legacy state with attempts==0 can't trip RunRecord's
    # ``attempt >= 1`` constraint.
    run_record = _build_run_record(
        task_id=task.id,
        attempt=max(1, prior.attempts),
        started_at=started_at,
        finished_at=finished_at,
        plan=_ADOPT_PLAN,
        summary=summary,
        cap_violation=cap_violation,
        process_exit_code=inferred_exit,
        stderr_tail=stderr_tail,
        account=account,
        # Adopted workers were spawned by a prior supervisor incarnation;
        # the pid we know about is whatever the prior state YAML recorded.
        # Surface it on the run record so the orchestrator's subprocess-
        # leak check can probe it post-finalize, exactly like an owned-path
        # finalization.
        pid=prior.pid,
    )
    run_record = _name_loop_error(run_record, loop_error, summary)
    run_record = _after_run(
        backend,
        config_dir=claude_config_dir,
        account=account,
        backend_settings=backend_settings,
        run_record=run_record,
        task_id=task.id,
        queue_dir=queue_dir,
        linux_user=linux_user,
    )

    has_open_sidecar = any(tid == task.id for tid, _seq, _path in list_open_sidecars(queue_dir))

    # The dispatch that took the pre-dispatch HEAD snapshot is gone; the
    # running state carries it. A state written before that field existed
    # can't show whether a worktree task committed. For one, skip the two
    # gates that would read "unknown" as "no commit": the ADR-0033
    # terminal gate would take a committed, reported run for a skip and
    # write a block row, and the ADR-0027 guard would count its sidecar as
    # no progress.
    pre_sha = prior.pre_dispatch_sha
    commit_evidence_known = task.working_dir is None or pre_sha is not None

    final_state, run_record = _finalize_state(
        prior=prior,
        plan=_ADOPT_PLAN,
        task=task,
        run=run_record,
        summary=summary,
        cap_violation=cap_violation,
        settings_failure_classifier=settings_failure_classifier,
        pre_sha=pre_sha,
        has_open_sidecar=has_open_sidecar,
        queue_dir=queue_dir,
        settings_dispatch=settings_dispatch if commit_evidence_known else None,
        git_user=_git_user(backend, linux_user),
        clock=clock,
        pool=None if backend_settings is None else backend_settings.pool_of(account),
    )

    if has_open_sidecar:
        if commit_evidence_known:
            final_state = _apply_open_sidecar(
                final_state,
                task=task,
                pre_sha=pre_sha,
                settings_failure_classifier=settings_failure_classifier,
            )
        else:
            final_state = final_state.model_copy(update={"status": "awaiting_sidecar"})

    # ``pid``, ``log_path`` and ``pre_dispatch_sha`` are already cleared by
    # ``_finalize_state`` (the attempt has terminated; nothing left to adopt
    # or reap). The hook gets this attempt's session whoever records it.
    attempt_session_id = final_state.session_id

    recorded = final_state

    def _write_final() -> tuple[TaskState, bool]:
        return _write_unless_finalized(
            recorded, state_path_for(queue_dir, task.id), worker_pid=prior.pid
        )

    # An adoption's monitor ticks until this write, as on the owned path.
    final_state, _wrote = (
        alive_monitor.record_final(_write_final) if alive_monitor is not None else _write_final()
    )

    # The worker has exited either way. The owned path runs the hook once
    # its worker exits, even over a reaper's concurrent demotion, so this
    # runs it whether or not the guard stood down.
    _run_post_dispatch_hook(
        settings_hooks,
        task,
        attempt=run_record.attempt,
        session_id=attempt_session_id,
        backend=backend.name,
        account=account,
        linux_user=linux_user,
        model=prior.model,
        source_working_dir=source_working_dir,
    )

    adopted_tmpdir = _resolve_worker_tmpdir_best_effort(
        backend, claude_config_dir, linux_user, task.id, task.working_dir
    )
    if adopted_tmpdir is not None and linux_user:
        remove_worker_tmpdir(linux_user, adopted_tmpdir)

    return DispatchOutcome(
        run_record=run_record,
        new_state=final_state,
        summary=summary,
    )


# A FRESH plan with no session id: adoption must not bump
# ``resume_attempts`` or record a ``resumed_from_session`` (we don't
# know whether the original spawn was a resume, and the session id is
# captured from the log's init event regardless). Shared singleton so
# the adopt path doesn't import SpawnPlan construction at every call.
_ADOPT_PLAN = SpawnPlan(
    strategy=ResumeStrategy.FRESH,
    session_id=None,
    prompt="",
    extra_args=[],
)


_SUCCESS_STOP_REASONS: frozenset[str] = frozenset(
    {
        # Model finished its turn naturally with no caller-imposed cap.
        "end_turn",
        # claude-code wrapper synthesises this for the top-level result
        # event when no specific stop_reason was provided by the API.
        "result",
        # Model emitted a configured stop sequence — this is a clean,
        # API-level "I'm done" signal, semantically equivalent to
        # end_turn from the runner's perspective (the dispatched agent
        # has finished its work and produced its output). Treating
        # stop_sequence as a failure caused the chen_2016 / garonzik_2016
        # / li_2015 false-positive failed-classifications observed live
        # on 2026-05-22/23 — each task had pushed a real commit, written
        # its report, and exited cleanly, but got re-dispatched because
        # the status was "failed".
        "stop_sequence",
    }
)
"""Stop reasons that indicate the dispatched agent finished its work
intentionally. Used by :func:`_finalize_state` and
:func:`_count_trailing_failures` so success classification and
circuit-breaker accounting stay in sync.

Failure-class stop_reasons (not in this set) include:
``max_tokens`` (cap exceeded mid-output), ``tool_use`` (turn handed
back to caller without resolution — should be picked up next tick
via session resume, not classified completed yet), and the runner-
synthesised ``killed_by_cap`` / ``process_exit_nonzero`` /
``no_result`` / ``pre_dispatch_hook_failed`` / ``end_turn_no_output``
(ADR-0020 evidence gate) / ``dispatch_loop_error``."""


def _new_session_fields(
    running: TaskState, session_id: str, account: str | None
) -> dict[str, object]:
    """The state fields that record a new session ``session_id`` made by the worker
    ``running`` records, on ``account``: its host account (ADR-0024) and the backend,
    model and effort that made it (ADR-0046 section 4)."""
    return {
        "session_id": session_id,
        "session_account": account,
        "session_backend": running.backend or "claude",
        "session_model": running.model,
        "session_effort": running.effort,
    }


def _count_trailing_failures(runs: list[RunRecord]) -> int:
    """Count consecutive failure RunRecords at the tail of ``runs``.

    A success interleaves the failure run and resets the count. The
    most recent run is the last element of ``runs``.

    Mirrors the criteria in `_finalize_state` for "completed" via the
    shared :data:`_SUCCESS_STOP_REASONS` set: empty error AND a clean
    stop_reason. Anything else is a failure for circuit-breaker
    accounting purposes, except a run its provider refused
    (:data:`PROVIDER_REFUSED_STOP_REASON`), which is passed over: it neither
    counts nor resets the count.
    """
    n = 0
    for record in reversed(runs):
        if record.stop_reason == PROVIDER_REFUSED_STOP_REASON:
            # A provider's refusal says nothing of the task: routing sends it elsewhere.
            continue
        is_success = record.error is None and record.stop_reason in _SUCCESS_STOP_REASONS
        if is_success:
            break
        n += 1
    return n


def _finalize_state(
    *,
    prior: TaskState,
    plan: SpawnPlan,
    run: RunRecord,
    summary: StreamSummary,
    cap_violation: caps_mod.CapViolation | None,
    settings_failure_classifier: FailureClassifierSettings | None = None,
    task: Task | None = None,
    pre_sha: str | None = None,
    has_open_sidecar: bool = False,
    queue_dir: Path | None = None,
    settings_dispatch: DispatchSettings | None = None,
    git_user: str | None = None,
    clock: Clock | None = None,
    pushed: str | None = None,
    started: bool | None = None,
    pool: str | None = None,
) -> tuple[TaskState, RunRecord]:
    """Apply a RunRecord to a TaskState, returning the post-attempt state
    and the (possibly amended) RunRecord.

    A run whose provider refused it (``summary.final_result.provider_refusal``)
    is recorded as :data:`PROVIDER_REFUSED_STOP_REASON` against its backend, its
    account's quota pool ``pool`` and its model: the task goes back to
    ``pending``, with no session to resume, and that refusal on
    :attr:`TaskState.provider_refusals` (:func:`_provider_refusal`).

    ``started`` says whether the attempt started a worker; ``None`` takes it from the
    run's pid. A worker an agent ran on a lease has no pid, so its finalize says so.

    When ``settings_failure_classifier`` is supplied AND consecutive
    failures (including this one) reach the configured
    ``failure_circuit_breaker_threshold``, the status is set to
    ``failed_circuit_breaker`` instead of plain ``failed`` -- the
    orchestrator excludes that status from re-dispatch, breaking the
    auto-retry loop. Without this gate, a task that fails the same
    way every attempt (e.g. agent exits with ``stop_sequence`` and
    no real output) gets re-dispatched indefinitely because
    ``_DISPATCHABLE_STATUSES = {"pending", "failed"}``.

    A second gate (ADR-0020) flips a would-be ``completed`` status to
    ``failed`` with stop_reason ``end_turn_no_output`` when the run
    produced no observable artifact (no new commit on the worktree
    branch, no open sidecar, no declared deliverable on disk). The
    gate is opt-in: it only runs when ``task`` is supplied AND
    ``task.working_dir is not None``. The original-attempt RunRecord
    is amended so its ``stop_reason`` and ``error`` reflect the gate
    miss; the returned RunRecord is what callers should persist.

    A third gate (ADR-0033) writes a ``block_dispatch`` row when the run
    closed on a TERMINAL disposition -- a deliverable, no commit, a clean
    worktree: the shape of a skip or defer. ``completed`` alone does not
    hold such a task down, because answering its sidecar makes it eligible
    again and it re-derives the same verdict at full effort. A run that
    left a sidecar question open is not gated (see
    :func:`terminal_gate.unanswered_asks`): it stopped to ask, and the answer
    must be able to reach it. Requires ``queue_dir`` and a
    ``settings_dispatch.dispatch_block_file``; without either it is a no-op,
    so queues not using that convention are unaffected.
    """
    if cap_violation is not None:
        new_status = "failed"
    elif run.error is None and run.stop_reason in _SUCCESS_STOP_REASONS:
        new_status = "completed"
    else:
        new_status = "failed"

    # ADR-0020: gate "completed" on at least one observable output
    # artifact. Skip when the task has no working_dir (research/analysis
    # tasks intentionally run without a worktree; existing behavior is
    # preserved in that case).
    evidence: OutputEvidence | None = None
    if new_status == "completed" and task is not None and task.working_dir is not None:
        try:
            evidence = _verify_output_evidence(
                task=task,
                pre_sha=pre_sha,
                has_open_sidecar=has_open_sidecar,
                git_user=git_user,
                pushed=pushed,
            )
        except WorkspaceGitError as exc:
            # The workspace could not be looked at, so the run cannot be called
            # completed: it fails with the reason, which the circuit breaker counts.
            logger.error("task %s: %s", task.id, exc)
            new_status = "failed"
            run = run.model_copy(
                update={"stop_reason": WORKSPACE_GIT_STOP_REASON, "error": str(exc)}
            )
    if evidence is not None and task is not None:
        if not evidence.any:
            new_status = "failed"
            run = run.model_copy(
                update={
                    "stop_reason": "end_turn_no_output",
                    "error": (f"no observable output produced ({evidence.missed_gates()})"),
                }
            )
        elif evidence.left_work_uncommitted:
            # The run produced SOMETHING (usually the deliverable report) but
            # left work uncommitted. That is not "completed": the product is
            # untracked in the worktree, the task will never be re-dispatched,
            # and the next `git worktree remove` destroys it silently.
            #
            # A genuine skip is unaffected -- it writes its report and leaves a
            # CLEAN worktree, so this branch is not taken.
            n = len(evidence.uncommitted)
            sample = ", ".join(evidence.uncommitted[:5])
            if n > 5:
                sample += f", ... (+{n - 5} more)"
            new_status = "failed"
            run = run.model_copy(
                update={
                    "stop_reason": "uncommitted_work_left",
                    "error": (
                        f"run ended with {n} uncommitted path(s) in the worktree; "
                        f"the work is not committed to the task branch and would be "
                        f"lost when the worktree is reclaimed: {sample}"
                    ),
                }
            )
        elif evidence.left_commits_unpushed:
            # The run committed but never pushed. `has_commit` alone used to
            # satisfy the evidence gate, so this was marked `completed` -- and
            # `completed` is not dispatchable, so the task was never re-run and
            # the only copy of the work was a local branch tip.
            #
            # Typical shape: the worker commits as a checkpoint, then ends its
            # turn waiting on a slow gate ("I'll push once check() returns").
            # Marking this `failed` puts the task back in the dispatchable set
            # so it resumes, finishes its gates and pushes; the circuit breaker
            # still bounds the retries.
            n = len(evidence.unpushed)
            sample = "; ".join(evidence.unpushed[:5])
            if n > 5:
                sample += f"; ... (+{n - 5} more)"
            new_status = "failed"
            run = run.model_copy(
                update={
                    "stop_reason": "unpushed_commit_left",
                    "error": (
                        f"run ended with {n} commit(s) on the task branch that exist "
                        f"on no remote; the work is not pushed and would be lost if "
                        f"the worktree or branch is reclaimed: {sample}"
                    ),
                }
            )
        elif (
            evidence.has_deliverable
            and not evidence.has_commit
            and queue_dir is not None
            and settings_dispatch is not None
        ):
            # ADR-0033: a terminal close (skip / defer). The run wrote its
            # report, committed nothing and left the worktree clean, so there
            # is no code to collect -- but the task is still selectable the
            # moment its sidecar is answered, and would re-derive the same
            # verdict at full effort. Only the block_dispatch register stops
            # that, and until now nothing wrote a row except an operator by
            # hand. Status is unchanged: this IS a genuine completion.
            terminal_gate_mod.ensure_terminal_gate(
                queue_dir=queue_dir,
                block_file=settings_dispatch.dispatch_block_file,
                task_id=task.id,
                stop_reason=run.stop_reason,
                deliverable=(str(task.deliverable_paths[0]) if task.deliverable_paths else None),
                clock=clock,
            )

    # The run record of an attempt that started a worker names what it asked for
    # (ADR-0046 section 4), which the ``running`` write put on the state. A pre-dispatch
    # hook failure started none, and ``prior`` then holds an earlier attempt's.
    if started is None:
        started = run.pid is not None
    if run.model is None and started and prior.model is not None:
        run = run.model_copy(
            update={
                "tier": prior.tier,
                "backend": prior.backend or "claude",
                "model": prior.model,
                "effort": prior.effort,
                "workspace": prior.workspace,
            }
        )
    refusal = _provider_refusal(prior.task_id, run, summary, cap_violation, pool)
    if refusal is not None:
        new_status = "pending"
        run = run.model_copy(
            update={
                "stop_reason": PROVIDER_REFUSED_STOP_REASON,
                "error": f"{refusal.describe()}: {refusal.error}",
            }
        )
    new_runs = [*prior.runs, run]

    # Trip the circuit breaker on consecutive failures so we don't
    # auto-retry forever. The threshold is queue-configured under
    # `[failure_classifier]`; default is 3.
    if new_status == "failed" and settings_failure_classifier is not None:
        consecutive = _count_trailing_failures(new_runs)
        if retry_mod.circuit_breaker_tripped(
            consecutive_failures=consecutive,
            settings=settings_failure_classifier,
        ):
            new_status = "failed_circuit_breaker"

    new_session_id = summary.session_id or prior.session_id
    new_resume_attempts = (
        prior.resume_attempts + 1
        if plan.strategy is ResumeStrategy.RESUME
        else prior.resume_attempts
    )
    # Persist which account hosts the current session so the dispatcher
    # can honour session affinity on the next attempt (ADR-0024). Two
    # cases:
    #   * FRESH that produced a new session id → host account = the
    #     account this run executed on (run.account).
    #   * RESUME that succeeded → session id is unchanged from prior;
    #     the host account also stays unchanged (a successful resume
    #     proves the prior account still hosts it).
    # When this run produced no session id and the prior had none
    # (cold start that failed before SystemInitEvent), session_account
    # stays None — there's no session to be affined to.
    if new_session_id is None:
        session_fields: dict[str, object] = dict.fromkeys(TaskState.SESSION_FIELDS)
    elif summary.session_id and summary.session_id != prior.session_id:
        session_fields = _new_session_fields(prior, new_session_id, run.account)
        del session_fields["session_id"]
    else:
        session_fields = {
            "session_account": prior.session_account or run.account,
            "session_backend": prior.session_backend,
            "session_model": prior.session_model,
            "session_effort": prior.session_effort,
        }
        if (
            prior.session_model is None
            and summary.session_id is not None
            and summary.session_id == prior.session_id
        ):
            # The worker resumed a session made before the runner recorded what made
            # it; the run that resumed it ran on the same model, so record that.
            session_fields.update(
                session_backend=prior.backend or "claude",
                session_model=prior.model,
                session_effort=prior.effort,
            )

    new_state = prior.model_copy(
        update={
            "status": new_status,
            "session_id": new_session_id,
            **session_fields,
            "resume_attempts": new_resume_attempts,
            "last_finished_at": run.finished_at,
            "last_heartbeat_at": run.finished_at,
            "stop_reason": run.stop_reason,
            "error": run.error,
            "runs": new_runs,
            # Subprocess has exited (or been killed); clear the pid so
            # the supervisor's silent-orphan reaper doesn't try to
            # signal a now-recycled OS pid.
            "pid": None,
            # Clear the file-backed stream log pointer (ADR-0025): the
            # attempt has finalized, so a fresh supervisor must not try to
            # adopt this (now-terminal) task by re-tailing a stale log.
            # The next dispatch records a new log_path. No-op for the
            # pipe path, where log_path was never set.
            "log_path": None,
            # The attempt's pre-dispatch HEAD has served the output gate;
            # the next dispatch snapshots its own.
            "pre_dispatch_sha": None,
        }
    )
    if refusal is not None:
        # The refused conversation must not be resumed anywhere, and no session
        # affinity may pull the task back to the account that ran it.
        new_state = new_state.without_session().model_copy(
            update={"provider_refusals": [*prior.provider_refusals, refusal]}
        )
    return new_state, run


def _provider_refusal(
    task_id: str,
    run: RunRecord,
    summary: StreamSummary,
    cap_violation: caps_mod.CapViolation | None,
    pool: str | None,
) -> ProviderRefusal | None:
    """The refusal to record when the run's provider refused it, or ``None``.

    The run's stream named the refusal (``ResultEvent.provider_refusal``, which only
    a backend whose stream names one sets) and no cap stopped it first. It is keyed
    on the run's backend, the account's quota ``pool`` and the model it asked for;
    a run that records no model is an ordinary failure, with a WARNING, since its
    refusal could not be told apart from any other model's.
    """
    final = summary.final_result
    if final is None or final.provider_refusal is None or cap_violation is not None:
        return None
    if run.model is None:
        logger.warning(
            "task %s: its provider refused attempt %d (%s), but the run records no model; "
            "it is recorded as a failure",
            task_id,
            run.attempt,
            final.provider_refusal,
        )
        return None
    return ProviderRefusal(
        backend=run.backend or "claude",
        pool=pool,
        model=run.model,
        refused_at=run.finished_at,
        error=final.provider_refusal,
    )


def _hand_over_secrets(process: subprocess.Popen[str], text: str) -> None:
    """Write ``text`` to the worker's standard input and close it.

    The worker's ``sh`` reads the secrets and then ``exec``s the command, so the pipe is closed
    at once and the command runs with an empty standard input. ``process.stdin`` is dropped
    with it: ``communicate`` flushes a standard input it still holds, which is an error once it
    is closed. A worker that has already gone (the pipe is broken) is reaped as any other exit,
    with the reason in its own log.
    """
    stdin = process.stdin
    if stdin is None:  # pragma: no cover - Popen was given a pipe
        return
    try:
        stdin.write(text)
        stdin.close()
    except (OSError, ValueError) as exc:
        logger.warning(
            "could not hand the account's secrets to the worker (pid %s): %s", process.pid, exc
        )
        with contextlib.suppress(OSError, ValueError):
            stdin.close()
    process.stdin = None


def _worker_env(
    backend: Backend,
    config_dir: str,
    task_id: str,
    *,
    account: str | None = None,
    settings: Settings | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """What the backend adds for the account, the worker's environment without its
    secrets (``TASK_ID`` and the additions), and the secrets.

    ``account`` and ``settings`` reach a backend whose variables depend on per-account
    state it builds from them (``agy``: ``core.hooksPath``, pointed at the account's
    hook root). Omitted, such a backend leaves those variables out.

    Raises :class:`DispatchError` when the backend refuses the account's state root.
    """
    try:
        additions = backend.account_env(config_dir)
        # Optional and reached through getattr, so a backend written against
        # api_version 1 (every plugin, and ``claude``) is unaffected by its absence.
        git_env = getattr(backend, "worker_git_env", None)
        if git_env is not None:
            additions = {**additions, **git_env(config_dir, account, settings)}
    except BackendUnavailable as exc:
        raise DispatchError(str(exc)) from exc
    secrets = {k: v for k, v in additions.items() if k in SECRET_NAMES}
    worker_env = {"TASK_ID": task_id, **{k: v for k, v in additions.items() if k not in secrets}}
    return additions, worker_env, secrets


def _resolve_worker_tmpdir(
    backend: Backend,
    config_dir: str,
    linux_user: str | None,
    task_id: str,
    working_dir: Path | None,
) -> Path | None:
    """The per-task disk temp directory for a worker run as another Linux user, or ``None``
    when the worker runs as the supervisor's own user."""
    if not (linux_user and _resolve_self_user() != linux_user):
        return None
    additions = backend.account_env(config_dir)
    worker_home = additions.get("HOME")
    if worker_home is None:
        worker_home = str(user_home(linux_user))
    return worker_tmpdir_path(
        task_id,
        working_dir=working_dir,
        worker_home=worker_home,
        linux_user=linux_user,
    )


def _resolve_worker_tmpdir_best_effort(
    backend: Backend,
    config_dir: str,
    linux_user: str | None,
    task_id: str,
    working_dir: Path | None,
) -> Path | None:
    """Best-effort :func:`_resolve_worker_tmpdir` for post-restart adoption/finalization."""
    try:
        return _resolve_worker_tmpdir(backend, config_dir, linux_user, task_id, working_dir)
    except Exception as exc:
        logger.debug("could not resolve worker tmpdir for %s: %s", task_id, exc)
        return None


def _agent_env(
    backend: Backend,
    config_dir: str,
    task_id: str,
    *,
    working_dir: Path | None = None,
    linux_user: str | None = None,
) -> tuple[dict[str, str], list[str], None]:
    """The environment of a worker an agent starts (ADR-0048), in :func:`_account_spawn`'s
    shape with no ``sudo`` prefix and no standard input.

    The agent runs the worker as the account's user itself, so ``HOME`` is that user's
    and is left out. ``TMPDIR``, ``TMP`` and ``TEMP`` are pinned to a per-task disk
    directory under the worker's work root (or home) so the worker never fills ``/tmp``.
    The rest travels in the lease (on disk, and on the agent's command line), so an
    account whose backend hands its worker a secret is refused (:class:`DispatchError`),
    never sent.
    """
    additions, worker_env, secrets = _worker_env(backend, config_dir, task_id)
    if secrets:
        raise DispatchError(
            f"the {backend.name} backend hands its workers a secret ({', '.join(sorted(secrets))}), "
            "which a lease cannot carry: this account cannot be served by an agent"
        )
    env = {k: v for k, v in worker_env.items() if k != "HOME"}
    worker_home: str | None = additions.get("HOME")
    if worker_home is None and linux_user:
        try:
            worker_home = str(user_home(linux_user))
        except ConfigDirError:
            worker_home = None
    if working_dir is not None or worker_home is not None:
        tmpdir = worker_tmpdir_path(
            task_id,
            working_dir=working_dir,
            worker_home=worker_home,
            linux_user=linux_user,
        )
        env.update(tmpdir_env(tmpdir))
    return env, [], None


def _account_spawn(
    backend: Backend,
    config_dir: str,
    linux_user: str | None,
    task_id: str,
    *,
    working_dir: Path | None = None,
    account: str | None = None,
    settings: Settings | None = None,
) -> tuple[dict[str, str] | None, list[str], str | None]:
    """The worker's environment (``None``: the one ``sudo`` builds), the ``sudo`` prefix of
    its command line (empty: none), and what goes on its standard input (``None``: nothing),
    for its account and task.

    The worker's own environment is the supervisor's plus ``TASK_ID`` (the ``agent-stop-and-ask``
    skill needs it to know it runs under the runner, and for the sidecar request's task id)
    and what the backend adds for the account (``claude``: ``CLAUDE_CONFIG_DIR`` and its
    token). For a worker run as another user it is the ``env`` pairs of the ``sudo`` command,
    which is all that crosses.

    The variables of the account that hold a secret (``claude``: its long-lived OAuth token)
    are the standard input of a worker run as another user: a ``sudo`` wrapper that carries
    them in its arguments shows them to every local user in ``/proc/<pid>/cmdline`` for as
    long as the worker runs (:func:`config.linux_user.sudo_command`, which carries only the
    names it lists as arguments and only the secret names it lists on the input).

    Raises :class:`DispatchError` when the account cannot start a worker:
    the backend refuses its state root (for ``claude``, its
    ``CLAUDE_CONFIG_DIR`` cannot be expanded, does not exist or cannot be
    checked), or its ``linux_user`` needs ``sudo`` and it is not on PATH.
    :func:`config.loader.resolve_accounts` already keeps such an account from
    being chosen; this is the check at the moment of the dispatch.
    :func:`dispatch` makes it before the pre-dispatch hook runs.
    """
    # The variables the backend adds for this account (``claude``:
    # CLAUDE_CONFIG_DIR, and the long-lived OAuth token of an account that has
    # one), so the dispatched subprocess reads the same credentials the
    # supervisor's quota read uses. Without them every dispatched task would hit
    # the default account, which may be at a different or depleted quota.
    separate_user = bool(linux_user) and _resolve_self_user() != linux_user
    if backend.requires_linux_user and not separate_user:
        # The settings refuse such an account when they load; this is the backstop for
        # one built another way, and for a linux_user that is the supervisor's own.
        raise DispatchError(
            f"the {backend.name} backend runs its workers as a separate Linux user "
            f"(linux_user is {linux_user!r}, the supervisor's own or none)"
        )
    additions, worker_env, secrets = _worker_env(
        backend, config_dir, task_id, account=account, settings=settings
    )
    spawn_env: dict[str, str] | None = {**os.environ, **worker_env, **secrets}

    # Multi-Linux-user dispatch: when the resolved account has a
    # `linux_user` set and it differs from the supervisor's own user,
    # wrap argv with `sudo -n -u <linux_user> env <VAR>=...`.
    # The doctor's check_account_sudo runs the commands the supervisor needs
    # as that user at startup, so we don't re-check here; -n keeps a
    # misconfigured run from hanging on a password prompt. ENV inheritance
    # across sudo's user transition needs the explicit ``env`` wrapper because
    # sudo defaults strip the supervisor's environment from the target's session.
    prefix: list[str] = []
    stdin_text: str | None = None
    if linux_user and separate_user:
        if (problem := sudo_problem(linux_user)) is not None:
            raise DispatchError(problem)
        # HOME is pinned to that user's home, not left to sudo's env_reset (a sudoers
        # policy may keep the caller's HOME): where the worker's claude keeps its state,
        # and so where the planner and the readers look (config.paths.effective_config_dir),
        # then does not depend on how sudo is configured. A backend whose account is that
        # user's home says so itself and its HOME wins.
        worker_home = additions.get("HOME")
        if worker_home is None:
            try:
                worker_home = str(user_home(linux_user))
            except ConfigDirError as exc:
                raise DispatchError(str(exc)) from exc
        worker_tmpdir = worker_tmpdir_path(
            task_id,
            working_dir=working_dir,
            worker_home=worker_home,
            linux_user=linux_user,
        )
        env_pairs = {
            **{k: v for k, v in worker_env.items() if k != "HOME"},
            **tmpdir_env(worker_tmpdir),
        }
        try:
            command = sudo_command(linux_user, [], home=worker_home, env=env_pairs, secrets=secrets)
        except (SudoUnavailable, ValueError) as exc:
            # ValueError: a name the builder does not carry (it says which, and where a secret
            # goes) or a secret that cannot be one line; the task is parked with the reason.
            raise DispatchError(str(exc)) from exc
        prefix = command.argv
        stdin_text = command.stdin
        # Once the subprocess transitions to <linux_user>, the
        # supervisor's own env stops mattering — the env=... arg to
        # Popen below would only apply to the sudo invocation itself.
        # Clear it so we don't fight the sudo prefix.
        spawn_env = None
    return spawn_env, prefix, stdin_text


def _task_spawn(
    task: Task,
    plan: SpawnPlan,
    queue_dir: Path,
    *,
    settings_dispatch: DispatchSettings | None,
    claude_executable: str,
    claude_config_dir: str,
    sudo_prefix: list[str],
    backend: Backend,
    resolution: ModelResolution,
    account: str | None = None,
    backend_settings: Settings | None = None,
    linux_user: str | None = None,
) -> tuple[list[str], list[Path]]:
    """The worker's argv, behind ``sudo_prefix``, and its ``--add-dir``
    list, with the account prepared for the task.

    Raises :class:`DispatchError` when the task's ``working_dir`` cannot
    be expanded. :func:`dispatch` calls it after the pre-dispatch hook,
    which may create the ``working_dir``, and before it writes the
    ``running`` state.
    """
    # Resolve --add-dir scope: queue dir is always added; per-task
    # additional_dirs are merged in; prompt auto-detect is opt-in.
    auto_detect = (
        settings_dispatch.auto_detect_paths_in_prompt if settings_dispatch is not None else False
    )
    resolved_add_dirs = add_dirs_mod.resolve_add_dirs(
        task,
        queue_dir,
        auto_detect=auto_detect,
    )
    request = SpawnRequest(
        task=task,
        plan=plan,
        executable=claude_executable,
        add_dirs=resolved_add_dirs,
        model=resolution.model,
        effort=resolution.effort,
        config_dir=claude_config_dir,
        account=account,
        settings=backend_settings,
        linux_user=linux_user,
    )

    # The backend's per-run setup of the account for the task (``claude``: pre-trust
    # the working dir and mark onboarding complete in the account's .claude.json,
    # idempotently; see ADR-0019), before the argv it may depend on.
    try:
        backend.prepare(request)
    except TaskPathError as exc:
        raise DispatchError(str(exc)) from exc
    except BackendUnavailable as exc:
        raise DispatchError(str(exc)) from exc

    return [*sudo_prefix, *backend.build_argv(request)], resolved_add_dirs


def _start_error(exc: Exception) -> str:
    """How a reason names an exception that kept a worker from starting."""
    if isinstance(exc, DispatchError | OSError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


_wall_clock_ns = time.time_ns
"""When a pre-dispatch hook starts, as file timestamps count time; tests
replace it."""

GUARD_TAMPERED_STOP_REASON = "guard_tampered"
"""``stop_reason`` of a run whose backend found the guard it ran under changed
(ADR-0045): the run is failed and the account is paused."""

PRE_DISPATCH_DEFERRED_STOP_REASON = "pre_dispatch_deferred"
"""``stop_reason`` of a task the pre-dispatch hook asked to wait (exit 1)."""

INPUT_HOLD_STOP_REASON = "pre_dispatch_input_hold"
"""``stop_reason`` of a task the pre-dispatch hook put on an input hold (exit 66)."""

REVIEW_HOLD_STOP_REASON = "pre_dispatch_review_hold"
"""``stop_reason`` of a task the pre-dispatch hook said is not needed (exit 79)."""

TURNED_BACK_STOP_REASONS = frozenset(
    {PRE_DISPATCH_DEFERRED_STOP_REASON, INPUT_HOLD_STOP_REASON, REVIEW_HOLD_STOP_REASON}
)
"""The ``stop_reason`` of every dispatch the pre-dispatch hook turned back
without a worker: its slot is free again as soon as the thread ends
(ADR-0042)."""


def _record_pre_dispatch_deferral(
    *,
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    queue_dir: Path,
    hook_result: hooks_mod.HookResult,
    clock: Clock,
    persist_state: bool,
    settings_failure_classifier: FailureClassifierSettings | None = None,
    account: str | None = None,
    verdict: hooks_mod.PreDispatchVerdict | None = None,
    hook_started_ns: int | None = None,
) -> DispatchOutcome:
    """Park a task the pre-dispatch hook turned back in the ``deferred``
    status WITHOUT counting it as a failure.

    ``verdict`` (:func:`runner.hooks.classify_pre_dispatch`; a ``defer``
    when ``None``) says how:

    * ``defer`` (exit 1): ``next_eligible_at`` is ``now`` plus the
      back-off cooldown (:func:`deferral_backoff_s`) for this many exit-1
      deferrals in a row, so a still-blocked hook re-checks on a cadence
      that slows as it keeps deferring, instead of being re-picked every
      tick and starving ready work.
    * ``blocked_on_input`` (exit 66): an input hold, with no
      ``next_eligible_at``; the selector releases it when a named file
      appears, changes or disappears (:mod:`runner.holds`). ``hook_started_ns``
      (wall clock) marks a file that changed while the hook ran, which the
      selector releases at once.
    * ``not_needed`` (exit 79): a review hold, which only ``queue
      release`` clears.

    Unlike :func:`_record_pre_dispatch_failure`, this deliberately does
    NOT append a RunRecord to ``state.runs`` and does NOT bump
    ``state.attempts``. The circuit-breaker counter
    (:func:`_count_trailing_failures`) scans ``runs``, so keeping
    deferrals out of ``runs`` is exactly what guarantees a
    long-deferred task (e.g. a paper awaiting operator re-acquisition)
    never trips the breaker no matter how many times it re-checks. The
    deferral is instead recorded compactly on the state itself
    (``deferral_count``, ``deferred_reason``, ``next_eligible_at``,
    ``hold``, and the turn-back marks the dispatch order reads); the
    returned ``run_record`` carries one of
    :data:`TURNED_BACK_STOP_REASONS` purely for the attempt log/stream.
    """
    kind = verdict.kind if verdict is not None else "defer"
    now = clock.now()
    stderr = hook_result.stderr.strip()
    update: dict[str, object] = {"last_turned_back_at": now}
    if kind == "blocked_on_input":
        assert verdict is not None
        hold = holds_mod.input_hold(verdict.paths, stderr, now, hook_started_ns=hook_started_ns)
        update["hold"] = hold
        reason = holds_mod.input_hold_reason(hold)
        stop_reason = INPUT_HOLD_STOP_REASON
        cooldown_s: float | None = None
        logger.info("task %s: the pre-dispatch hook turned it back: %s", task.id, reason)
    elif kind == "not_needed":
        assert verdict is not None
        hold = holds_mod.review_hold(verdict.reason, now)
        update["hold"] = hold
        reason = holds_mod.review_hold_reason(hold, task.id)
        stop_reason = REVIEW_HOLD_STOP_REASON
        cooldown_s = None
        logger.warning("task %s: the pre-dispatch hook turned it back: %s", task.id, reason)
    else:
        streak = state.consecutive_hook_deferrals + 1
        cooldown_s = deferral_backoff_s(settings_failure_classifier, streak)
        update["consecutive_hook_deferrals"] = streak
        update["hold"] = None
        reason = "pre-dispatch hook deferred (exit 1)" + (f": {stderr}" if stderr else "")
        stop_reason = PRE_DISPATCH_DEFERRED_STOP_REASON
        logger.info(
            "task %s: the pre-dispatch hook deferred it (exit 1, %d in a row); next try in %.0f s",
            task.id,
            streak,
            cooldown_s,
        )
    return _record_deferral(
        task=task,
        state=state,
        plan=plan,
        queue_dir=queue_dir,
        reason=reason,
        stop_reason=stop_reason,
        clock=clock,
        persist_state=persist_state,
        cooldown_s=cooldown_s,
        account=account,
        update=update,
    )


def _record_deferral(
    *,
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    queue_dir: Path,
    reason: str,
    stop_reason: str,
    clock: Clock,
    persist_state: bool,
    cooldown_s: float | None,
    account: str | None,
    update: Mapping[str, object] | None = None,
    on_disk: TaskState | None = None,
) -> DispatchOutcome:
    """Park ``task`` in ``deferred`` with ``reason`` without counting an
    attempt: re-checked ``cooldown_s`` from now, or, with ``None``, held
    with no ``next_eligible_at`` until what ``update`` records releases it.

    Built on ``state`` as it was before the dispatch, so it also replaces
    a ``running`` state written for a worker that never started. See
    :func:`_record_pre_dispatch_deferral` for why nothing is appended to
    ``runs``.

    Written only while the file still holds ``on_disk`` (``state`` when
    ``None``; the ``running`` write after it): a state another writer put
    there since stands, and is the outcome's ``new_state``
    (:func:`_write_record_state`).
    """
    now = clock.now()
    # For the attempt log only — NOT appended to state.runs.
    run = RunRecord(
        attempt=state.attempts + 1,
        started_at=now,
        finished_at=now,
        stop_reason=stop_reason,
        error=reason,
        usage=TokenUsage(),
        cost_usd=0.0,
        duration_s=0.0,
        resumed_from_session=plan.session_id if plan.strategy is ResumeStrategy.RESUME else None,
        account=account,
    )
    new_state = state.model_copy(
        update={
            "status": "deferred",
            "deferral_count": state.deferral_count + 1,
            "deferred_reason": reason,
            "next_eligible_at": None if cooldown_s is None else now + timedelta(seconds=cooldown_s),
            "last_started_at": now,
            "last_finished_at": now,
            "stop_reason": stop_reason,
            "error": None,
            **(update or {}),
        }
    )
    if persist_state:
        os.makedirs(state_path_for(queue_dir, task.id).parent, exist_ok=True)
        new_state = _write_record_state(
            on_disk if on_disk is not None else state,
            new_state,
            state_path_for(queue_dir, task.id),
            "its deferral",
        )
    return DispatchOutcome(
        run_record=run,
        new_state=new_state,
        summary=StreamSummary(),
    )


def _deferral_cooldown_s(settings_failure_classifier: FailureClassifierSettings | None) -> float:
    """``[failure_classifier].deferral_recheck_cooldown_s``, 900 s without settings."""
    if settings_failure_classifier is None:
        return 900.0
    return settings_failure_classifier.deferral_recheck_cooldown_s


_BACKOFF_MAX_DOUBLINGS = 1023
"""The most doublings :func:`deferral_backoff_s` computes: ``2.0 ** 1023``
is the largest power of two a float holds, and every cooldown this far up
is far past any cap the settings allow."""


def deferral_backoff_s(
    settings_failure_classifier: FailureClassifierSettings | None, consecutive: int
) -> float:
    """The re-check cooldown after the ``consecutive``-th exit-1 deferral in a
    row: ``deferral_recheck_cooldown_s * 2 ** (consecutive - 1)``, capped at
    :meth:`FailureClassifierSettings.deferral_backoff_cap_s` (ADR-0042).
    ``consecutive`` below 1 is treated as 1. Without settings, the defaults:
    900 s doubling to a day.
    """
    base = _deferral_cooldown_s(settings_failure_classifier)
    cap = (
        max(DEFAULT_DEFERRAL_MAX_COOLDOWN_S, base)
        if settings_failure_classifier is None
        else settings_failure_classifier.deferral_backoff_cap_s()
    )
    doublings = min(max(consecutive, 1) - 1, _BACKOFF_MAX_DOUBLINGS)
    return min(cap, base * 2.0**doublings)


@dataclass(frozen=True)
class _UnstartableContext:
    """What :func:`_defer_unstartable` needs from one :func:`dispatch` call."""

    task: Task
    state: TaskState
    """The state before the dispatch, never the ``running`` one."""
    plan: SpawnPlan
    queue_dir: Path
    clock: Clock
    persist_state: bool
    settings_failure_classifier: FailureClassifierSettings | None
    account: str | None


UNSTARTABLE_STOP_REASON = "worker_start_deferred"
"""``stop_reason`` of a task parked because its worker could not be started."""


def _defer_unstartable(
    ctx: _UnstartableContext, error: str | Exception, *, on_disk: TaskState | None = None
) -> DispatchOutcome:
    """Park a task whose worker cannot be started, and log it as an ERROR.

    ``deferred``, not ``failed``: the cause is configuration (no ``claude``
    binary, a ``CLAUDE_CONFIG_DIR`` that is missing or cannot be expanded,
    ``sudo`` missing for a ``linux_user``, a ``working_dir`` that cannot
    be expanded or does not exist), which a fix clears, so it counts no
    attempt and never feeds the circuit breaker. The task is tried again
    after ``deferral_recheck_cooldown_s``, and runs once the cause is
    fixed, with no operator step.

    ``error`` is the reason, or the exception that kept the worker from
    starting (:func:`_start_error` words it). An exception other than a
    :class:`DispatchError` or an :class:`OSError` is not a configuration
    problem the checks name but a bug, so the ERROR carries its traceback;
    the task is deferred all the same.

    ``on_disk`` is the state the file holds when the start failed: the
    dispatch's ``running`` write once it was made, ``ctx.state`` before
    (``None``). The deferral is written only while it is still there
    (:func:`_record_deferral`).
    """
    traceback: Exception | None = None
    if isinstance(error, Exception):
        reason = f"cannot start the worker: {_start_error(error)}"
        if not isinstance(error, DispatchError | OSError):
            traceback = error
    else:
        reason = f"cannot start the worker: {error}"
    logger.error(
        "task %s: %s; deferred, next try in %.0f s",
        ctx.task.id,
        reason,
        _deferral_cooldown_s(ctx.settings_failure_classifier),
        exc_info=traceback,
    )
    return _record_deferral(
        task=ctx.task,
        state=ctx.state,
        plan=ctx.plan,
        queue_dir=ctx.queue_dir,
        reason=reason,
        stop_reason=UNSTARTABLE_STOP_REASON,
        clock=ctx.clock,
        persist_state=ctx.persist_state,
        cooldown_s=_deferral_cooldown_s(ctx.settings_failure_classifier),
        account=ctx.account,
        on_disk=on_disk,
    )


def _record_pre_dispatch_failure(
    *,
    task: Task,
    state: TaskState,
    plan: SpawnPlan,
    queue_dir: Path,
    hook_result: hooks_mod.HookResult,
    clock: Clock,
    persist_state: bool,
    settings_failure_classifier: FailureClassifierSettings | None = None,
    account: str | None = None,
    contract_violation: str | None = None,
) -> DispatchOutcome:
    """When the pre-dispatch hook fails, write a RunRecord and TaskState
    showing the failure without ever spawning ``claude``.

    ``contract_violation`` says how the result broke the hook's exit-code
    contract, when it did (an exit 66 or 79 without its stdout lines,
    :func:`runner.hooks.classify_pre_dispatch`); the run's error then says
    so before the hook's stderr.

    Routes through :func:`_finalize_state` so consecutive hook failures
    are counted toward the circuit-breaker threshold. Without that,
    a perma-deferring hook (e.g. ``DEFERRED: <paper> awaiting trim``)
    re-attempts forever, since the orchestrator treats ``failed`` as
    dispatchable — observed live with 71 consecutive
    ``pre_dispatch_hook_failed`` attempts on the same task, starving
    the rest of the queue at every tick.

    Written only while the file still holds ``state``: a state another
    writer put there while the hook ran stands, and is the outcome's
    ``new_state`` (:func:`_write_record_state`).
    """
    started_at = clock.now()
    finished_at = clock.now()
    run = RunRecord(
        attempt=state.attempts + 1,
        started_at=started_at,
        finished_at=finished_at,
        stop_reason="pre_dispatch_hook_failed",
        error=(
            f"pre-dispatch hook exited {hook_result.exit_code}"
            + (" (timed out)" if hook_result.timed_out else "")
            + (
                f" in breach of its exit-code contract: {contract_violation}"
                if contract_violation
                else ""
            )
            + (f": {hook_result.stderr.strip()}" if hook_result.stderr.strip() else "")
        ),
        usage=TokenUsage(),
        cost_usd=0.0,
        duration_s=(finished_at - started_at).total_seconds(),
        resumed_from_session=plan.session_id if plan.strategy is ResumeStrategy.RESUME else None,
        account=account,
    )
    # Bump attempts on the "prior" state we hand to _finalize_state so
    # it ends up with the same attempts count as a normal run path
    # would produce. (The normal dispatch flow sets `attempts =
    # state.attempts + 1` BEFORE the run; _finalize_state preserves
    # `prior.attempts`.)
    prior_with_bumped_attempts = state.model_copy(
        update={
            "attempts": run.attempt,
            "last_started_at": started_at,
        }
    )
    new_state, run = _finalize_state(
        prior=prior_with_bumped_attempts,
        plan=plan,
        run=run,
        summary=StreamSummary(),
        cap_violation=None,
        settings_failure_classifier=settings_failure_classifier,
    )
    if persist_state:
        os.makedirs(state_path_for(queue_dir, task.id).parent, exist_ok=True)
        new_state = _write_record_state(
            state, new_state, state_path_for(queue_dir, task.id), "its pre-dispatch failure"
        )
    return DispatchOutcome(
        run_record=run,
        new_state=new_state,
        summary=StreamSummary(),
    )
