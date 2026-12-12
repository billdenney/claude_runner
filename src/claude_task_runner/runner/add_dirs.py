"""Resolve the ``--add-dir`` list passed to each dispatched ``claude``.

Claude Code's --print mode sandboxes the spawned agent to its ``cwd``;
reading or writing paths outside that scope is silently blocked. Tasks
in this runner routinely need access to three classes of out-of-cwd
paths: the queue's source files (papers/, from_people/, ...), the
queue's runtime state (.claude_task_runner/sidecar/, reports/), and
ad-hoc per-task extras the operator declared in the task YAML. The
``claude`` CLI exposes ``--add-dir <path>`` to widen the allowed
scope; this module is the single place that decides what gets passed.

Three sources, intersected and deduplicated:

* The queue directory itself (always-on). The sidecar protocol, the
  operator-deliverable reports/, and most source file layouts live
  here, so without this the runner is broken by default.
* ``task.additional_dirs`` from the task YAML (always honoured).
  Per-task explicit declaration; the operator's most precise lever.
* (Opt-in) ``[dispatch].auto_detect_paths_in_prompt`` — extract
  absolute paths from the prompt text and add the ones that resolve
  to existing directories. Off by default because false positives are
  common in prose-y prompts.

Missing paths emit a warning and are dropped; dispatch is not failed.
The runner's promise is "best-effort widen the sandbox"; if the
operator typoed a path, we'd rather dispatch with the wrong scope and
let the agent's first blocked read surface the typo via the normal
error path than refuse to dispatch and stall the queue.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import pwd
import re
from pathlib import Path

from claude_task_runner.config.paths import TaskPathError, expand_task_path
from claude_task_runner.queue.schema import Task

logger = logging.getLogger(__name__)

_ABSOLUTE_PATH_RE = re.compile(r"(?<![\w])/[A-Za-z0-9._/-]+")
"""Match a substring starting with ``/`` that looks like a filesystem
path. Deliberately restrictive: only letters, digits, dot, underscore,
slash, and hyphen. The negative lookbehind ``(?<![\\w])`` prevents
matching mid-word slashes inside URLs or already-quoted strings."""


def _normalize(task_id: str, path: Path, what: str) -> Path | None:
    """Return the resolved, absolute form for dedup comparisons.

    ``Path.resolve(strict=False)`` collapses ``..`` and symlinks where
    possible without raising on missing components. We don't need
    ``strict=True`` here because the existence check is a separate
    step. A path that cannot be expanded (a ``~user`` that names no
    user, a NUL byte) is ``None`` with a warning naming it as ``what``:
    like a missing path, it narrows the sandbox rather than failing the
    dispatch.
    """
    try:
        expanded = expand_task_path(path, what)
    except TaskPathError as exc:
        logger.warning("task %s: --add-dir skips an entry: %s", task_id, exc)
        return None
    try:
        return expanded.resolve(strict=False)
    except OSError:
        return expanded.absolute()


def _existing_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _detect_paths_in_prompt(prompt: str) -> list[Path]:
    """Extract absolute paths from prompt text, deduplicated in input order.

    The regex captures candidate substrings; the caller filters them
    to existing directories.
    """
    seen: set[str] = set()
    out: list[Path] = []
    for match in _ABSOLUTE_PATH_RE.finditer(prompt):
        token = match.group(0).rstrip(".,;:!?)")
        if token in seen:
            continue
        seen.add(token)
        out.append(Path(token))
    return out


def resolve_add_dirs(
    task: Task,
    queue_dir: Path,
    *,
    auto_detect: bool = False,
) -> list[Path]:
    """Return the deduplicated, validated list of dirs to pass via ``--add-dir``.

    Order is stable and meaningful for log readability:

    1. ``queue_dir`` (always first; the always-on entry).
    2. ``task.additional_dirs`` entries that resolve to existing dirs
       (in declared order, dedup'd against the queue dir and each
       other).
    3. If ``auto_detect`` is True, absolute paths found in
       ``task.prompt`` that resolve to existing directories (in first-
       seen order, dedup'd against everything above).

    Non-existent or non-directory paths in ``task.additional_dirs``,
    and paths that cannot be expanded, emit a warning and are skipped. Auto-detected non-matches are
    silently skipped (the regex catches many strings that aren't
    real dirs; warning each would be noise).
    """
    queue_norm = _normalize(task.id, queue_dir, "queue_dir")
    out: list[Path] = []
    seen_norm: set[Path] = set()

    if queue_norm is not None and _existing_dir(queue_norm):
        out.append(queue_norm)
        seen_norm.add(queue_norm)
    else:
        logger.warning(
            "task %s: queue_dir %s does not exist; --add-dir will not be widened to it",
            task.id,
            queue_dir,
        )

    for raw in task.additional_dirs:
        norm = _normalize(task.id, raw, "additional_dirs entry")
        if norm is None or norm in seen_norm:
            continue
        if not _existing_dir(norm):
            logger.warning(
                "task %s: additional_dirs entry %s is missing or not a directory; skipping",
                task.id,
                raw,
            )
            continue
        out.append(norm)
        seen_norm.add(norm)

    if auto_detect:
        for candidate in _detect_paths_in_prompt(task.prompt):
            # Prompts typically reference *files* by absolute path
            # (e.g. ``/queue/papers/X/X.pdf``); the agent needs read
            # access to the *containing directory*. Then dedup.
            normalized = _normalize(task.id, candidate, "path in the prompt")
            named = None if normalized is None else _directory_named_by(normalized)
            if named is None:
                continue
            if named in seen_norm:
                continue
            out.append(named)
            seen_norm.add(named)

    return out


def _existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _resolved(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return path.absolute()


@functools.cache
def _home_directories() -> frozenset[Path]:
    """The home directory of every account the system lists, and the running user's, resolved
    (a home that is a symlink, or lies under one, is compared by where it leads).

    Read once per process: the accounts a supervisor started with are the ones it protects.
    """
    homes: list[str] = []
    with contextlib.suppress(RuntimeError):  # no home directory can be determined
        homes.append(str(Path.home()))
    with contextlib.suppress(OSError):  # nothing lists the accounts; the running user's counts
        homes.extend(entry.pw_dir for entry in pwd.getpwall())
    return frozenset(_resolved(Path(home)) for home in homes if Path(home).is_absolute())


def _is_a_home_directory(path: Path) -> bool:
    """Whether ``path`` is a user's home directory: one an account lists (see
    :func:`_home_directories`), or, for the accounts a directory service does not list,
    ``/root`` or a directory directly under ``/home`` or ``/Users``."""
    resolved = _resolved(path)
    if resolved in _home_directories():
        return True
    return any(
        candidate == Path("/root") or candidate.parent in (Path("/home"), Path("/Users"))
        for candidate in (path, resolved)
    )


def _directory_named_by(path: Path) -> Path | None:
    """The existing directory a prompt path names, or the one that holds the file it names.

    An existing directory names itself, and an existing file the directory that holds it. A
    path that does not exist names a file only if its last part has a suffix (``report.md``),
    and then its directory, if that exists; without one it may be a directory the task will
    create, which names nothing yet, so it is skipped. Climbing past a missing part would
    hand the agent whichever ancestor exists, up to the user's home directory.

    Returns ``None`` too for the directories too coarse to be the point of a path in prose
    (``/`` and the top-level ones such as ``/home``) and for a user's home directory, which
    holds credentials and the agent's own configuration; a stray token is far more likely
    than a deliberate grant of the whole of it.
    """
    if _existing_dir(path):
        directory = path
    elif path.suffix or _existing_file(path):
        directory = path.parent
        if not _existing_dir(directory):
            return None
    else:
        return None
    if directory == directory.parent or directory.parent == Path(directory.parent.anchor):
        return None
    if _is_a_home_directory(directory):
        return None
    return directory
