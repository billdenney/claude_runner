"""Pre/post-dispatch shell hooks.

The runner exposes generic shell hooks (per ADR-0013) so each project
can run arbitrary pre/post commands without runner code changes — e.g.
the ``tracking/sync_worktrees.py`` step the existing mAb queue runs.

Behaviour:

* **Pre-dispatch**: a non-zero exit aborts that task's dispatch. Stderr
  is captured and surfaced to the operator. The exit code says why
  (:func:`classify_pre_dispatch`, ADR-0026 and ADR-0042):

  ==========  ==========================================================
  exit code   meaning
  ==========  ==========================================================
  0           ready: the worker starts
  1           wait a while: re-checked after a cooldown that doubles
              with each exit 1 in a row
  66          blocked on input files, each named on stdout as
              ``BLOCKED_ON: <absolute path>``; held until one of them
              appears, changes or disappears
  79          not needed, the reason on stdout as ``NOT_NEEDED: <text>``;
              held for the operator's review until ``queue release``
  other       hard failure, counted toward the circuit breaker; so is a
              timeout, and a 66 or 79 without its stdout lines
  ==========  ==========================================================

* **Post-dispatch**: a non-zero exit logs a warning but does NOT mark
  the task failed — by then the actual claude work is done.

Environment variables exposed to the hook:

* ``$TASK_ID`` — the task's id
* ``$TASK_WORKING_DIR`` — where the attempt runs: :attr:`Task.working_dir`, or the
  backend's own workspace for the task (``[backends.agy].workspace_template``), or
  empty string
* ``$TASK_SOURCE_WORKING_DIR`` — :attr:`Task.working_dir` as the task names it, or
  empty string; the same as ``$TASK_WORKING_DIR`` unless the backend has its own
* ``$TASK_MODEL`` — the model the attempt runs: the task's own, or the tier row
  that serves it (ADR-0046)
* ``$ATTEMPT`` — the current attempt number (string, ``"1"``, ``"2"``, …)
* ``$SESSION_ID`` — current session id, or empty string

Hooks run as subprocesses with a configurable timeout. They are NOT
shell-evaluated by default — the configured command string is split
with :func:`shlex.split` and passed directly to ``subprocess.run``. To
opt into shell evaluation, prefix the command with ``shell:``::

    [hooks]
    pre_dispatch_command = "shell:cd $TASK_WORKING_DIR && python sync.py"
"""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from claude_task_runner.config.schema import HookSettings
from claude_task_runner.queue.schema import DEFAULT_MODEL, Task

logger = logging.getLogger(__name__)

EXIT_DEFER = 1
"""Pre-dispatch hook exit code: wait a while, then run the hook again."""

EXIT_BLOCKED_ON_INPUT = 66
"""Pre-dispatch hook exit code: blocked on the input files named on stdout.
``sysexits.h``'s ``EX_NOINPUT`` ("an input file did not exist or was not
readable"), which neither the shell nor the tools a hook usually runs exit
with."""

EXIT_NOT_NEEDED = 79
"""Pre-dispatch hook exit code: the task is not needed, for the reason on
stdout. The first code above the ``sysexits.h`` range (64-78), so it
carries no meaning of its own, and one no common tool exits with."""

BLOCKED_ON_PREFIX = "BLOCKED_ON: "
"""Starts each stdout line that names a file an exit-66 hook is blocked on."""

NOT_NEEDED_PREFIX = "NOT_NEEDED: "
"""Starts each stdout line that says why an exit-79 hook's task is not needed."""

PreDispatchKind = Literal["proceed", "defer", "blocked_on_input", "not_needed", "failed"]


class HookError(RuntimeError):
    """Hook subprocess failed or timed out."""


@dataclass(frozen=True)
class HookResult:
    """Outcome of one hook invocation."""

    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool


@dataclass(frozen=True)
class PreDispatchVerdict:
    """What a pre-dispatch hook's result asks of the runner (ADR-0042)."""

    kind: PreDispatchKind
    paths: tuple[str, ...] = ()
    """For ``blocked_on_input``: the absolute paths the hook named, each
    normalised (:func:`os.path.normpath`) and listed once, in the order the
    hook first named it."""
    reason: str = ""
    """For ``not_needed``: the ``NOT_NEEDED:`` text. For ``failed``: why the
    result breaks the contract, when it does (an exit 66 or 79 without its
    stdout lines); empty for a plain hard failure."""


def _marker_values(stdout: str, prefix: str) -> tuple[list[str], list[str]]:
    """The values of ``stdout``'s lines that start with ``prefix``, and the
    lines that start with its marker word but not with ``prefix`` itself
    (``BLOCKED_ON:/x``, a lowercase or missing space), which are malformed."""
    word = prefix.rstrip()
    values: list[str] = []
    malformed: list[str] = []
    for line in stdout.splitlines():
        if line.startswith(prefix):
            values.append(line[len(prefix) :])
        elif line.startswith(word):
            malformed.append(line)
    return values, malformed


def _blocked_on(result: HookResult) -> PreDispatchVerdict:
    """The verdict for an exit 66: each named path, or a contract violation."""
    values, malformed = _marker_values(result.stdout, BLOCKED_ON_PREFIX)
    bad = malformed + [
        f"{BLOCKED_ON_PREFIX}{v}"
        for v in values
        if not v.strip() or "\0" in v or not os.path.isabs(v)
    ]
    if bad:
        return PreDispatchVerdict(
            "failed",
            reason=(
                f"exit {EXIT_BLOCKED_ON_INPUT} (blocked on input) with a malformed stdout line: "
                f"{bad[0]!r}; each line must be '{BLOCKED_ON_PREFIX}<absolute path>'"
            ),
        )
    padded = [v for v in values if v != v.rstrip()]
    if padded:
        # Kept, the hold would wait for a file whose name ends in the
        # whitespace, which never appears: a hold that silently never ends.
        return PreDispatchVerdict(
            "failed",
            reason=(
                f"exit {EXIT_BLOCKED_ON_INPUT} (blocked on input) with a path that ends in "
                f"whitespace: {BLOCKED_ON_PREFIX + padded[0]!r}; the hold would wait for a "
                "file of that exact name, so print the path without it"
            ),
        )
    if not values:
        return PreDispatchVerdict(
            "failed",
            reason=(
                f"exit {EXIT_BLOCKED_ON_INPUT} (blocked on input) named no file: stdout needs "
                f"one '{BLOCKED_ON_PREFIX}<absolute path>' line per file it waits for"
            ),
        )
    # normpath folds the spellings of one path (``/q/./a``, ``/q//a``,
    # ``/q/x/../a``) into one entry. It is lexical: a ``..`` after a symlink
    # names the symlink's parent, not its target's.
    paths = dict.fromkeys(os.path.normpath(v) for v in values)
    return PreDispatchVerdict("blocked_on_input", paths=tuple(paths))


def _not_needed(result: HookResult) -> PreDispatchVerdict:
    """The verdict for an exit 79: its reason, or a contract violation."""
    values, malformed = _marker_values(result.stdout, NOT_NEEDED_PREFIX)
    texts = [v.strip() for v in values if v.strip()]
    if malformed or not texts:
        shown = f": {malformed[0]!r}" if malformed else ""
        return PreDispatchVerdict(
            "failed",
            reason=(
                f"exit {EXIT_NOT_NEEDED} (not needed) without a reason{shown}; stdout needs a "
                f"'{NOT_NEEDED_PREFIX}<why>' line"
            ),
        )
    return PreDispatchVerdict("not_needed", reason="; ".join(texts))


def classify_pre_dispatch(result: HookResult | None) -> PreDispatchVerdict:
    """What the pre-dispatch hook's ``result`` asks for; ``None`` (no hook
    configured) proceeds. See the exit-code table in this module's
    docstring. Marker lines are read only with their own exit code; one
    that comes with another code is logged as a WARNING, since the hook
    most likely meant that code."""
    if result is None or (not result.timed_out and result.exit_code == 0):
        return PreDispatchVerdict("proceed")
    if result.timed_out:
        return PreDispatchVerdict("failed")
    if result.exit_code == EXIT_BLOCKED_ON_INPUT:
        return _blocked_on(result)
    if result.exit_code == EXIT_NOT_NEEDED:
        return _not_needed(result)
    markers = ((BLOCKED_ON_PREFIX, EXIT_BLOCKED_ON_INPUT), (NOT_NEEDED_PREFIX, EXIT_NOT_NEEDED))
    for prefix, code in markers:
        if any(line.startswith(prefix.rstrip()) for line in result.stdout.splitlines()):
            logger.warning(
                "pre-dispatch hook %r printed %s lines but exited %d; they are read only "
                "with exit %d",
                result.command,
                prefix.rstrip(),
                result.exit_code,
                code,
            )
    if result.exit_code == EXIT_DEFER:
        return PreDispatchVerdict("defer")
    return PreDispatchVerdict("failed")


def _build_env(
    task: Task,
    *,
    attempt: int,
    session_id: str | None,
    backend: str | None = None,
    account: str | None = None,
    linux_user: str | None = None,
    model: str | None = None,
    source_working_dir: Path | None = None,
) -> dict[str, str]:
    """The environment a hook runs with.

    Both hooks also get ``TASK_BACKEND``, ``TASK_ACCOUNT`` and ``TASK_LINUX_USER``
    (empty: the supervisor's own): which backend ran the attempt, through which account,
    and as which Linux user. A pre-dispatch hook uses them to choose what workspace to
    make: for ``agy`` a clone the user owns, not a linked worktree of the operator's
    repository (ADR-0045 section 8); ``TASK_WORKING_DIR`` is where the runner expects
    it. **A hook that runs git in a workspace that user owns must run it as that user**
    (``sudo -n -u "$TASK_LINUX_USER" env HOME=... git -C "$TASK_WORKING_DIR" ...``): the
    workspace's ``.git/config`` is the user's to write, and git runs commands that
    config names (``core.fsmonitor``, hooks), which must not run as the operator.

    ``source_working_dir`` is the task's own ``working_dir`` when ``task`` carries the
    backend's workspace in its place (``TASK_SOURCE_WORKING_DIR``); ``None``: the same.
    """
    env = os.environ.copy()
    env["TASK_ID"] = task.id
    env["TASK_WORKING_DIR"] = str(task.working_dir) if task.working_dir else ""
    source = source_working_dir if source_working_dir is not None else task.working_dir
    env["TASK_SOURCE_WORKING_DIR"] = str(source) if source else ""
    env["TASK_MODEL"] = model or task.model or DEFAULT_MODEL
    env["ATTEMPT"] = str(attempt)
    env["SESSION_ID"] = session_id or ""
    if backend is not None:
        env["TASK_BACKEND"] = backend
        env["TASK_ACCOUNT"] = account or ""
        env["TASK_LINUX_USER"] = linux_user or ""
    return env


def _run_command(
    command: str,
    *,
    timeout_s: float,
    env: dict[str, str],
    cwd: Path | None,
) -> HookResult:
    """Execute the command, return a :class:`HookResult`.

    A ``shell:`` prefix toggles ``shell=True``; otherwise the command is
    parsed with :func:`shlex.split` for safer argument quoting.
    """
    use_shell = command.startswith("shell:")
    if use_shell:
        actual = command[len("shell:") :]
        argv: str | list[str] = actual
    else:
        argv = shlex.split(command)
        if not argv:
            raise HookError(f"empty command after parsing: {command!r}")

    timed_out = False
    try:
        completed = subprocess.run(
            argv,
            shell=use_shell,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
            cwd=str(cwd) if cwd else None,
        )
        return HookResult(
            command=command,
            exit_code=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            duration_s=0.0,  # subprocess.run doesn't expose; caller can wrap if needed
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (
            exc.stdout
            if isinstance(exc.stdout, str)
            else (exc.stdout or b"").decode("utf-8", errors="replace")
        )
        stderr = (
            exc.stderr
            if isinstance(exc.stderr, str)
            else (exc.stderr or b"").decode("utf-8", errors="replace")
        )
        return HookResult(
            command=command,
            exit_code=-1,
            stdout=stdout,
            stderr=stderr or f"hook timed out after {timeout_s}s",
            duration_s=float(timeout_s),
            timed_out=timed_out,
        )


def run_pre_dispatch(
    settings: HookSettings,
    task: Task,
    *,
    attempt: int,
    session_id: str | None = None,
    cwd: Path | None = None,
    backend: str | None = None,
    account: str | None = None,
    linux_user: str | None = None,
    model: str | None = None,
    source_working_dir: Path | None = None,
) -> HookResult | None:
    """Run the pre-dispatch hook, if configured.

    Returns ``None`` when no command is configured. The caller reads the
    result with :func:`classify_pre_dispatch`.
    """
    if not settings.pre_dispatch_command.strip():
        return None
    env = _build_env(
        task,
        attempt=attempt,
        session_id=session_id,
        backend=backend,
        account=account,
        linux_user=linux_user,
        model=model,
        source_working_dir=source_working_dir,
    )
    return _run_command(
        settings.pre_dispatch_command,
        timeout_s=settings.pre_dispatch_timeout_s,
        env=env,
        cwd=cwd,
    )


def run_post_dispatch(
    settings: HookSettings,
    task: Task,
    *,
    attempt: int,
    session_id: str | None,
    cwd: Path | None = None,
    backend: str | None = None,
    account: str | None = None,
    linux_user: str | None = None,
    model: str | None = None,
    source_working_dir: Path | None = None,
) -> HookResult | None:
    """Run the post-dispatch hook, if configured.

    Failure is logged but does NOT fail the task.
    """
    if not settings.post_dispatch_command.strip():
        return None
    env = _build_env(
        task,
        attempt=attempt,
        session_id=session_id,
        backend=backend,
        account=account,
        linux_user=linux_user,
        model=model,
        source_working_dir=source_working_dir,
    )
    return _run_command(
        settings.post_dispatch_command,
        timeout_s=settings.post_dispatch_timeout_s,
        env=env,
        cwd=cwd,
    )
