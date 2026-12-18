"""YAML I/O for the queue.

* ``load_task(path)`` — read a Task YAML.
* ``load_state(path)`` — read a TaskState YAML.
* ``write_state_atomic(state, path)`` — write a TaskState atomically.
* ``list_pending(queue_dir)`` — enumerate pending task YAMLs in ``todo/``.
* ``list_states(queue_dir)`` — enumerate ``.claude_task_runner/state/*.yaml``.
* ``require_queue_dir(queue_dir)`` — refuse a queue directory that is not
  there. The helpers that create the queue's subdirectories never create
  the queue directory itself.

Atomic writes use ``tempfile.NamedTemporaryFile`` + ``os.replace`` so
concurrent reads always see a complete file (key invariant 8 in
``docs/architecture.md``).

Reads parse with LibYAML's ``CSafeLoader`` when PyYAML was built with it
(see :func:`_yaml_loader`): every supervisor tick loads every task YAML
in ``todo/``, and on a 5,294-file queue that is ~11x faster than the
pure-Python ``SafeLoader``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeAlias, TypeVar, cast

import yaml
from pydantic import BaseModel, ValidationError
from yaml.composer import ComposerError
from yaml.nodes import Node
from yaml.resolver import BaseResolver

from claude_task_runner.filelock import LockTimeout, flock_exclusive
from claude_task_runner.once import first_time
from claude_task_runner.queue.schema import (
    CURRENT_SCHEMA_VERSION,
    READABLE_STATE_SCHEMA_VERSIONS,
    Task,
    TaskState,
)
from claude_task_runner.runner.effort_levels import RETIRED_EFFORT_LEVELS

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

MAX_YAML_BYTES = 1 * 1024 * 1024
"""Upper bound on a queue YAML file's size. Task/state YAMLs are a few
KB at most; a file this large is pathological (an accident or a crafted
billion-laughs-style payload) and is rejected before the YAML parser
gets a chance to expand it and stall the tick."""

MAX_YAML_DEPTH = 64
"""Upper bound on how deeply a queue YAML's nodes nest. The deepest
schema-valid document is five levels (``TaskState.runs[].usage.<field>``),
so no file that could validate comes near it. The bound exists because
both loaders recurse once per level while composing, so an unbounded
deep document makes ``SafeLoader`` raise ``RecursionError`` (~490
levels) and makes ``CSafeLoader`` on LibYAML 0.2.5 (bundled with PyYAML
6.0.3) overflow the C stack and SEGFAULT the process (~26,000 levels on
an 8 MiB stack, i.e. a 26 KB file, far under :data:`MAX_YAML_BYTES`).
LibYAML 0.2.6 (bundled with PyYAML 6.0.4) has its own limit of 1,000
levels, and its scanner reads a flow collection (``[[[...``) ahead of the
composer, so flow nesting that deep fails with LibYAML's "exceeded
maximum nesting depth" before this bound is reached; block nesting still
stops here. Either way :func:`_load_yaml` raises
:class:`QueueSchemaError`. Like :data:`MAX_YAML_BYTES` this is a
parser-safety bound, not an operator setting (ADR-0014): raising it far
enough would bring the segfault back."""


class QueueIOError(OSError):
    """Underlying I/O failed."""


class QueueSchemaError(ValueError):
    """A YAML file does not validate against the v2 schema."""


def require_queue_dir(queue_dir: Path) -> Path:
    """Return ``queue_dir`` resolved; raise unless it is an existing directory.

    Call this first wherever the queue directory comes from an operator
    or from the watchdog registry, since it may be mistyped, deleted or
    moved. :func:`queue_runtime_dir` and :func:`todo_dir` refuse such a
    directory too, but with a bare :class:`FileNotFoundError` from deep
    inside the command. Other code still creates the queue directory
    along with a subdirectory of its own, and a supervisor started on
    such a recreated, empty queue holds the per-user global lock; the
    real queue's supervisor then fails with "another supervisor is
    already running".

    Uses :func:`os.path.isdir`, as the watchdog tick does, so a path that
    cannot be examined, such as one under a directory the user may not
    search, counts as missing rather than raising
    :class:`PermissionError`.

    Raises
    ------
    NotADirectoryError
        ``queue_dir`` is missing, is not a directory, or cannot be
        examined.
    """
    resolved = queue_dir.resolve()
    if not os.path.isdir(resolved):
        raise NotADirectoryError(f"not an existing directory: {resolved}")
    return resolved


def queue_runtime_dir(queue_dir: Path) -> Path:
    """Resolve ``<queue>/.claude_task_runner/`` and ensure it exists.

    Creates the runtime directory and its subdirectories, never the
    queue directory itself: a missing ``queue_dir`` raises
    :class:`FileNotFoundError`. With ``parents=True`` every reader, such
    as ``queue states`` given a mistyped ``--queue``, created the queue
    and then reported it empty.
    """
    runtime = queue_dir / ".claude_task_runner"
    runtime.mkdir(exist_ok=True)
    (runtime / "state").mkdir(exist_ok=True)
    (runtime / "sidecar").mkdir(exist_ok=True)
    (runtime / "logs").mkdir(exist_ok=True)
    return runtime


def runtime_path(queue_dir: Path) -> Path:
    """``<queue>/.claude_task_runner/``, without creating it.

    For callers that only read: a status command reports a queue as it is,
    and must not create the runtime tree to look at it. Writers use
    :func:`queue_runtime_dir`, which creates it. A queue directory that is
    not there raises as :func:`queue_runtime_dir` does, so a missing
    runtime directory never stands for a missing queue.

    Raises
    ------
    FileNotFoundError
        ``queue_dir`` is missing, or a symlink to nothing.
    NotADirectoryError
        ``queue_dir`` is not a directory.
    """
    _require_existing_queue(queue_dir)
    return queue_dir / ".claude_task_runner"


def _require_existing_queue(queue_dir: Path) -> None:
    """Raise as :func:`runtime_path` documents unless ``queue_dir`` is a directory."""
    if not queue_dir.is_dir():
        if queue_dir.exists():
            raise NotADirectoryError(f"not a directory: {queue_dir}")
        raise FileNotFoundError(f"no such directory: {queue_dir}")


def state_file_path(queue_dir: Path, task_id: str) -> Path:
    """Like :func:`state_path_for`, without creating any directory."""
    return runtime_path(queue_dir) / "state" / f"{task_id}.yaml"


def iter_state_files(queue_dir: Path) -> Iterator[Path]:
    """Like :func:`list_state_files`, without creating the state directory:
    a queue that has none has no state files."""
    yield from sorted((runtime_path(queue_dir) / "state").glob("*.yaml"))


def todo_dir(queue_dir: Path) -> Path:
    """Resolve ``<queue>/todo/`` and ensure it exists.

    Like :func:`queue_runtime_dir`, never creates the queue directory
    itself: a missing ``queue_dir`` raises :class:`FileNotFoundError`.
    """
    todo = queue_dir / "todo"
    todo.mkdir(exist_ok=True)
    return todo


def state_dir(queue_dir: Path) -> Path:
    """Resolve the per-task state directory under runtime."""
    return queue_runtime_dir(queue_dir) / "state"


def _check_schema_version(
    payload: dict[str, Any], path: Path, readable: tuple[int, ...] = (CURRENT_SCHEMA_VERSION,)
) -> None:
    """Refuse a file whose ``schema_version`` this runner does not read. A version
    above every one in ``readable`` was written by a newer runner."""
    sv = payload.get("schema_version")
    if sv is None:
        # Older or unversioned files — record the omission but let pydantic
        # apply the v2 default. Operators should add the field manually.
        return
    if sv in readable:
        return
    if isinstance(sv, int) and not isinstance(sv, bool) and sv > max(readable):
        raise QueueSchemaError(
            f"{path}: schema_version={sv} was written by a newer runner; this runner "
            f"reads schema_version {', '.join(str(v) for v in readable)}. Upgrade the "
            "runner to read it"
        )
    raise QueueSchemaError(
        f"{path}: schema_version={sv} does not match supported version "
        f"{', '.join(str(v) for v in readable)}"
    )


class _DepthLimit(BaseResolver):
    """Loader mixin that rejects nesting deeper than :data:`MAX_YAML_DEPTH`.

    Both composers, PyYAML's pure-Python one and LibYAML's Cython one,
    call ``descend_resolver`` before composing each node and
    ``ascend_resolver`` after it, so counting here stops the recursion
    long before it gets dangerous, whichever loader is in use.
    """

    _depth = 0

    def descend_resolver(self, current_node: Node | None, current_index: Node | int | None) -> None:
        self._depth += 1
        if self._depth > MAX_YAML_DEPTH:
            # The hook sees only the parent, so point at the collection
            # being composed; the too-deep node starts inside it.
            raise ComposerError(
                "while composing a collection",
                None if current_node is None else current_node.start_mark,
                f"found a node nested more than {MAX_YAML_DEPTH} levels deep (MAX_YAML_DEPTH)",
            )
        # types-PyYAML before 6.0.12.20260815 leaves both hooks unannotated,
        # which strict mypy reports as untyped calls; newer stubs annotate
        # them, and ``unused-ignore`` keeps the ignore quiet there. The dev
        # extras require 6.0.12.20260815 or later, so only an older install
        # needs the ignore.
        super().descend_resolver(current_node, current_index)  # type: ignore[no-untyped-call, unused-ignore]

    def ascend_resolver(self) -> None:
        super().ascend_resolver()  # type: ignore[no-untyped-call, unused-ignore]
        self._depth -= 1


# Quoted so it is never evaluated: a PyYAML built without LibYAML has no
# yaml.CSafeLoader, and this module must still import there.
_SafeLoaderClass: TypeAlias = "type[yaml.SafeLoader] | type[yaml.CSafeLoader]"


@functools.cache
def _depth_limited(base: _SafeLoaderClass) -> _SafeLoaderClass:
    """``base`` with :class:`_DepthLimit` mixed in, built once per base."""
    return cast(_SafeLoaderClass, type(f"_DepthLimited{base.__name__}", (_DepthLimit, base), {}))


def _yaml_loader() -> _SafeLoaderClass:
    """The loader class ``_load_yaml`` parses with.

    LibYAML's ``CSafeLoader`` when PyYAML was built with it (the
    manylinux wheels are), else the pure-Python ``SafeLoader``. Both run
    PyYAML's Python resolver and constructor, so scalars resolve and
    objects build identically; only the scanners differ, and only on
    hand-written edge cases. ``CSafeLoader`` accepts a tab as separating
    whitespace (``key:<TAB>value``, a trailing tab), which ``SafeLoader``
    rejects; it rejects surrogate escapes (``"\\ud83d"``), ``%YAML``
    versions other than 1.1/1.2 and unknown ``%`` directives, which
    ``SafeLoader`` accepts. ``TestLoaderDivergence`` in
    ``tests/unit/test_store.py`` pins each difference.

    Resolved per call, so a test can simulate a PyYAML built without
    LibYAML by deleting ``yaml.CSafeLoader``.
    """
    return _depth_limited(getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        size = path.stat().st_size
        if size > MAX_YAML_BYTES:
            raise QueueSchemaError(
                f"{path}: file is {size} bytes, exceeds limit of {MAX_YAML_BYTES} bytes"
            )
        with path.open("rb") as fh:
            # Safe: _yaml_loader() is always a SafeLoader or CSafeLoader.
            data = yaml.load(fh, Loader=_yaml_loader())
    except OSError as exc:
        raise QueueIOError(f"failed to read {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise QueueSchemaError(f"{path}: invalid YAML: {exc}") from exc
    except QueueSchemaError:
        raise
    except ValueError as exc:
        # PyYAML's construct_yaml_int raises a bare ValueError for an
        # integer longer than the interpreter's digit limit (4300 by
        # default), such as a corrupt pid; QueueSchemaError is itself a
        # ValueError, hence the re-raise above.
        raise QueueSchemaError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise QueueSchemaError(f"{path}: top-level YAML must be a mapping")
    return data


def _validate(model: type[T], payload: dict[str, Any], path: Path) -> T:
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        # Translate the raw pydantic error into actionable authoring guidance
        # (unknown/missing/enum fields + a pointer to `queue template`). Bad
        # task YAMLs are a recurring authoring failure; a fixable message is
        # worth more than the pydantic dump.
        from .help import explain_validation_error

        raise QueueSchemaError(explain_validation_error(exc, path, model)) from exc


_RETIRED_TASK_KEYS: dict[str, str] = {
    "force_dispatch_in_eow": (
        "it overrode the end-of-week push's runtime guard, and ADR-0022 removed that push"
    ),
}
"""Keys a task YAML may still carry after they left :class:`Task`, each with
why it went. ``Task`` forbids unknown keys, so without this a file written
before a key was retired would stop loading and its task would never run."""


def _drop_retired_task_keys(payload: dict[str, Any], path: Path) -> None:
    """Remove retired keys from ``payload``, warning once per file and key: the
    orchestrator reloads every task YAML on every tick."""
    for key, reason in _RETIRED_TASK_KEYS.items():
        if key not in payload:
            continue
        del payload[key]
        if first_time("retired_task_key", path, key):
            logger.warning(
                "%s: ignoring the retired key %r (%s); delete it from the file",
                path,
                key,
                reason,
            )


def _rename_retired_effort(payload: dict[str, Any], path: Path) -> None:
    """Read a retired ``effort`` spelling as its current name, warning once per file.

    ``extra_high`` becomes ``xhigh`` (see
    :data:`~claude_task_runner.runner.effort_levels.RETIRED_EFFORT_LEVELS`).
    The ``claude`` CLI ignores an effort it does not know and runs at its
    default, so a task YAML written before the rename would otherwise
    quietly lose the effort it asks for. The file itself is not rewritten.
    """
    effort = payload.get("effort")
    if not isinstance(effort, str) or effort not in RETIRED_EFFORT_LEVELS:
        return
    renamed = RETIRED_EFFORT_LEVELS[effort]
    payload["effort"] = renamed
    if first_time("retired_effort", path, effort):
        logger.warning(
            "%s: reading effort %r as %r, the claude CLI's name; update the file",
            path,
            effort,
            renamed,
        )


def load_task(path: Path) -> Task:
    """Read and validate a single Task YAML."""
    payload = _load_yaml(path)
    _check_schema_version(payload, path)
    _drop_retired_task_keys(payload, path)
    _rename_retired_effort(payload, path)
    return _validate(Task, payload, path)


_RETIRED_STATE_KEYS = frozenset({"worker_boot_id", "worker_start_ticks"})
"""Keys a state YAML may hold that :class:`TaskState` does not define: a
worker's spawn identity, which the runner keeps in the attempt's identity
file beside its stream log (``runner.dispatcher.worker_identity_path``).
``TaskState`` forbids unknown keys, so :func:`load_state` drops these; the
next write of the state leaves them out."""


def load_state(path: Path) -> TaskState:
    """Read and validate a single TaskState YAML."""
    payload = _load_yaml(path)
    _check_schema_version(payload, path, READABLE_STATE_SCHEMA_VERSIONS)
    for key in _RETIRED_STATE_KEYS:
        payload.pop(key, None)
    return _validate(TaskState, payload, path)


def _model_to_yaml_dict(model: BaseModel) -> dict[str, Any]:
    """Pydantic-aware YAML dict: dump with mode='json' so datetimes /
    paths / enums become strings serializable by PyYAML.

    A field the model lists in ``OMIT_AT_DEFAULT`` is left out while it holds its
    default, so a file that sets nothing there reads on a runner that predates the
    field. Nested models (a state's run records) are trimmed the same way."""
    data = model.model_dump(mode="json", exclude_none=False)
    _omit_defaults(model, data)
    return data


def _omit_defaults(model: BaseModel, data: dict[str, Any]) -> None:
    """Drop from ``data`` (``model`` dumped) each ``OMIT_AT_DEFAULT`` field of
    ``model`` and of the models nested in it that holds its default."""
    for name in getattr(type(model), "OMIT_AT_DEFAULT", ()):
        default = type(model).model_fields[name].get_default(call_default_factory=True)
        if getattr(model, name) == default:
            data.pop(name, None)
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, BaseModel) and isinstance(data.get(name), dict):
            _omit_defaults(value, data[name])
        elif isinstance(value, list) and isinstance(data.get(name), list):
            for item, dumped in zip(value, data[name], strict=True):
                if isinstance(item, BaseModel) and isinstance(dumped, dict):
                    _omit_defaults(item, dumped)


def write_state_atomic(state: TaskState, path: Path) -> None:
    """Write a TaskState YAML via tempfile + ``os.replace``.

    Concurrent readers either see the previous version or the new one —
    never a torn file. ``path``'s parent must exist.
    """
    parent = path.parent
    if not parent.exists():
        raise QueueIOError(f"parent dir does not exist: {parent}")

    payload = _model_to_yaml_dict(state)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=parent,
        delete=False,
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as tmp:
        yaml.safe_dump(payload, tmp, sort_keys=False, default_flow_style=False)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` as JSON via tempfile + ``os.replace``, as
    :func:`write_state_atomic` writes YAML, then fsync the directory so the rename
    survives a crash. ``path``'s parent must exist."""
    parent = path.parent
    if not parent.exists():
        raise QueueIOError(f"parent dir does not exist: {parent}")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            delete=False,
            prefix=f".{path.name}.",
            suffix=".tmp",
        ) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(payload, tmp, indent=2, sort_keys=False, default=str)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        # A write that fails leaves no temp file behind in the directory.
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_task_atomic(task: Task, path: Path) -> None:
    """Write a Task YAML atomically. Mirrors :func:`write_state_atomic`."""
    parent = path.parent
    if not parent.exists():
        raise QueueIOError(f"parent dir does not exist: {parent}")

    payload = _model_to_yaml_dict(task)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=parent,
        delete=False,
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as tmp:
        yaml.safe_dump(payload, tmp, sort_keys=False, default_flow_style=False)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def list_pending_tasks(queue_dir: Path) -> Iterator[Path]:
    """Yield paths of every task YAML under ``<queue>/todo/`` in sorted order.

    Sorting by filename gives a deterministic dispatch order matching the
    operator's chosen ID prefixes (``001-``, ``002-``, ...).
    """
    todo = todo_dir(queue_dir)
    yield from sorted(todo.glob("*.yaml"))


def iter_pending_tasks(queue_dir: Path) -> Iterator[Path]:
    """Like :func:`list_pending_tasks`, without creating ``todo/``: a queue
    that has none has no tasks. A queue directory that is not there raises
    as :func:`runtime_path` does."""
    _require_existing_queue(queue_dir)
    yield from sorted((queue_dir / "todo").glob("*.yaml"))


def list_state_files(queue_dir: Path) -> Iterator[Path]:
    """Yield paths of every TaskState YAML in sorted order."""
    yield from sorted(state_dir(queue_dir).glob("*.yaml"))


def state_path_for(queue_dir: Path, task_id: str) -> Path:
    """Conventional path for a given task's state YAML."""
    return state_dir(queue_dir) / f"{task_id}.yaml"


STATE_LOCK_WAIT_S = 5.0
"""How long a writer waits for another's hold on a state file's lock
(:func:`state_write_lock`). A holder keeps it for one read and one write."""


_STATE_LOCK_SUFFIX = ".lock"


def state_lock_path(state_path: Path) -> Path:
    """``<id>.yaml.lock`` beside the state file ``state_path``. The listers
    glob ``*.yaml``, so they never take it for a state file. A holder removes
    it with its state file (:func:`remove_state_lock`), and
    :func:`remove_orphan_state_locks` removes one left without its state."""
    return state_path.with_name(state_path.name + _STATE_LOCK_SUFFIX)


def state_write_lock(state_path: Path) -> contextlib.AbstractContextManager[None]:
    """Hold the lock of the state file ``state_path`` for a read and the
    write that depends on it, so no other writer's write lands between them.

    An exclusive ``flock`` on :func:`state_lock_path`, waited for
    :data:`STATE_LOCK_WAIT_S` at most (:func:`filelock.flock_exclusive`,
    which raises :class:`filelock.LockTimeout` past it, and ``OSError`` when
    the lock file cannot be opened). ``flock`` belongs to the open file, so
    two threads of one process exclude each other as two processes do, and
    a holder that takes it a second time waits for itself. Every write of a
    task's state takes it, through :func:`try_state_write_lock`.
    """
    return flock_exclusive(state_lock_path(state_path), STATE_LOCK_WAIT_S)


@contextlib.contextmanager
def try_state_write_lock(state_path: Path) -> Iterator[LockTimeout | OSError | None]:
    """Run the block under :func:`state_write_lock` when it can be had.

    Yields ``None`` while the lock is held, or the error that refused it
    (:class:`filelock.LockTimeout`, or the ``OSError`` of opening the lock
    file, as when the state directory is missing), and then the block runs
    without it. Each caller decides what a refusal means for its write: skip
    it, or make it all the same, and logs which. An error the block raises
    passes through untouched.
    """
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(state_write_lock(state_path))
        except (LockTimeout, OSError) as exc:
            yield exc
        else:
            yield None


@dataclass(frozen=True)
class StateRecheck:
    """A state file read again, against ``seen``, the state read before it
    (:func:`recheck_state`)."""

    same: bool
    """Whether the file still holds ``seen``."""
    current: TaskState | None
    """What it holds now: ``None`` for no file, or one that did not load."""
    error: Exception | None = None
    """Why it did not load, when it did not; ``same`` is then ``False``."""


def recheck_state(
    state_path: Path, seen: TaskState | None, *, missing_as_empty: bool = False
) -> StateRecheck:
    """Read the state file ``state_path`` again and compare it with ``seen``.

    The shared step of every write decided from an earlier read; the caller
    holds the lock (:func:`state_write_lock`) and decides what a change, or a
    file that does not load, means for its write. ``seen`` is ``None`` when
    no file was there. A missing file is ``None``, or with
    ``missing_as_empty`` a new task's empty state, which is what a caller
    that built ``seen`` for a task with no file holds. Any other failure to
    load (a parse error, an unreadable file) comes back as ``error``.
    """
    try:
        current = load_state(state_path)
    except QueueIOError as exc:
        if not isinstance(exc.__cause__, FileNotFoundError):
            return StateRecheck(False, None, exc)
        empty = TaskState(task_id=seen.task_id) if missing_as_empty and seen is not None else None
        return StateRecheck(empty == seen, empty)
    except Exception as exc:
        return StateRecheck(False, None, exc)
    return StateRecheck(current == seen, current)


def remove_state_lock(state_path: Path) -> None:
    """Remove the lock file of the state file ``state_path``, which is gone.

    Only a holder of the lock calls this, inside :func:`state_write_lock`. A
    writer that opened the lock file before it went locks a new one once it
    has the old (:func:`filelock.flock_exclusive`), so the removal lets no two
    writers in at once. A lock file already gone is not an error; any other
    ``OSError`` propagates.
    """
    with contextlib.suppress(FileNotFoundError):
        state_lock_path(state_path).unlink()


def remove_orphan_state_locks(queue_dir: Path) -> list[Path]:
    """Remove each state lock file whose state file is gone, and return them.

    A lock file is made by the first writer that locks a state, and outlives
    a state file removed by hand, or a lock taken for a task with no state
    (``queue release`` of a task never run). Each is taken without waiting;
    one another writer holds, or one whose state file is back, is left alone.
    One that cannot be locked or removed is logged at WARNING and left for
    the next sweep; the sweep goes on. A queue with no state directory has
    none.
    """
    removed: list[Path] = []
    sdir = runtime_path(queue_dir) / "state"
    for lock in sorted(sdir.glob("*.yaml" + _STATE_LOCK_SUFFIX)):
        state_path = lock.with_name(lock.name.removesuffix(_STATE_LOCK_SUFFIX))
        if state_path.exists():
            continue
        try:
            with flock_exclusive(lock, 0.0):
                if state_path.exists():
                    continue
                remove_state_lock(state_path)
        except LockTimeout:
            continue
        except OSError as exc:
            logger.warning(
                "could not remove the lock file %s of a state that is gone: %s", lock, exc
            )
            continue
        removed.append(lock)
    return removed


def task_path_for(queue_dir: Path, task_id: str) -> Path:
    """Conventional path for a given task's input YAML under ``todo/``."""
    return todo_dir(queue_dir) / f"{task_id}.yaml"
