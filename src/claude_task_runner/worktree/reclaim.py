"""Reclaim the git worktrees of finished tasks (ADR-0034).

A queue whose pre-dispatch hook creates one git worktree per task (ADR-0013)
accumulates them without bound. On 2026-09-25 the nlmixr2lib ingestion queue
had 305 worktrees holding 36 GB; 244 belonged to tasks that were ``completed``
and whose branch a consolidation merge had folded into ``origin/main`` weeks
earlier. The runner never removed one on its own initiative, because a
worktree can hold the only copy of unpushed work (ADR-0020, ADR-0032). This
module removes a worktree only when it can PROVE nothing is lost:

1. the task's state says ``completed``. ``awaiting_sidecar``, ``running``,
   ``failed``, ``deferred`` and every other status keep their worktree:
   ``claude --resume`` and a retry need the directory. No dispatch thread may
   still hold the task either, because the dispatcher writes ``completed``
   BEFORE it runs the post-dispatch hook inside the worktree;
2. the worktree has the task's branch checked out, and that branch is an
   ancestor of ``<remote>/<parent_branch>`` right after a fetch, so every
   commit on it already lives on the remote's parent branch;
3. ``git status --porcelain`` is empty, apart from untracked paths the
   operator declared disposable (``discardable_untracked``). Those are
   removed with ``git worktree remove --force``; nothing else ever is.
   Ignored files do not count as work (``git worktree remove`` deletes
   them too), except a declared ``deliverable_paths`` entry inside the
   worktree: the task's own output is never discarded as build debris.

The task status and the working tree are checked again immediately before
each removal, under the hook's ``flock`` when ``lock_file`` is set. The local
branch is deleted with ``git branch -d``, never ``-D``, so git refuses on its
own when the branch is not merged into its upstream.

Nothing else is touched: no ``git worktree prune``, no remote branches, no
worktree that no task YAML in the ``task_dirs`` names, and never a
repository's main worktree or a worktree someone locked with ``git worktree
lock``. ``task_dirs`` is ``todo/`` plus ``done/`` by default: some queues move
a finished task's YAML to ``done/`` with their own tooling, and a pass that
read only ``todo/`` never saw those worktrees again. Where a YAML sits is not
evidence of anything; the three conditions above decide.

A task can also have run somewhere other than its ``working_dir``: a backend
whose worker runs as its own Linux user (``agy``, ADR-0045) works in a clone
that user owns (``[backends.agy].workspace_template``), recorded as
``workspace`` on the task's state and on each run. Each such directory is a
candidate too, judged as what it is, a plain clone with a repository of its
own: there is no linked worktree to look up and no branch name to expect.

A recorded path is not trusted on its own. A clone is considered only when
its real path is where such a backend puts this task's workspace now
(:class:`CloneScope`), it holds and is held by no other directory a task
names, and it is a plain directory with its own ``.git`` directory, both owned
by the ``linux_user`` of one of that backend's accounts (never root or the
supervisor). The clone's ``.git/config`` is its owner's to write, so every git
call on it runs as that owner (:func:`runner.git_as.run_git`), and the removal
is ``rm -rf`` run as that owner too, on the real path the checks looked at.
It is removed when the task is ``completed`` and not in flight, ``git status``
is clean by the rule above, there is no stash, and every ref (``--all``) is
reachable from a remote-tracking ref. Those refs are read without a fetch:
``git push`` updates them, so a pushed branch counts as pushed even if the
remote has dropped it since. A workspace that is there with no ``.git`` (a
removal cut short) is reported as ``partial`` on every pass.
"""

from __future__ import annotations

import contextlib
import logging
import os
import pwd
import subprocess
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from claude_task_runner import as_user, path_stat
from claude_task_runner.backends.agy.workspace import clone_problem
from claude_task_runner.backends.base import Backend, BackendUnavailable
from claude_task_runner.backends.registry import backend_enabled, load_backend
from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.config.paths import TaskPathError, expand_task_path
from claude_task_runner.config.schema import Settings, WorktreeReclaimSettings
from claude_task_runner.filelock import LockTimeout, flock_exclusive
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    QueueIOError,
    QueueSchemaError,
    iter_pending_tasks,
    load_state,
    load_task,
    state_file_path,
)
from claude_task_runner.runner.git_as import WorkspaceGitError, run_git

logger = logging.getLogger(__name__)

RECLAIMABLE_STATUS = "completed"
"""The only task status whose worktree may be reclaimed."""

_LOCK_POLL_S = 0.1
"""Retry cadence of the non-blocking ``flock`` loop. The wait itself is
bounded by ``[worktree_reclaim].lock_timeout_s``."""

_DIRT_SHOWN = 3
"""How many blocking ``git status`` entries a DIRTY keep reason quotes."""

_CLONE_REMOVE_TIMEOUT_S = 900.0
"""How long ``rm -rf`` of one workspace clone may take. A clone is a whole
repository, and a removal cut short leaves a directory with no ``.git``."""


class Kind(StrEnum):
    """What sort of directory a result is about."""

    WORKTREE = "worktree"
    """The task's ``working_dir``: a linked worktree of the operator's repository."""

    CLONE = "clone"
    """A workspace a backend gave the task in place of its ``working_dir``
    (``TaskState.workspace``, ``RunRecord.workspace``): a clone its worker's
    Linux user owns."""


class ReclaimError(RuntimeError):
    """The reclaim cannot run at all, e.g. the directory is not a queue."""


class Outcome(StrEnum):
    """What happened to one task's worktree."""

    RECLAIMED = "reclaimed"
    """Removed. ``branch_deleted`` says whether ``git branch -d`` also went."""

    WOULD_RECLAIM = "would_reclaim"
    """Dry run: every condition holds, nothing was touched."""

    KEPT = "kept"
    """A condition failed (see ``reason``); the worktree is untouched."""

    FAILED = "failed"
    """Every condition held but ``git worktree remove`` itself failed."""


class KeepReason(StrEnum):
    """Why a worktree was kept."""

    STATUS = "status"
    """The task is not ``completed``, has no state file, or it is unreadable."""

    IN_FLIGHT = "in_flight"
    """A dispatch thread still holds the task (its post-dispatch hook runs
    inside the worktree after the state already says ``completed``)."""

    SHARED_WORKING_DIR = "shared_working_dir"
    """Another task YAML names the same working_dir."""

    NOT_LINKED_WORKTREE = "not_linked_worktree"
    """The working_dir is a repository's main worktree, or not a worktree git
    has registered. Only linked worktrees are ever removed."""

    NOT_A_CLONE = "not_a_clone"
    """A recorded workspace that this pass may not remove: it is not where a
    backend whose workers own their workspaces puts the task's, or it is not a
    plain directory holding its own ``.git`` directory, both owned by the
    ``linux_user`` of such a backend's account (never root or the supervisor)."""

    LOCKED = "locked"
    """Someone ran ``git worktree lock`` on it."""

    BRANCH_MISMATCH = "branch_mismatch"
    """The worktree has another branch, or a detached HEAD, checked out."""

    UNMERGED = "unmerged"
    """The branch is not an ancestor of ``<remote>/<parent_branch>``."""

    UNPUSHED = "unpushed"
    """A workspace clone has commits that no remote-tracking ref contains."""

    PARTIAL = "partial"
    """A workspace a backend puts the task in is there but holds no ``.git``:
    what a removal that did not finish leaves, or a clone never made. Never
    removed; reported every pass until the operator looks at it."""

    DIRTY = "dirty"
    """``git status --porcelain`` shows work outside ``discardable_untracked``,
    or a declared deliverable inside the worktree is gitignored, or a
    workspace clone holds a stash."""

    LOCK_BUSY = "lock_busy"
    """``lock_file`` stayed held past ``lock_timeout_s``; retried next pass."""

    LIMIT = "limit"
    """The pass reached its removal limit; retried next pass."""

    GONE = "gone"
    """The worktree vanished between the checks and the removal."""

    FETCH_FAILED = "fetch_failed"
    """``git fetch`` failed, so the merge check cannot be trusted."""

    GIT_ERROR = "git_error"
    """A read-only git probe failed on this worktree."""


ERROR_REASONS = frozenset({KeepReason.FETCH_FAILED, KeepReason.GIT_ERROR, KeepReason.PARTIAL})
"""Keep reasons that mean something is broken, not merely "not yet"."""


@dataclass(frozen=True)
class ReclaimResult:
    """The verdict on one task's worktree."""

    task_id: str
    working_dir: str
    outcome: Outcome
    branch: str | None = None
    reason: KeepReason | None = None
    detail: str = ""
    forced: bool = False
    """``git worktree remove --force`` was (or would be) needed, only ever
    because of ``discardable_untracked`` paths."""
    discarded: tuple[str, ...] = ()
    """The untracked paths the removal discards (or would discard)."""
    branch_deleted: bool | None = None
    """Whether ``git branch -d`` deleted the local branch. ``None`` when no
    removal happened (kept, failed, or a dry run), and for a clone, whose
    branches go with it."""
    kind: Kind = Kind.WORKTREE
    """Whether ``working_dir`` is the task's own worktree or a workspace clone."""

    @property
    def is_error(self) -> bool:
        return self.outcome is Outcome.FAILED or self.reason in ERROR_REASONS

    def to_json(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "working_dir": self.working_dir,
            "kind": self.kind.value,
            "branch": self.branch,
            "outcome": self.outcome.value,
            "reason": self.reason.value if self.reason is not None else None,
            "detail": self.detail,
            "forced": self.forced,
            "discarded": list(self.discarded),
            "branch_deleted": self.branch_deleted,
        }


@dataclass(frozen=True)
class ReclaimReport:
    """Everything one reclaim pass saw and did."""

    applied: bool
    remote: str
    parent_branch: str
    tasks_scanned: int
    """Task YAMLs read from the ``task_dirs`` (``todo/`` and ``done/`` by
    default), parseable or not, counting a task found in two directories
    twice."""
    results: tuple[ReclaimResult, ...]
    """One entry per task whose working_dir has a checkout on disk."""
    unparseable_tasks: tuple[str, ...] = ()
    """File stems of task YAMLs that did not parse; one outside ``todo/`` is
    prefixed with its directory (``done/broken``)."""
    errors: tuple[str, ...] = ()
    """Repository-level failures, e.g. a fetch that did not complete."""

    @property
    def ok(self) -> bool:
        """False when anything went wrong, as opposed to merely being kept."""
        return not self.errors and not any(r.is_error for r in self.results)

    def counts(self) -> dict[str, object]:
        outcomes = Counter(r.outcome for r in self.results)
        reasons = Counter(r.reason.value for r in self.results if r.reason is not None)
        return {
            "seen": len(self.results),
            "reclaimed": outcomes[Outcome.RECLAIMED],
            "would_reclaim": outcomes[Outcome.WOULD_RECLAIM],
            "kept": outcomes[Outcome.KEPT],
            "failed": outcomes[Outcome.FAILED],
            "branch_kept": sum(1 for r in self.results if r.branch_deleted is False),
            "kept_by_reason": dict(sorted(reasons.items())),
        }

    def summary(self) -> str:
        """One line in the shape of the queue's original shell script."""
        outcomes = Counter(r.outcome for r in self.results)
        reasons = Counter(r.reason for r in self.results if r.reason is not None)
        headline = (KeepReason.STATUS, KeepReason.UNMERGED, KeepReason.DIRTY)
        other = sum(n for reason, n in reasons.items() if reason not in headline)
        if self.applied:
            mode, done = "applied", f"{outcomes[Outcome.RECLAIMED]} reclaimed"
        else:
            mode, done = "dry run", f"{outcomes[Outcome.WOULD_RECLAIM]} reclaimable"
        line = (
            f"{mode}: {len(self.results)} worktree(s) seen; {done}; "
            f"kept {reasons[KeepReason.STATUS]} (status), "
            f"{reasons[KeepReason.UNMERGED]} (unmerged), "
            f"{reasons[KeepReason.DIRTY]} (uncommitted work), {other} (other); "
            f"{outcomes[Outcome.FAILED]} failed"
        )
        branch_kept = sum(1 for r in self.results if r.branch_deleted is False)
        if branch_kept:
            line += f"; {branch_kept} branch(es) kept by git branch -d"
        return line

    def to_json(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "remote": self.remote,
            "parent_branch": self.parent_branch,
            "tasks_scanned": self.tasks_scanned,
            "unparseable_tasks": list(self.unparseable_tasks),
            "errors": list(self.errors),
            "counts": self.counts(),
            "results": [r.to_json() for r in self.results],
        }


# ---------------------------------------------------------------------------
# git plumbing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _GitResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def message(self) -> str:
        return (self.stderr or self.stdout).strip() or f"exit status {self.returncode}"


def _git(args: list[str], *, cwd: Path, timeout_s: float, user: str | None = None) -> _GitResult:
    """Run ``git <args>`` in ``cwd``. Never raises: failures come back as data.

    With ``user`` the command runs as that user (:func:`run_git`): ``cwd`` is a
    clone it owns, whose ``.git/config`` may name commands git runs.
    """
    if user is not None:
        # run_git starts git from "/" and names ``cwd`` with ``git -C``, so the
        # supervisor never has the owner's clone as its working directory.
        try:
            proc = run_git(cwd, args, timeout=timeout_s, git_user=user, ok_codes=None)
        except WorkspaceGitError as exc:
            return _GitResult(-1, "", str(exc))
        return _GitResult(proc.returncode, proc.stdout, proc.stderr)
    env = dict(os.environ)
    # A supervisor has no terminal: a fetch that wanted credentials would
    # otherwise block on a prompt until the timeout.
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return _GitResult(-1, "", f"git {' '.join(args)} timed out after {timeout_s:g}s")
    except OSError as exc:
        return _GitResult(-1, "", f"cannot run git: {exc}")
    return _GitResult(proc.returncode, proc.stdout, proc.stderr)


@dataclass(frozen=True)
class _WorktreeRecord:
    """One entry of ``git worktree list --porcelain``."""

    path: Path
    branch: str | None
    """Short branch name; ``None`` for a detached HEAD."""
    is_main: bool
    bare: bool
    locked: str | None
    """Lock reason (``""`` when locked without one); ``None`` when unlocked."""


def _parse_worktree_list(porcelain: str) -> list[_WorktreeRecord]:
    records: list[_WorktreeRecord] = []
    for block in porcelain.split("\n\n"):
        path: str | None = None
        branch: str | None = None
        locked: str | None = None
        bare = False
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            if key == "worktree":
                path = value
            elif key == "branch":
                branch = value.removeprefix("refs/heads/")
            elif key == "bare":
                bare = True
            elif key == "locked":
                locked = value
        if path is None:
            continue
        records.append(
            _WorktreeRecord(
                path=Path(os.path.realpath(path)),
                branch=branch,
                is_main=not records,
                bare=bare,
                locked=locked,
            )
        )
    return records


class _LockBusy(Exception):
    """``lock_file`` stayed held for longer than ``lock_timeout_s``."""


@contextlib.contextmanager
def _hook_lock(path: Path | None, timeout_s: float) -> Iterator[None]:
    """Hold the pre-dispatch hook's ``flock`` (a no-op when unconfigured).

    The lock is taken by :func:`claude_task_runner.filelock.flock_exclusive`,
    the same ``flock(2)`` lock the hook's ``flock(1)`` takes, so the two
    exclude each other. Waits at most ``timeout_s``, then raises
    :class:`_LockBusy`.
    """
    if path is None:
        yield
        return
    with contextlib.ExitStack() as stack:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stack.enter_context(flock_exclusive(path, timeout_s, poll_s=_LOCK_POLL_S))
        except LockTimeout as exc:
            raise _LockBusy(str(exc)) from None
        except OSError as exc:
            # A misconfigured lock_file is a could-not-run error, not a
            # per-worktree verdict; it fails before the first removal because
            # the fetch takes the lock first.
            raise ReclaimError(f"cannot open lock_file {path}: {exc}") from exc
        yield


class _ProbeError(Exception):
    """A read-only git probe failed; the worktree is kept and reported."""


def _is_discardable(path: str, allowed: Collection[str]) -> bool:
    for entry in allowed:
        prefix = entry if entry.endswith("/") else entry + "/"
        if path == entry or path.startswith(prefix):
            return True
    return False


def _worktree_dirt(
    worktree: Path, settings: WorktreeReclaimSettings, *, user: str | None = None
) -> tuple[list[str], list[str]]:
    """Split ``git status --porcelain`` into (blocking, discardable) entries.

    The flags mirror git's own clean check in ``git worktree remove``, except
    that ``--untracked-files=normal`` is forced so a repository configured
    with ``status.showUntrackedFiles=no`` cannot hide untracked work.
    Ignored files are not listed, and ``git worktree remove`` deletes them
    too: git treats them as disposable, and so does this module.
    """
    res = _git(
        [
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        ],
        cwd=worktree,
        timeout_s=settings.git_timeout_s,
        user=user,
    )
    if res.returncode != 0:
        raise _ProbeError(f"git status: {res.message}")
    blocking: list[str] = []
    discardable: list[str] = []
    fields = res.stdout.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry:
            continue
        if len(entry) < 4:
            blocking.append(entry)  # unparseable: never read as clean
            continue
        xy, path = entry[:2], entry[3:]
        if "R" in xy or "C" in xy:
            i += 1  # with -z, a rename's or copy's source path is the next field
        if xy == "??" and _is_discardable(path, settings.discardable_untracked):
            discardable.append(path)
        else:
            blocking.append(f"{xy} {path}")
    return blocking, discardable


def _cannot_look(what: str, exc: OSError) -> str:
    """The detail for a path the supervisor cannot stat (a directory it cannot search)."""
    return f"cannot look for {what}: {exc}"


def _describe_dirt(blocking: list[str]) -> str:
    shown = "; ".join(blocking[:_DIRT_SHOWN])
    more = len(blocking) - _DIRT_SHOWN
    return f"uncommitted: {shown}" + (f" (+{more} more)" if more > 0 else "")


# ---------------------------------------------------------------------------
# queue side
# ---------------------------------------------------------------------------


def require_queue_dir(queue_dir: Path) -> Path:
    """Resolve ``queue_dir`` and fail loudly unless it looks like a queue.

    Without this, a mistyped ``--queue`` would scan an empty ``todo/`` and
    report "0 worktrees seen" -- indistinguishable from a clean queue.
    """
    resolved = queue_dir.resolve()
    if not (resolved / "todo").is_dir():
        raise ReclaimError(f"{resolved} is not a queue directory: it has no todo/ subdirectory")
    return resolved


def _task_status(queue_dir: Path, task_id: str) -> tuple[str | None, str]:
    """``(status, "")``, or ``(None, why)`` when there is no usable state."""
    path = state_file_path(queue_dir, task_id)
    if not path.exists():
        return None, "no state file"
    try:
        return load_state(path).status, ""
    except (QueueIOError, QueueSchemaError) as exc:
        return None, f"state unreadable: {exc}"


@dataclass(frozen=True)
class _TaskEntry:
    task_id: str
    working_dir: Path
    """The directory judged: the task's ``working_dir``, or a workspace clone."""
    deliverables: tuple[str, ...]
    """Declared ``deliverable_paths`` that fall inside the directory,
    relative to it. Outside ones (e.g. a report in the queue dir) cannot be
    affected by removing it."""
    kind: Kind = Kind.WORKTREE
    expected: frozenset[str] = frozenset()
    """For a clone: the real paths the :class:`CloneScope`'s backends would put
    the task's workspace at. A clone anywhere else is kept."""


@dataclass(frozen=True)
class CloneScope:
    """Which workspace clones a pass may remove, and who may own them.

    Built by :func:`clone_scope` from the queue's settings. A pass given none
    removes no clone.
    """

    settings: Settings
    backends: tuple[Backend, ...]
    """The enabled backends, named by an account, whose workers own their
    workspace (``requires_linux_user``)."""
    owners: frozenset[str]
    """The ``linux_user`` of every account of those backends."""

    def expected(self, task: Task) -> frozenset[str]:
        """The real paths these backends put ``task``'s workspace at."""
        found: set[str] = set()
        for backend in self.backends:
            try:
                workspace = backend.workspace(task, self.settings)
            except BackendUnavailable as exc:
                logger.warning(
                    "worktree reclaim: %s names no workspace for task %s: %s",
                    backend.name,
                    task.id,
                    exc,
                )
                continue
            if workspace is not None:
                found.add(os.path.realpath(workspace))
        return frozenset(found)


_SCOPE_PROBE = Task(id="reclaim-scope-probe", title="probe", prompt="probe")
"""A task that only asks a backend whether it gives tasks a workspace at all."""


def clone_scope(settings: Settings) -> CloneScope | None:
    """The :class:`CloneScope` of the queue whose settings are ``settings``, or
    ``None`` when no clone may be removed: no enabled account of a backend whose
    workers own their workspace has a ``linux_user``, or none of those backends
    gives a task a workspace of its own (an empty ``workspace_template``)."""
    backends: dict[str, Backend] = {}
    owners: set[str] = set()
    for account in settings.accounts:
        if not backend_enabled(settings.backends, account.backend):
            continue
        backend = load_backend(account.backend)
        if backend.requires_linux_user and account.linux_user:
            backends[backend.name] = backend
            owners.add(account.linux_user)
    scope = CloneScope(
        settings=settings, backends=tuple(backends.values()), owners=frozenset(owners)
    )
    return scope if scope.expected(_SCOPE_PROBE) else None


def _recorded_workspaces(queue_dir: Path, task_id: str) -> list[Path]:
    """The workspaces the task's state records (its own and each run's), in order.

    A state that is missing or unreadable records none here; the task's
    ``working_dir`` entry is kept with that reason, so nothing goes unreported.
    """
    path = state_file_path(queue_dir, task_id)
    try:
        if not path_stat.exists(path):
            return []
        state: TaskState = load_state(path)
    except (OSError, QueueIOError, QueueSchemaError) as exc:
        logger.warning("worktree reclaim: no workspaces read for task %s: %s", task_id, exc)
        return []
    recorded = [run.workspace for run in state.runs] + [state.workspace]
    found: dict[str, Path] = {}
    for raw in recorded:
        if raw is None:
            continue
        workspace = Path(raw)
        if not workspace.is_absolute():
            logger.warning(
                "worktree reclaim: task %s records a relative workspace %s; skipped",
                task_id,
                raw,
            )
            continue
        found.setdefault(os.path.realpath(workspace), workspace)
    return list(found.values())


def _deliverables_inside(task: Task, root: Path) -> tuple[str, ...]:
    """``task``'s ``deliverable_paths`` inside ``root``, relative to it.

    A relative deliverable is resolved against ``root``, as it is against the
    directory the worker ran in. An absolute path has no leading "~" to expand.
    """
    inside = (_inside(d if d.is_absolute() else root / d, root) for d in task.deliverable_paths)
    return tuple(rel for rel in inside if rel is not None)


def _inside(path: Path, root: Path) -> str | None:
    """``path`` relative to ``root`` (symlinks resolved), or None if outside."""
    try:
        rel = Path(os.path.realpath(path)).relative_to(os.path.realpath(root))
    except ValueError:
        return None
    return rel.as_posix()


def _task_yaml_paths(queue_dir: Path, task_dirs: Sequence[str]) -> Iterator[tuple[str, Path]]:
    """``(directory, path)`` for every task YAML in ``task_dirs``, in that order.

    ``todo/`` is listed exactly as the dispatcher lists it. Any other
    directory is skipped when it does not exist: ``done/`` is the queue's
    own convention, not something the runner creates.
    """
    for name in task_dirs:
        paths: Iterable[Path]
        if name == "todo":
            paths = iter_pending_tasks(queue_dir)
        else:
            directory = queue_dir / name
            if not directory.is_dir():
                continue
            paths = sorted(directory.glob("*.yaml"))
        for path in paths:
            yield name, path


def _task_entries(
    queue_dir: Path, task_dirs: Sequence[str], scope: CloneScope | None = None
) -> tuple[list[_TaskEntry], list[str], int]:
    """Every parseable task in ``task_dirs`` that names a working_dir, once per id."""
    entries: list[_TaskEntry] = []
    unparseable: list[str] = []
    found_in: dict[str, str] = {}
    scanned = 0
    for directory, path in _task_yaml_paths(queue_dir, task_dirs):
        scanned += 1
        try:
            task = load_task(path)
        except (QueueIOError, QueueSchemaError) as exc:
            logger.warning("worktree reclaim: skipping unparseable task %s: %s", path, exc)
            unparseable.append(path.stem if directory == "todo" else f"{directory}/{path.stem}")
            continue
        if task.id in found_in:
            # Counting both copies would report the task's worktree as shared
            # by two tasks and keep it forever.
            logger.warning(
                "worktree reclaim: task %s is in both %s/ and %s/; using the %s/ copy",
                task.id,
                found_in[task.id],
                directory,
                found_in[task.id],
            )
            continue
        found_in[task.id] = directory
        working_dir = _task_working_dir(task)
        if working_dir is not None:
            entries.append(
                _TaskEntry(
                    task_id=task.id,
                    working_dir=working_dir,
                    deliverables=_deliverables_inside(task, working_dir),
                )
            )
        own = None if working_dir is None else os.path.realpath(working_dir)
        expected = frozenset() if scope is None else scope.expected(task)
        for workspace in _recorded_workspaces(queue_dir, task.id):
            if os.path.realpath(workspace) == own:
                continue  # the attempt ran in the working_dir itself, judged above
            entries.append(
                _TaskEntry(
                    task_id=task.id,
                    working_dir=workspace,
                    deliverables=_deliverables_inside(task, workspace),
                    kind=Kind.CLONE,
                    expected=expected,
                )
            )
    return entries, unparseable, scanned


def _task_working_dir(task: Task) -> Path | None:
    """``task``'s absolute ``working_dir``, or None when it has none to judge."""
    if task.working_dir is None:
        return None
    try:
        working_dir = expand_task_path(task.working_dir, "working_dir")
    except TaskPathError as exc:
        # Its worktree cannot be found, so it is kept.
        logger.error("worktree reclaim: skipping task %s: %s", task.id, exc)
        return None
    if not working_dir.is_absolute():
        logger.warning(
            "worktree reclaim: task %s has a relative working_dir %s; skipped",
            task.id,
            working_dir,
        )
        return None
    return working_dir


def _lock_path(queue_dir: Path, settings: WorktreeReclaimSettings) -> Path | None:
    raw = settings.lock_file.strip()
    if not raw:
        return None
    try:
        path = expand_task_path(raw, "[worktree_reclaim].lock_file")
    except TaskPathError as exc:
        raise ReclaimError(str(exc)) from exc
    return path if path.is_absolute() else queue_dir / path


# ---------------------------------------------------------------------------
# the pass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    """A worktree that passed every check that needs no fetch."""

    task_id: str
    working_dir: Path
    branch: str | None
    """The task's branch; ``None`` for a clone, whose branches go with it."""
    worktree_path: Path
    """The path as git registered it (symlinks resolved); a clone's real path."""
    repo_root: Path
    """The repository's main worktree (or bare dir): where repo-level
    commands -- ``git fetch``, ``git worktree remove``, ``git branch -d`` -- run.
    A clone is its own."""
    deliverables: tuple[str, ...] = ()
    kind: Kind = Kind.WORKTREE
    user: str | None = None
    """The Linux user a clone's git calls and removal run as; ``None`` for a
    worktree, which is the supervisor's own."""

    @property
    def path(self) -> Path:
        """Where the checks look: a clone's real path, which is also the one
        removed, or a worktree's working_dir."""
        return self.worktree_path if self.kind is Kind.CLONE else self.working_dir


def _kept(
    task_id: str,
    working_dir: Path,
    reason: KeepReason,
    detail: str,
    *,
    branch: str | None = None,
    kind: Kind = Kind.WORKTREE,
) -> ReclaimResult:
    return ReclaimResult(
        task_id=task_id,
        working_dir=str(working_dir),
        outcome=Outcome.KEPT,
        branch=branch,
        reason=reason,
        detail=detail,
        kind=kind,
    )


def _screen_task(
    entry: _TaskEntry,
    *,
    queue_dir: Path,
    in_flight: frozenset[str],
    owners: dict[str, list[str]],
) -> ReclaimResult | None:
    """The checks a worktree and a clone share: completed, not in flight, not shared."""
    task_id, working_dir, kind = entry.task_id, entry.working_dir, entry.kind
    status, why = _task_status(queue_dir, task_id)
    if status != RECLAIMABLE_STATUS:
        return _kept(
            task_id,
            working_dir,
            KeepReason.STATUS,
            f"status={status}" if status else why,
            kind=kind,
        )
    if task_id in in_flight:
        return _kept(
            task_id,
            working_dir,
            KeepReason.IN_FLIGHT,
            "a dispatch thread still holds the task",
            kind=kind,
        )
    sharers = owners[os.path.realpath(working_dir)]
    if len(sharers) > 1:
        return _kept(
            task_id,
            working_dir,
            KeepReason.SHARED_WORKING_DIR,
            f"working_dir is named by {len(sharers)} tasks: {', '.join(sorted(sharers))}",
            kind=kind,
        )
    return None


def _clone_owner(workspace: Path, owners: Collection[str]) -> tuple[str | None, str]:
    """``(owner, "")`` when ``workspace`` is a clone that one of ``owners`` owns,
    else ``(None, why)``.

    ``workspace`` is the path as recorded, so a symlink in its last component is
    seen and refused (:func:`backends.agy.workspace.clone_problem`). Root and the
    supervisor's own user are refused whatever ``owners`` says. Raises
    :class:`OSError` when the workspace or its ``.git`` cannot be looked at.
    """
    uid = os.lstat(workspace).st_uid
    if uid == 0:
        return None, "the workspace is owned by root, not by a worker's own user"
    try:
        owner = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None, f"the workspace's owner, uid {uid}, has no user name"
    if not linux_user_mod.needs_sudo(owner):
        return None, (
            f"the workspace is owned by the supervisor's own user {owner}, "
            "not by a worker's own user"
        )
    if owner not in owners:
        return None, (
            f"the workspace is owned by {owner}, the linux_user of no account whose "
            "workers own their workspace"
        )
    problem = clone_problem(workspace, owner, uid)
    return (None, problem) if problem else (owner, "")


def _nesting(real: str, others: Iterable[tuple[str, str]]) -> str | None:
    """Why the clone at ``real`` holds, or is inside, another directory a task names."""
    for other, task_id in others:
        if other == real:
            continue
        if _inside(Path(other), Path(real)) is not None:
            return f"the clone holds {other}, which task {task_id} names"
        if _inside(Path(real), Path(other)) is not None:
            return f"the clone is inside {other}, which task {task_id} names"
    return None


def _screen_clone(
    entry: _TaskEntry,
    *,
    queue_dir: Path,
    in_flight: frozenset[str],
    owners: dict[str, list[str]],
    scope: CloneScope | None,
) -> ReclaimResult | _Candidate:
    """Apply every check on a workspace clone that needs no git."""
    kept = _screen_task(entry, queue_dir=queue_dir, in_flight=in_flight, owners=owners)
    if kept is not None:
        return kept
    task_id, workspace = entry.task_id, entry.working_dir

    def keep(reason: KeepReason, detail: str) -> ReclaimResult:
        return _kept(task_id, workspace, reason, detail, kind=Kind.CLONE)

    if scope is None:
        return keep(KeepReason.NOT_A_CLONE, "this pass removes no workspace clone")
    real = os.path.realpath(workspace)
    if real not in entry.expected:
        where = ", ".join(sorted(entry.expected)) or "none"
        return keep(
            KeepReason.NOT_A_CLONE,
            f"not where a backend puts this task's workspace (there: {where})",
        )
    nested = _nesting(real, ((d, t) for d, ts in owners.items() for t in ts))
    if nested is not None:
        return keep(KeepReason.SHARED_WORKING_DIR, nested)
    try:
        owner, why = _clone_owner(workspace, scope.owners)
    except OSError as exc:
        return keep(KeepReason.GIT_ERROR, _cannot_look("the clone", exc))
    if owner is None:
        return keep(KeepReason.NOT_A_CLONE, why)
    return _Candidate(
        task_id=task_id,
        working_dir=workspace,
        branch=None,
        worktree_path=Path(real),
        repo_root=Path(real),
        deliverables=entry.deliverables,
        kind=Kind.CLONE,
        user=owner,
    )


def _screen(
    entry: _TaskEntry,
    *,
    queue_dir: Path,
    settings: WorktreeReclaimSettings,
    in_flight: frozenset[str],
    owners: dict[str, list[str]],
    registries: dict[Path, list[_WorktreeRecord] | str],
) -> ReclaimResult | _Candidate:
    """Apply every check that needs no fetch, cheapest first."""
    task_id, working_dir = entry.task_id, entry.working_dir
    kept = _screen_task(entry, queue_dir=queue_dir, in_flight=in_flight, owners=owners)
    if kept is not None:
        return kept
    try:
        linked = path_stat.is_file(working_dir / ".git")
    except OSError as exc:
        return _kept(task_id, working_dir, KeepReason.GIT_ERROR, _cannot_look(".git", exc))
    if not linked:
        return _kept(
            task_id,
            working_dir,
            KeepReason.NOT_LINKED_WORKTREE,
            "a repository's main worktree (.git is a directory), not a linked worktree",
        )

    probe = _git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=working_dir,
        timeout_s=settings.git_timeout_s,
    )
    if probe.returncode != 0:
        return _kept(task_id, working_dir, KeepReason.GIT_ERROR, f"git rev-parse: {probe.message}")
    common_dir = Path(os.path.realpath(probe.stdout.strip()))
    registry = registries.get(common_dir)
    if registry is None:
        listing = _git(
            ["worktree", "list", "--porcelain"], cwd=working_dir, timeout_s=settings.git_timeout_s
        )
        registry = (
            _parse_worktree_list(listing.stdout)
            if listing.returncode == 0
            else f"git worktree list: {listing.message}"
        )
        registries[common_dir] = registry
    if isinstance(registry, str):
        return _kept(task_id, working_dir, KeepReason.GIT_ERROR, registry)

    real = Path(os.path.realpath(working_dir))
    record = next((r for r in registry if r.path == real), None)
    if record is None or record.is_main or record.bare:
        return _kept(
            task_id,
            working_dir,
            KeepReason.NOT_LINKED_WORKTREE,
            f"not a linked worktree of {common_dir}",
        )
    if record.locked is not None:
        return _kept(
            task_id,
            working_dir,
            KeepReason.LOCKED,
            f"git worktree lock: {record.locked or 'no reason given'}",
            branch=record.branch,
        )
    expected = settings.render_branch(task_id=task_id, worktree_name=working_dir.name)
    if record.branch != expected:
        actual = "a detached HEAD" if record.branch is None else f"branch {record.branch}"
        return _kept(
            task_id,
            working_dir,
            KeepReason.BRANCH_MISMATCH,
            f"{actual} is checked out; expected {expected}",
            branch=record.branch,
        )
    return _Candidate(
        task_id=task_id,
        working_dir=working_dir,
        branch=expected,
        worktree_path=record.path,
        repo_root=registry[0].path,
        deliverables=entry.deliverables,
    )


def _fetch(repo_root: Path, settings: WorktreeReclaimSettings, lock: Path | None) -> str | None:
    """Refresh ``<remote>/<parent_branch>``; return an error message or None.

    The explicit refspec updates the remote-tracking ref however the remote's
    own fetch refspec is configured. Runs under the hook lock because the hook
    fetches the same ref, and two concurrent fetches can fail on its ref lock.
    """
    parent = settings.parent_branch
    refspec = f"+refs/heads/{parent}:refs/remotes/{settings.remote}/{parent}"
    with _hook_lock(lock, settings.lock_timeout_s):
        res = _git(
            ["fetch", "--quiet", "--no-tags", settings.remote, refspec],
            cwd=repo_root,
            timeout_s=settings.git_timeout_s,
        )
    if res.returncode != 0:
        return f"git fetch {settings.remote} {parent} in {repo_root}: {res.message}"
    return None


def _result(
    cand: _Candidate,
    outcome: Outcome,
    *,
    reason: KeepReason | None = None,
    detail: str = "",
    forced: bool = False,
    discarded: tuple[str, ...] = (),
    branch_deleted: bool | None = None,
) -> ReclaimResult:
    return ReclaimResult(
        task_id=cand.task_id,
        working_dir=str(cand.working_dir),
        outcome=outcome,
        branch=cand.branch,
        reason=reason,
        detail=detail,
        forced=forced,
        discarded=discarded,
        branch_deleted=branch_deleted,
        kind=cand.kind,
    )


def _check_pushed(cand: _Candidate, settings: WorktreeReclaimSettings) -> ReclaimResult | None:
    """Keep a clone that holds a stash, or a commit no remote-tracking ref contains.

    A stash is work, and its older entries live only in the reflog of
    ``refs/stash``, so ``git stash list`` is asked first. Then every ref
    (``--all``: local branches, tags, notes, and the ``HEAD`` of the clone and
    of any worktree added to it) must be reachable from a remote-tracking ref.
    Those refs are read as they are, with no fetch: ``git push`` updates them, so
    a branch the worker pushed counts as pushed even if the remote has dropped
    it since. A clone with no remote-tracking ref at all has every commit
    unpushed, and is kept.
    """
    stashes = _git(
        ["stash", "list"], cwd=cand.path, timeout_s=settings.git_timeout_s, user=cand.user
    )
    if stashes.returncode != 0:
        return _result(
            cand,
            Outcome.KEPT,
            reason=KeepReason.GIT_ERROR,
            detail=f"git stash list: {stashes.message}",
        )
    entries = [line for line in stashes.stdout.splitlines() if line.strip()]
    if entries:
        return _result(
            cand,
            Outcome.KEPT,
            reason=KeepReason.DIRTY,
            detail=f"{len(entries)} stash entr{'y' if len(entries) == 1 else 'ies'}: {entries[0]}",
        )
    res = _git(
        ["rev-list", "--oneline", "--all", "--not", "--remotes"],
        cwd=cand.path,
        timeout_s=settings.git_timeout_s,
        user=cand.user,
    )
    if res.returncode != 0:
        return _result(
            cand, Outcome.KEPT, reason=KeepReason.GIT_ERROR, detail=f"git rev-list: {res.message}"
        )
    unpushed = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if unpushed:
        shown = "; ".join(unpushed[:_DIRT_SHOWN])
        more = len(unpushed) - _DIRT_SHOWN
        return _result(
            cand,
            Outcome.KEPT,
            reason=KeepReason.UNPUSHED,
            detail=f"{len(unpushed)} commit(s) on no remote ref: {shown}"
            + (f" (+{more} more)" if more > 0 else ""),
        )
    return None


def _check_merged(cand: _Candidate, settings: WorktreeReclaimSettings) -> ReclaimResult | None:
    """Keep ``cand`` unless its branch is an ancestor of the fetched parent."""
    merged_into = f"{settings.remote}/{settings.parent_branch}"
    ancestry = _git(
        ["merge-base", "--is-ancestor", f"refs/heads/{cand.branch}", f"refs/remotes/{merged_into}"],
        cwd=cand.repo_root,
        timeout_s=settings.git_timeout_s,
    )
    if ancestry.returncode == 0:
        return None
    if ancestry.returncode == 1:
        return _result(
            cand,
            Outcome.KEPT,
            reason=KeepReason.UNMERGED,
            detail=f"{cand.branch} is not an ancestor of {merged_into}",
        )
    return _result(
        cand,
        Outcome.KEPT,
        reason=KeepReason.GIT_ERROR,
        detail=f"git merge-base: {ancestry.message}",
    )


def _check_clean(
    cand: _Candidate, settings: WorktreeReclaimSettings
) -> ReclaimResult | tuple[str, ...]:
    """Keep ``cand`` if it holds work; else return the discardable paths."""
    try:
        blocking, discardable = _worktree_dirt(cand.path, settings, user=cand.user)
    except _ProbeError as exc:
        return _result(cand, Outcome.KEPT, reason=KeepReason.GIT_ERROR, detail=str(exc))
    if blocking:
        return _result(cand, Outcome.KEPT, reason=KeepReason.DIRTY, detail=_describe_dirt(blocking))
    for rel in cand.deliverables:
        try:
            present = path_stat.exists(cand.path / rel)
            is_dir = present and path_stat.is_dir(cand.path / rel)
        except OSError as exc:
            return _result(
                cand, Outcome.KEPT, reason=KeepReason.GIT_ERROR, detail=_cannot_look(rel, exc)
            )
        if not present:
            continue
        # A tracked deliverable is committed (and merged, by now); an
        # untracked one already failed the status check above. Only an
        # IGNORED one would vanish silently with the worktree.
        ignored = _git(
            ["check-ignore", "-q", "--", rel],
            cwd=cand.path,
            timeout_s=settings.git_timeout_s,
            user=cand.user,
        )
        if ignored.returncode == 0:
            return _result(
                cand,
                Outcome.KEPT,
                reason=KeepReason.DIRTY,
                detail=f"declared deliverable {rel} is gitignored; removal would delete it",
            )
        if ignored.returncode != 1:
            return _result(
                cand,
                Outcome.KEPT,
                reason=KeepReason.GIT_ERROR,
                detail=f"git check-ignore {rel}: {ignored.message}",
            )
        if is_dir:
            # The directory itself is not ignored, but a pattern may ignore what is in it
            # (`*.rds` with a deliverable `inst/output/`); `worktree remove --force` deletes those.
            inside = _git(
                [
                    "--literal-pathspecs",
                    "ls-files",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                    "-z",
                    "--",
                    rel,
                ],
                cwd=cand.path,
                timeout_s=settings.git_timeout_s,
                user=cand.user,
            )
            if inside.returncode != 0:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.GIT_ERROR,
                    detail=f"git ls-files {rel}: {inside.message}",
                )
            held = [name for name in inside.stdout.split("\0") if name]
            if held:
                shown = ", ".join(held[:_DIRT_SHOWN]) + (
                    f" (+{len(held) - _DIRT_SHOWN} more)" if len(held) > _DIRT_SHOWN else ""
                )
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.DIRTY,
                    detail=f"declared deliverable {rel} holds gitignored files ({shown}); "
                    "removal would delete them",
                )
    return tuple(discardable)


def _remove(
    cand: _Candidate,
    *,
    queue_dir: Path,
    settings: WorktreeReclaimSettings,
    lock: Path | None,
) -> ReclaimResult:
    """Re-verify under the hook lock, then remove the worktree and branch."""
    assert cand.branch is not None  # a worktree candidate always names its branch
    try:
        with _hook_lock(lock, settings.lock_timeout_s):
            # The first checks ran without the lock, possibly seconds ago:
            # the operator may have flipped the task back to pending, and the
            # hook may have handed the worktree to a new dispatch since.
            status, why = _task_status(queue_dir, cand.task_id)
            if status != RECLAIMABLE_STATUS:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.STATUS,
                    detail=f"status changed to {status or why} before removal",
                )
            try:
                still_there = path_stat.is_file(cand.working_dir / ".git")
            except OSError as exc:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.GIT_ERROR,
                    detail=_cannot_look(".git", exc),
                )
            if not still_there:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.GONE,
                    detail="the worktree disappeared before removal",
                )
            clean = _check_clean(cand, settings)
            if isinstance(clean, ReclaimResult):
                return clean
            forced = bool(clean)
            removed = _git(
                ["worktree", "remove", *(["--force"] if forced else []), str(cand.worktree_path)],
                cwd=cand.repo_root,
                timeout_s=settings.git_timeout_s,
            )
            if removed.returncode != 0:
                return _result(
                    cand,
                    Outcome.FAILED,
                    detail=f"git worktree remove: {removed.message}",
                    forced=forced,
                    discarded=clean,
                )
            deleted = _git(
                ["branch", "-d", "--", cand.branch],
                cwd=cand.repo_root,
                timeout_s=settings.git_timeout_s,
            )
            branch_deleted = deleted.returncode == 0
            logger.info(
                "reclaimed worktree %s (task %s, branch %s %s%s)",
                cand.working_dir,
                cand.task_id,
                cand.branch,
                "deleted" if branch_deleted else "kept",
                f", discarded {len(clean)} untracked path(s)" if forced else "",
            )
            return _result(
                cand,
                Outcome.RECLAIMED,
                detail=""
                if branch_deleted
                else f"git branch -d kept the branch: {deleted.message}",
                forced=forced,
                discarded=clean,
                branch_deleted=branch_deleted,
            )
    except _LockBusy as exc:
        return _result(cand, Outcome.KEPT, reason=KeepReason.LOCK_BUSY, detail=str(exc))


def _remove_clone(
    cand: _Candidate,
    *,
    queue_dir: Path,
    settings: WorktreeReclaimSettings,
    lock: Path | None,
    owners: Collection[str],
) -> ReclaimResult:
    """Re-verify a clone under the hook lock, then ``rm -rf`` it as its owner."""
    assert cand.user is not None
    try:
        with _hook_lock(lock, settings.lock_timeout_s):
            status, why = _task_status(queue_dir, cand.task_id)
            if status != RECLAIMABLE_STATUS:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.STATUS,
                    detail=f"status changed to {status or why} before removal",
                )
            try:
                still_there = path_stat.exists(cand.working_dir / ".git")
                resolved = Path(os.path.realpath(cand.working_dir))
                owner, why = (
                    _clone_owner(cand.working_dir, owners)
                    if still_there and resolved == cand.worktree_path
                    else (None, "")
                )
            except OSError as exc:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.GIT_ERROR,
                    detail=_cannot_look("the clone", exc),
                )
            if not still_there:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.GONE,
                    detail="the clone disappeared before removal",
                )
            if resolved != cand.worktree_path:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.NOT_A_CLONE,
                    detail=f"the workspace now leads to {resolved}, not {cand.worktree_path}",
                )
            if owner != cand.user:
                return _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.NOT_A_CLONE,
                    detail=why or f"the clone's owner changed from {cand.user} to {owner}",
                )
            unpushed = _check_pushed(cand, settings)
            if unpushed is not None:
                return unpushed
            clean = _check_clean(cand, settings)
            if isinstance(clean, ReclaimResult):
                return clean
            argv = ["rm", "-rf", "--one-file-system", "--", str(cand.worktree_path)]
            partial = (
                "; the removal may be partial: what is left has no .git, and later "
                "passes report it as partial"
            )
            try:
                removed = as_user.run_as_user(cand.user, argv, timeout=_CLONE_REMOVE_TIMEOUT_S)
            except as_user.AsUserError as exc:
                return _result(cand, Outcome.FAILED, detail=f"{exc}{partial}", discarded=clean)
            if removed.returncode != 0:
                message = removed.stderr.strip() or f"exit status {removed.returncode}"
                return _result(
                    cand,
                    Outcome.FAILED,
                    detail=f"rm -rf as {cand.user}: {message}{partial}",
                    discarded=clean,
                )
            logger.info(
                "reclaimed clone %s (task %s, as %s%s)",
                cand.working_dir,
                cand.task_id,
                cand.user,
                f", discarded {len(clean)} untracked path(s)" if clean else "",
            )
            return _result(cand, Outcome.RECLAIMED, discarded=clean)
    except _LockBusy as exc:
        return _result(cand, Outcome.KEPT, reason=KeepReason.LOCK_BUSY, detail=str(exc))


def _leftover(entry: _TaskEntry) -> ReclaimResult | None:
    """A ``partial`` result for a workspace where a backend puts the task's clone
    that is there but holds no ``.git``, or None.

    A removal cut short deletes ``.git`` early and leaves the rest; without this
    the directory would look like "nothing checked out" and never be reported.
    """
    if entry.kind is not Kind.CLONE or os.path.realpath(entry.working_dir) not in entry.expected:
        return None
    try:
        present = path_stat.stat_if_present(entry.working_dir, follow_symlinks=False)
    except OSError as exc:
        return _kept(
            entry.task_id,
            entry.working_dir,
            KeepReason.GIT_ERROR,
            _cannot_look("the clone", exc),
            kind=Kind.CLONE,
        )
    if present is None:
        return None
    return _kept(
        entry.task_id,
        entry.working_dir,
        KeepReason.PARTIAL,
        "the workspace is there but holds no .git: a removal that did not finish, or a "
        "clone never made; look at it and remove it by hand, as its owner",
        kind=Kind.CLONE,
    )


def reclaim_worktrees(
    queue_dir: Path,
    settings: WorktreeReclaimSettings,
    *,
    apply: bool,
    in_flight_task_ids: Collection[str] = (),
    limit: int | None = None,
    clones: CloneScope | None = None,
) -> ReclaimReport:
    """Reclaim (or, with ``apply=False``, report) finished tasks' worktrees.

    Parameters
    ----------
    queue_dir
        The queue root; must contain ``todo/``.
    settings
        The queue's ``[worktree_reclaim]`` section.
    apply
        ``False`` is a dry run: it fetches ``<remote>/<parent_branch>``
        (updating that one remote-tracking ref) but removes nothing.
    in_flight_task_ids
        Tasks a dispatch thread still holds; always kept.
    limit
        Stop after this many removals (or would-be removals); the rest are
        kept with reason ``limit``. ``None`` means unbounded.
    clones
        Which workspace clones may be removed (:func:`clone_scope`). ``None``
        removes none: each one found is kept and listed.

    Raises
    ------
    ReclaimError
        ``queue_dir`` is not a queue, ``limit`` is not positive, or
        ``lock_file`` cannot be opened.
    """
    queue_dir = require_queue_dir(queue_dir)
    if limit is not None and limit < 1:
        raise ReclaimError(f"limit must be at least 1, got {limit}")

    entries, unparseable, scanned = _task_entries(queue_dir, settings.task_dirs, clones)
    owners: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        owners[os.path.realpath(entry.working_dir)].append(entry.task_id)

    in_flight = frozenset(in_flight_task_ids)
    lock = _lock_path(queue_dir, settings)
    registries: dict[Path, list[_WorktreeRecord] | str] = {}
    results: list[ReclaimResult] = []
    by_repo: dict[Path, list[_Candidate]] = defaultdict(list)

    clone_candidates: list[_Candidate] = []
    for entry in sorted(entries, key=lambda e: (e.task_id, str(e.working_dir))):
        try:
            checked_out = path_stat.exists(entry.working_dir / ".git")
        except OSError as exc:
            # A directory the supervisor cannot search: not "nothing checked out", and not a
            # reason to abandon the pass over every other task.
            results.append(
                _kept(
                    entry.task_id,
                    entry.working_dir,
                    KeepReason.GIT_ERROR,
                    _cannot_look(".git", exc),
                    kind=entry.kind,
                )
            )
            continue
        if not checked_out:
            leftover = _leftover(entry)
            if leftover is not None:
                results.append(leftover)
            continue  # nothing checked out: never dispatched, or already reclaimed
        if entry.kind is Kind.CLONE:
            screened = _screen_clone(
                entry, queue_dir=queue_dir, in_flight=in_flight, owners=owners, scope=clones
            )
            if isinstance(screened, ReclaimResult):
                results.append(screened)
            else:
                clone_candidates.append(screened)
            continue
        verdict = _screen(
            entry,
            queue_dir=queue_dir,
            settings=settings,
            in_flight=in_flight,
            owners=owners,
            registries=registries,
        )
        if isinstance(verdict, ReclaimResult):
            results.append(verdict)
        else:
            by_repo[verdict.repo_root].append(verdict)

    errors: list[str] = []
    attempts = 0
    for repo_root, candidates in by_repo.items():
        try:
            fetch_error = _fetch(repo_root, settings, lock)
        except _LockBusy as exc:
            results.extend(
                _result(c, Outcome.KEPT, reason=KeepReason.LOCK_BUSY, detail=str(exc))
                for c in candidates
            )
            continue
        if fetch_error is not None:
            errors.append(fetch_error)
            results.extend(
                _result(c, Outcome.KEPT, reason=KeepReason.FETCH_FAILED, detail=fetch_error)
                for c in candidates
            )
            continue
        for cand in candidates:
            unmerged = _check_merged(cand, settings)
            if unmerged is not None:
                results.append(unmerged)
                continue
            if limit is not None and attempts >= limit:
                results.append(
                    _result(
                        cand,
                        Outcome.KEPT,
                        reason=KeepReason.LIMIT,
                        detail=f"this pass already reached its limit of {limit}",
                    )
                )
                continue
            clean = _check_clean(cand, settings)
            if isinstance(clean, ReclaimResult):
                results.append(clean)
                continue
            attempts += 1
            if apply:
                results.append(_remove(cand, queue_dir=queue_dir, settings=settings, lock=lock))
            else:
                results.append(
                    _result(cand, Outcome.WOULD_RECLAIM, forced=bool(clean), discarded=clean)
                )

    # A clone needs no fetch: a push updates the remote-tracking refs it is judged by.
    for cand in clone_candidates:
        unpushed = _check_pushed(cand, settings)
        if unpushed is not None:
            results.append(unpushed)
            continue
        if limit is not None and attempts >= limit:
            results.append(
                _result(
                    cand,
                    Outcome.KEPT,
                    reason=KeepReason.LIMIT,
                    detail=f"this pass already reached its limit of {limit}",
                )
            )
            continue
        clean = _check_clean(cand, settings)
        if isinstance(clean, ReclaimResult):
            results.append(clean)
            continue
        attempts += 1
        if apply:
            assert clones is not None  # only a scope makes a clone candidate
            results.append(
                _remove_clone(
                    cand, queue_dir=queue_dir, settings=settings, lock=lock, owners=clones.owners
                )
            )
        else:
            results.append(_result(cand, Outcome.WOULD_RECLAIM, discarded=clean))

    results.sort(key=lambda r: (r.task_id, r.working_dir))
    return ReclaimReport(
        applied=apply,
        remote=settings.remote,
        parent_branch=settings.parent_branch,
        tasks_scanned=scanned,
        results=tuple(results),
        unparseable_tasks=tuple(unparseable),
        errors=tuple(errors),
    )
