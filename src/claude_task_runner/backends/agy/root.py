"""The per-account root ``agy`` loads its hook and skills from (ADR-0045).

``agy`` reads ``<dir>/.agents/hooks.json`` and ``<dir>/.agents/skills/`` from every
``--add-dir <dir>``, and a ``--settings`` JSON cannot carry hooks. So the runner
builds one directory per account, outside every workspace (so no untracked file
lands in a task's repository) and outside the worker's home (so the worker's own
interactive ``agy`` does not run its guard), and passes it with ``--add-dir``:

``<state_dir>/<account>/root-<digest>/.agents/hooks.json``
    one ``PreToolUse`` hook with matcher ``*``: the guard, run as
    ``<guard_python> -I <root>/.agents/guard.py <root>/.agents/guard.json``, then, if
    that cannot run at all, a printed deny. ``agy`` lets a call through when its hook
    cannot start, so the hook command ends in ``|| printf <deny>``.
``.agents/guard.py``
    a copy of :mod:`claude_task_runner.backends.agy.guard`, which uses only the standard
    library. The hook runs this copy, never the runner's source tree.
``.agents/git-guard.sh``
    a copy of the operator's ``git-guard.sh``, which the guard runs with ``--headless``.
``.agents/guard.json``
    what the guard needs: the tools it allows, the paths no tool may write, the home
    ``~`` stands for and the read roots.
``.agents/skills/<name>/``
    a copy of each skill the worker needs, taken from the operator's skills directory.

The directory name carries a digest of everything in it but ``hooks.json``, whose
content is fixed by the root's own path and the interpreter, and everything in it is
read-only and owned by the operator. So a changed setting, script or skill builds a new
root, and :func:`verify_root` can tell whether anything in one the worker used was
changed, including the guard, the script it runs and the interpreter it is run with.

The worker runs as its own Linux user, which can read the root and cannot write it or
the directories above it (the doctor checks that): file modes alone would not hold
against the user that owns them. See ADR-0045.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from claude_task_runner import path_stat
from claude_task_runner.backends.agy import guard as guard_module
from claude_task_runner.backends.agy.guard import DENY_ON_ERROR, GuardConfig
from claude_task_runner.backends.agy.settings import AgySettings
from claude_task_runner.clock import Clock, RealClock
from claude_task_runner.config.paths import (
    ConfigDirError,
    TaskPathError,
    expand_config_dir,
    expand_task_path,
)

logger = logging.getLogger(__name__)

HOOK_TIMEOUT_S = 25
"""``agy`` ends a hook at 30 s by default and then lets the call through; the guard
gives its own subprocess 12 s, so this stays between them."""

ROOT_PREFIX = "root-"
STAGING_PREFIX = f".{ROOT_PREFIX}"
"""A root is built in ``.root-<digest>.<random>`` and renamed to ``root-<digest>``."""
PRUNING_PREFIX = ".pruned-"
"""A root that is being removed is first renamed to ``.pruned-<name>.<pid>``, out of the
``root-*`` names the verification reads."""
STAGING_MAX_AGE_S = 3600
"""A staging directory older than this is the leftover of a build that was killed (a build
takes well under a second)."""
HOOKS_FILE = ".agents/hooks.json"
GUARD_FILE = ".agents/guard.py"
CONFIG_FILE = ".agents/guard.json"
GIT_GUARD_FILE = ".agents/git-guard.sh"
# git reads its hooks from one directory, so they get one of their own rather than
# sharing .agents with the guard: core.hooksPath names this, and anything else in it
# would be a file git looks for by name.
GITHOOKS_DIR = ".agents/githooks"
PREPARE_COMMIT_MSG_FILE = f"{GITHOOKS_DIR}/prepare-commit-msg"

_READ_ONLY_FILE = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
_READ_ONLY_DIR = _READ_ONLY_FILE | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
# A git hook git cannot execute is skipped without a word, so the one file in the root
# that git runs itself is read-only AND executable. Still not writable by the worker.
_READ_ONLY_EXEC = _READ_ONLY_DIR


class RootError(RuntimeError):
    """The root cannot be built; the message says why and is shown as the reason a
    capability is missing."""


@dataclass(frozen=True)
class RootFiles:
    """The content of a root: ``{path relative to the root: bytes}``."""

    files: dict[str, bytes]

    def digest(self) -> str:
        sha = hashlib.sha256()
        for name in sorted(self.files):
            sha.update(name.encode())
            sha.update(b"\0")
            sha.update(hashlib.sha256(self.files[name]).digest())
        return sha.hexdigest()[:16]


def hook_command(root: Path, python: str) -> str:
    """The command ``agy`` runs for each tool call: the guard, or a deny if it cannot run.

    ``-I`` runs Python isolated: no environment variables, no user site and neither the
    working directory nor the script's directory on ``sys.path``, so nothing a worker
    puts in its workspace can shadow a module the guard imports.
    """
    guard = shlex.quote(str(root / GUARD_FILE))
    config = shlex.quote(str(root / CONFIG_FILE))
    return (
        f"{shlex.quote(python)} -I {guard} {config} || printf '%s\\n' {shlex.quote(DENY_ON_ERROR)}"
    )


def hooks_text(root: Path, python: str) -> str:
    """The ``hooks.json`` of ``root``: a function of its path and the interpreter."""
    hooks = {
        "guard": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command(root, python),
                            "timeout": HOOK_TIMEOUT_S,
                        }
                    ],
                }
            ]
        }
    }
    return json.dumps(hooks, indent=2) + "\n"


def githooks_dir(root: Path) -> Path:
    """The directory ``core.hooksPath`` names for a worker under ``root``."""
    return root / GITHOOKS_DIR


def prepare_commit_msg_text(trailer: str) -> str:
    """The ``prepare-commit-msg`` hook that adds ``trailer`` as a ``Co-Authored-By``.

    Why a hook and not ``commit.template``: git ignores the template for
    ``git commit -m``, which is how an agent always commits, so a template would be
    configured, correct and never applied. ``prepare-commit-msg`` runs for ``-m`` too.

    ``--if-exists addIfDifferent`` keeps a human co-author already in the message and
    does not repeat a trailer the message already carries, so re-running it on a
    message that has it changes nothing.

    The hook never fails a commit. A commit refused because its trailer could not be
    written would cost a worker its run; a commit that lands without one costs a line
    of attribution. ``||`` and the final ``exit 0`` make that the worst case.
    """
    quoted = trailer.replace("'", "'\\''")
    return f"""\
#!/bin/sh
# Written by claude_task_runner ([backends.agy].commit_trailer). Read-only: the
# worker's user cannot change this file, and a root whose content changed fails
# verify_root at the next dispatch.
#
# $1 is the file holding the message, $2 how it was supplied.
case "${{2-}}" in
  commit|squash) exit 0 ;;  # an existing commit's message (--amend, -C, squash)
esac
git interpret-trailers --in-place --if-exists addIfDifferent \\
  --trailer 'Co-Authored-By: {quoted}' "$1" || :
exit 0
"""


def state_root(settings: AgySettings) -> Path:
    """``[backends.agy].state_dir``, expanded."""
    try:
        return expand_task_path(settings.state_dir, "[backends.agy].state_dir")
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc


def account_dir(settings: AgySettings, account: str) -> Path:
    """Where an account's roots live: ``<state_dir>/<account>``."""
    return state_root(settings) / account


def _read(path: Path) -> bytes:
    """``path``'s bytes; a file that cannot be read is a :class:`RootError`, which the
    callers turn into a typed refusal, not a bare ``OSError``."""
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RootError(f"cannot read {path}: {exc.strerror or exc}") from exc


def _skill_files(settings: AgySettings) -> dict[str, bytes]:
    try:
        source = expand_task_path(settings.skills_source, "[backends.agy].skills_source")
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc
    files: dict[str, bytes] = {}
    for name in settings.skills:
        skill = source / name
        try:
            present = path_stat.is_file(skill / "SKILL.md")
            members = sorted(p for p in skill.rglob("*") if path_stat.is_file(p)) if present else []
        except OSError as exc:
            raise RootError(f"skill {name!r} cannot be read from {source}: {exc}") from exc
        if not present:
            raise RootError(f"skill {name!r} is not in {source} (no {skill / 'SKILL.md'})")
        for path in members:
            files[f".agents/skills/{name}/{path.relative_to(skill).as_posix()}"] = _read(path)
    return files


def git_guard_script(settings: AgySettings) -> Path:
    """The operator's ``git-guard.sh``, as a readable file."""
    if not settings.git_guard:
        raise RootError("no [backends.agy].git_guard is set")
    try:
        script = expand_task_path(settings.git_guard, "[backends.agy].git_guard")
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc
    try:
        is_file = path_stat.is_file(script)
    except OSError as exc:
        raise RootError(f"[backends.agy].git_guard {script} cannot be read: {exc}") from exc
    if not is_file:
        raise RootError(f"[backends.agy].git_guard {script} is not a file")
    return script


def plan_root(settings: AgySettings, accounts: Path, home: str) -> tuple[RootFiles, Path]:
    """The files of the root for these settings, and the directory it goes in.

    ``accounts`` is the account's directory (:func:`account_dir`) and ``home`` the
    worker's home, which ``~`` and ``$HOME`` stand for in the guard. The paths the guard
    protects are the state directory, which holds every root of every account, and
    ``agy``'s own ``.gemini`` under that home.
    """
    script = git_guard_script(settings)
    # The guard reads ``~`` and ``$HOME`` through this, so it is the expanded home: a
    # literal ``~user`` in guard.json would leave read confinement and the .gemini write
    # protection comparing paths against text no path ever starts with.
    try:
        home = str(expand_config_dir(home)) if home else home
    except ConfigDirError as exc:
        raise RootError(str(exc)) from exc
    try:
        read_roots = tuple(
            str(expand_task_path(r, "[backends.agy].read_roots")) for r in settings.read_roots
        )
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc
    config = GuardConfig(
        allowed_tools=frozenset(settings.guard_allowed_tools),
        protected=(str(state_root(settings)), str(Path(home) / ".gemini")),
        home=home,
        read_roots=read_roots,
        bash=settings.guard_bash,
        hook_python=settings.guard_python,
    )
    files = {
        CONFIG_FILE: config.to_json().encode(),
        GUARD_FILE: _read(Path(guard_module.__file__)),
        GIT_GUARD_FILE: _read(script),
        **_skill_files(settings),
    }
    if settings.commit_trailer:
        files[PREPARE_COMMIT_MSG_FILE] = prepare_commit_msg_text(settings.commit_trailer).encode()
    base = RootFiles(files)
    return base, accounts / f"{ROOT_PREFIX}{base.digest()}"


def _make_read_only(path: Path) -> None:
    hooks = path / GITHOOKS_DIR
    for entry in sorted(path.rglob("*"), reverse=True):
        if entry.is_dir():
            entry.chmod(_READ_ONLY_DIR)
        elif entry.parent == hooks:
            entry.chmod(_READ_ONLY_EXEC)
        else:
            entry.chmod(_READ_ONLY_FILE)
    path.chmod(_READ_ONLY_DIR)


def _make_writable(path: Path) -> None:
    """Undo :func:`_make_read_only`, so a tree that is not wanted can be removed."""
    for entry in [path, *path.rglob("*")]:
        try:
            entry.chmod(stat.S_IRWXU if entry.is_dir() else stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            continue


def _remove(path: Path) -> None:
    """Remove a root or a staging directory, whatever its modes; best effort."""
    _make_writable(path)
    shutil.rmtree(path, ignore_errors=True)


def read_root(root: Path) -> RootFiles:
    """The content on disk of ``root``, in the form :class:`RootFiles` digests."""
    return RootFiles(
        {
            p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }
    )


def verify_root(root: Path) -> str | None:
    """Why ``root`` is not what was built, or ``None`` when it is.

    The root's name carries the digest of its content but ``hooks.json``: the guard,
    the copy of ``git-guard.sh``, the guard's config (which names the interpreter) and
    the skills. ``hooks.json`` is checked against the exact text a build writes for
    this path and interpreter. A file added, removed or changed, or the root gone, is
    a message.
    """
    if not root.is_dir():
        return f"the hook root {root} is gone"
    try:
        on_disk = read_root(root)
    except OSError as exc:
        return f"the hook root {root} cannot be read: {exc}"
    for needed in (HOOKS_FILE, CONFIG_FILE, GUARD_FILE, GIT_GUARD_FILE):
        if needed not in on_disk.files:
            return f"the hook root {root} lost {needed}"
    base = RootFiles({k: v for k, v in on_disk.files.items() if k != HOOKS_FILE})
    if root.name != f"{ROOT_PREFIX}{base.digest()}":
        return f"the hook root {root} no longer matches its digest: something in it changed"
    try:
        python = GuardConfig.from_json(on_disk.files[CONFIG_FILE].decode()).hook_python
    except (ValueError, UnicodeDecodeError) as exc:
        return f"the guard config in {root} cannot be read: {exc}"
    if on_disk.files[HOOKS_FILE].decode(errors="replace") != hooks_text(root, python):
        return f"the hooks.json in {root} is not the one that was built"
    return None


def verify_account(accounts: Path) -> str | None:
    """Why a hook root of the account is not as built, or ``None``.

    Every root the account has is checked, not only the current one: a run holds the
    root it started under, which a setting changed meanwhile has already superseded.
    Having none is a message too, since a run that finished must have had one.
    """
    roots = (
        sorted(p for p in accounts.glob(f"{ROOT_PREFIX}*") if p.is_dir())
        if accounts.is_dir()
        else []
    )
    checked = 0
    for root in roots:
        if not os.path.lexists(root):
            continue  # pruned since the listing: removal renames a root out of these names first
        problem = verify_root(root)
        if problem is not None:
            return problem
        checked += 1
    if not checked:
        return f"the account has no hook root under {accounts}"
    return None


def _record_use(root: Path, now: float) -> None:
    """Mark ``root`` as used now: it is pruned by the time since a dispatch last used it, not
    since it was built, so a root that has been current for a week is not removed the
    moment a setting supersedes it while a worker started under it still runs. The operator
    owns the root, and the owner may set a time on a directory it cannot write."""
    try:
        os.utime(root, (now, now))
    except OSError as exc:
        logger.warning("could not record the use of the hook root %s: %s", root, exc)


def _prune(accounts: Path, keep: Path, retention_s: int, now: float) -> None:
    """Remove what the account no longer needs; best effort.

    * Other roots not used for ``retention_s`` (:func:`_record_use`): a root a run still uses
      stays until it has gone that long unused (which is longer than any task runs). One is
      renamed out of the ``root-*`` names first, so that no verification sees a root that is
      half removed, and then removed.
    * What a killed process left: ``.pruned-*`` directories, and staging directories older
      than :data:`STAGING_MAX_AGE_S` (a younger one is a build in progress).

    One that is not removed costs a directory.
    """
    cutoff = now - retention_s
    for other in accounts.glob(f"{ROOT_PREFIX}*"):
        try:
            if other != keep and other.is_dir() and other.stat().st_mtime < cutoff:
                going = accounts / f"{PRUNING_PREFIX}{other.name}.{os.getpid()}"
                os.replace(other, going)
                _remove(going)
        except OSError:
            continue
    for leftover in accounts.glob(".*"):
        try:
            if not leftover.is_dir():
                continue
            if leftover.name.startswith(PRUNING_PREFIX) or (
                leftover.name.startswith(STAGING_PREFIX)
                and leftover.stat().st_mtime < now - STAGING_MAX_AGE_S
            ):
                _remove(leftover)
        except OSError:
            continue


def _make_searchable_dir(path: Path) -> None:
    """Create ``path`` if it is not there, readable and searchable by everyone.

    ``mkdir(mode=)`` is masked by the umask, and the worker's user enters this directory on
    the way to its hook root: one made under a restrictive umask (a hardened service's
    ``UMask=0077``) would be a root it cannot reach, which ``agy`` reads as no hook. A
    directory that is already there is the operator's to have set as they chose.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir()
    except FileExistsError:
        return
    path.chmod(0o755)


def ensure_root(
    settings: AgySettings, account: str, home: str, *, clock: Clock | None = None
) -> Path:
    """The root for ``account`` under ``settings``, built if it does not exist.

    Idempotent: the directory is named by its content, so the same settings find the
    same root. A new one is written beside it and renamed into place, so a worker never
    sees half of it. Two dispatches that build the same root at once are both fine:
    the one whose rename loses finds the other's root, checks it and uses it. Raises
    :class:`RootError` when it cannot be built.

    ``clock`` says when "now" is (ADR-0009): the time a used root is marked with, and the
    one the retention is counted from.
    """
    now = (clock or RealClock()).now().timestamp()
    accounts = account_dir(settings, account)
    files, root = plan_root(settings, accounts, home)
    if root.exists():
        problem = verify_root(root)
        if problem is None:
            _record_use(root, now)
            _prune(accounts, root, settings.root_retention_s, now)
            return root
        raise RootError(problem)
    try:
        _make_searchable_dir(state_root(settings))
        _make_searchable_dir(accounts)
        staging = Path(tempfile.mkdtemp(prefix=f".{root.name}.", dir=accounts))
    except OSError as exc:
        raise RootError(f"cannot build a hook root under {accounts}: {exc}") from exc
    try:
        for name, data in files.files.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (staging / HOOKS_FILE).write_text(hooks_text(root, settings.guard_python))
        _make_read_only(staging)
        try:
            os.replace(staging, root)
        except OSError:
            # Another dispatch built it first: use theirs if it is what this would be.
            if not (root.is_dir() and verify_root(root) is None):
                raise
            _remove(staging)
            _record_use(root, now)
            return root
    except BaseException as exc:
        _remove(staging)
        if isinstance(exc, OSError):
            raise RootError(f"cannot build the hook root {root}: {exc}") from exc
        raise
    _record_use(root, now)  # built now: the clock's time, not the file system's
    _prune(accounts, root, settings.root_retention_s, now)
    return root
