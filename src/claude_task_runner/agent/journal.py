"""The agent's journal of the leases it holds (ADR-0048 section 7).

One JSON file per lease under ``<journal_dir>/leases/``, written atomically: the
token, the attempt and restart count, the workspace, the session id, the worker's
unit and run directory, a restart request in flight, and when the last renewal the
supervisor acknowledged was sent. The time is kept on the host's boot clock with the
boot's id, so after a reboot it is known to be gone: an agent then pushes nothing
until a new renewal is acknowledged.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from claude_task_runner.agent.units import safe_name
from claude_task_runner.queue.store import write_json_atomic

logger = logging.getLogger(__name__)

JOURNAL_VERSION = 1


VOLATILE_FILESYSTEMS = frozenset({"tmpfs", "ramfs"})
"""File systems a reboot empties: no place for a journal that must outlive one."""


class JournalError(RuntimeError):
    """The journal directory cannot keep the journal across a reboot."""


def filesystem_type(path: Path, mounts: str | None = None) -> str | None:
    """The type of the file system ``path`` is on, from ``/proc/self/mounts`` (or
    ``mounts``, its text): the mount with the longest mount point above it."""
    if mounts is None:
        try:
            mounts = Path("/proc/self/mounts").read_text(encoding="utf-8")
        except OSError:
            return None
    target = str(path.resolve())
    best: tuple[int, str] | None = None
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        point = fields[1].replace("\\040", " ")
        inside = target == point or target.startswith(point.rstrip("/") + "/")
        if inside and (best is None or len(point) > best[0]):
            best = (len(point), fields[2])
    return None if best is None else best[1]


def check_persistent(journal_dir: Path, mounts: str | None = None) -> None:
    """Raise :class:`JournalError` when ``journal_dir`` is on a file system a reboot
    empties: the journal is what lets an agent find its workers after one."""
    kind = filesystem_type(journal_dir, mounts)
    if kind in VOLATILE_FILESYSTEMS:
        raise JournalError(
            f"journal_dir {journal_dir} is on {kind}, which a reboot empties: "
            "put it on persistent storage"
        )


def boot_id() -> str:
    """This boot's id, from the kernel; empty when it cannot be read."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def boot_clock() -> float:
    """Seconds on the clock that counts from boot and through suspend."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


@dataclass(frozen=True)
class JournalEntry:
    task_id: str
    token: str
    attempt: int
    restarts: int
    account: str
    cwd: str
    session_id: str | None
    unit: str
    run_dir: str
    start_sha: str | None = None
    acked_at: float | None = None
    """:func:`boot_clock` when the last acknowledged renewal was sent."""
    acked_boot: str = ""
    deadline_timer: str | None = None
    """The name of the worker's current deadline timer."""
    restart_request: str | None = None
    """The id of a restart sent and not yet answered, resent as is after a crash."""
    exit_code: int | None = None
    stopped_by: str = "none"
    resulted: bool = False
    unstoppable: bool = False
    """Its worker could not be stopped: the lease is given back as ``terminate_failed``,
    and the agent reports the worker gone once its unit is no longer active."""
    stale_timers: tuple[str, ...] = ()
    """Deadline timers replaced or ended and not yet stopped; tried again each tick."""
    push: dict[str, Any] | None = None
    """The push's outcome, kept until its report is acknowledged, so that a report that
    got no answer is sent again and the branch is never pushed twice."""

    def with_(self, **changes: Any) -> JournalEntry:
        return replace(self, **changes)

    def deadline_left(self, ttl_s: float, margin_s: float, *, now: float, boot: str) -> float:
        """Seconds until this lease's deadline; ``0`` when it has passed or is unknown."""
        if self.acked_at is None or not boot or self.acked_boot != boot:
            return 0.0
        return max(0.0, self.acked_at + ttl_s - margin_s - now)


class Journal:
    """The journal files of one agent."""

    def __init__(self, journal_dir: Path) -> None:
        self._dir = journal_dir / "leases"

    def ensure(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def path(self, task_id: str) -> Path:
        return self._dir / f"{safe_name(task_id)}.json"

    def write(self, entry: JournalEntry) -> None:
        write_json_atomic(self.path(entry.task_id), {"version": JOURNAL_VERSION, **asdict(entry)})

    def remove(self, task_id: str) -> None:
        self.path(task_id).unlink(missing_ok=True)
        fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def entries(self) -> list[JournalEntry]:
        """Every readable entry; an unreadable file is logged and left for the operator."""
        found: list[JournalEntry] = []
        if not self._dir.is_dir():
            return found
        for path in sorted(self._dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.pop("version", None) != JOURNAL_VERSION:
                    raise ValueError("unknown journal version")
                data["stale_timers"] = tuple(data.get("stale_timers", ()))
                found.append(JournalEntry(**data))
            except (OSError, ValueError, TypeError) as exc:
                logger.error("journal file %s cannot be read (%s); it is ignored", path, exc)
        return found
