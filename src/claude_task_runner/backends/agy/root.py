"""The per-account root ``agy`` loads its hook and skills from (ADR-0045).

``agy`` reads ``<dir>/.agents/hooks.json`` and ``<dir>/.agents/skills/`` from every
``--add-dir <dir>``, and a ``--settings`` JSON cannot carry hooks. So the runner
builds one directory per account, outside every workspace (so no untracked file
lands in a task's repository) and outside the account's ``HOME`` (so the
operator's own interactive ``agy`` does not run the worker's guard), and passes it
with ``--add-dir``:

``<state>/<account>/root-<digest>/.agents/hooks.json``
    one ``PreToolUse`` hook with matcher ``*``: the guard
    (:mod:`claude_task_runner.backends.agy.guard`), then, if that cannot run at
    all, a printed deny. ``agy`` lets a call through when its hook cannot start,
    so the hook command ends in ``|| printf <deny>``.
``.../.agents/guard.json``
    what the guard needs: the operator's ``git-guard.sh``, the allowed tools and the
    paths no tool may write.
``.../.agents/skills/<name>/``
    a copy of each skill the worker needs, taken from the operator's skills
    directory, so a worker that edits a skill edits a copy.

The directory name carries a digest of its content and everything in it is
read-only, so a changed setting builds a new root and :func:`verify_root` can tell
whether a worker changed the one it used.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from claude_task_runner.backends.agy.guard import DENY_ON_ERROR, GuardConfig
from claude_task_runner.backends.agy.settings import AgySettings
from claude_task_runner.config.paths import TaskPathError, expand_config_dir, expand_task_path

HOOK_TIMEOUT_S = 25
"""``agy`` ends a hook at 30 s by default and then lets the call through; the guard
gives its own subprocess 10 s, so this stays between them."""

_PREFIX = "root-"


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


def hook_command(config_path: Path, *, python: str = sys.executable) -> str:
    """The command ``agy`` runs for each tool call: the guard, or a deny if it cannot run."""
    return (
        f"{shlex.quote(python)} -s -m claude_task_runner.backends.agy.guard "
        f"{shlex.quote(str(config_path))} || printf '%s\\n' {shlex.quote(DENY_ON_ERROR)}"
    )


def account_dir(state_dir: str, account: str) -> Path:
    """Where an account's roots live: ``<state_dir>/<account>``."""
    try:
        return expand_task_path(state_dir, "[backends.agy].state_dir") / account
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc


def _skill_files(settings: AgySettings) -> dict[str, bytes]:
    try:
        source = expand_task_path(settings.skills_source, "[backends.agy].skills_source")
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc
    files: dict[str, bytes] = {}
    for name in settings.skills:
        skill = source / name
        if not (skill / "SKILL.md").is_file():
            raise RootError(f"skill {name!r} is not in {source} (no {skill / 'SKILL.md'})")
        for path in sorted(p for p in skill.rglob("*") if p.is_file()):
            files[f".agents/skills/{name}/{path.relative_to(skill).as_posix()}"] = path.read_bytes()
    return files


def plan_root(
    settings: AgySettings, accounts: Path, config_dir: str, *, python: str = sys.executable
) -> tuple[RootFiles, Path]:
    """The files of the root for these settings, and the directory it goes in.

    ``accounts`` is the account's directory (:func:`account_dir`). The guard's
    protected paths are that directory, which holds every root of the account, and
    ``agy``'s own ``.gemini`` under the account's ``HOME``.
    """
    if not settings.git_guard:
        raise RootError("no [backends.agy].git_guard is set")
    try:
        git_guard = expand_task_path(settings.git_guard, "[backends.agy].git_guard")
        home = expand_config_dir(config_dir or "~")
    except TaskPathError as exc:
        raise RootError(str(exc)) from exc
    if not git_guard.is_file():
        raise RootError(f"[backends.agy].git_guard {git_guard} is not a file")
    guard = GuardConfig(
        git_guard=str(git_guard),
        allowed_tools=frozenset(settings.guard_allowed_tools),
        protected=(str(accounts), str(home / ".gemini")),
    )
    # The guard's config path is inside the root it belongs to, so the hook
    # command names it relative to where the root will be: fill it in after the
    # digest, which is of the config and the skills, not of the command.
    skills = _skill_files(settings)
    config_text = guard.to_json().encode()
    base = RootFiles({".agents/guard.json": config_text, **skills})
    root = accounts / f"{_PREFIX}{base.digest()}"
    hooks = {
        "guard": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command(root / ".agents" / "guard.json", python=python),
                            "timeout": HOOK_TIMEOUT_S,
                        }
                    ],
                }
            ]
        }
    }
    files = RootFiles(
        {**base.files, ".agents/hooks.json": (json.dumps(hooks, indent=2) + "\n").encode()}
    )
    return files, root


def _read_only(path: Path) -> None:
    for entry in sorted(path.rglob("*"), reverse=True):
        entry.chmod(
            stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
            if entry.is_dir()
            else stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
        )
    path.chmod(
        stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
    )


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

    The root's name carries the digest of its guard config and skills; the hook
    file is checked against the command a build would write. A file added, removed
    or changed (or the root gone) is a message.
    """
    if not root.is_dir():
        return f"the hook root {root} is gone"
    on_disk = read_root(root)
    names = set(on_disk.files)
    if ".agents/hooks.json" not in names or ".agents/guard.json" not in names:
        return f"the hook root {root} lost its hooks.json or guard.json"
    base = RootFiles({k: v for k, v in on_disk.files.items() if k != ".agents/hooks.json"})
    if root.name != f"{_PREFIX}{base.digest()}":
        return f"the hook root {root} no longer matches its digest: something in it changed"
    try:
        hooks = json.loads(on_disk.files[".agents/hooks.json"])
        command = hooks["guard"]["PreToolUse"][0]["hooks"][0]["command"]
        matcher = hooks["guard"]["PreToolUse"][0]["matcher"]
    except (ValueError, KeyError, IndexError, TypeError):
        return f"the hooks.json in {root} is not the one that was built"
    if (
        matcher != "*"
        or not isinstance(command, str)
        or str(root / ".agents" / "guard.json") not in command
        or not command.endswith(shlex.quote(DENY_ON_ERROR))
    ):
        return f"the hook command in {root} was changed"
    return None


def ensure_root(
    settings: AgySettings,
    account: str,
    config_dir: str,
    *,
    python: str = sys.executable,
) -> Path:
    """The root for ``account`` under ``settings``, built if it does not exist.

    Idempotent: the directory is named by its content, so the same settings find
    the same root. A new one is written beside it and renamed into place, so a
    worker never sees half of it. Raises :class:`RootError` when it cannot be built.
    """
    accounts = account_dir(settings.state_dir, account)
    files, root = plan_root(settings, accounts, config_dir, python=python)
    if root.exists():
        problem = verify_root(root)
        if problem is None:
            return root
        raise RootError(problem)
    accounts.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{root.name}.", dir=accounts))
    try:
        for name, data in files.files.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        _read_only(staging)
        os.replace(staging, root)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return root
