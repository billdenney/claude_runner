"""The doctor's checks for the ``agy`` backend (ADR-0045)."""

from __future__ import annotations

import errno
import glob
import grp
import os
import pwd
import re
import shlex
import shutil
import stat
import struct
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from claude_task_runner.as_user import AS_USER_TIMEOUT_S, AsUserError, Runner, can, run_as_user
from claude_task_runner.backends.agy import guard as guard_module
from claude_task_runner.backends.agy.modes import repair_argv
from claude_task_runner.backends.agy.root import RootError, account_dir, state_root
from claude_task_runner.backends.agy.settings import AgySettings, agy_settings, workspace_for
from claude_task_runner.backends.agy.workdir import empty_workdir
from claude_task_runner.config.linux_user import SudoUnavailable, needs_sudo, sudo_command
from claude_task_runner.config.paths import ConfigDirError, expand_config_dir, expand_task_path
from claude_task_runner.process_output import said
from claude_task_runner.queue.store import runtime_path

if TYPE_CHECKING:
    from claude_task_runner.config.schema import Settings
    from claude_task_runner.doctor.checks import CheckResult

AGY_MODELS_TIMEOUT_S = 60
"""``agy models`` asks the service for the list; it makes no model call."""

_MODEL_LINE = re.compile(r"^(?P<id>[a-z0-9][a-z0-9.\-]*)\t")


def _first_home(settings: Settings) -> str:
    for account in settings.accounts:
        if account.backend == "agy":
            return account.config_dir
    return ""


def _first_user(settings: Settings) -> str | None:
    for account in settings.accounts:
        if account.backend == "agy":
            return account.linux_user
    return None


def check_agy_binary(settings: Settings) -> CheckResult:
    """The ``agy`` binary must be on ``PATH``."""
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    exe = cfg.resolved_executable()
    if shutil.which(exe) is None:
        return CheckResult(
            name="agy_binary",
            status=CheckStatus.FAIL,
            detail=f"{cfg.executable!r} not found on PATH",
            remediation="Install the Antigravity CLI, or set [backends.agy].executable.",
        )
    user = _first_user(settings)
    if needs_sudo(user):
        got = can(str(user), "-x", exe)
        if got is None:
            return CheckResult(
                name="agy_binary",
                status=CheckStatus.FAIL,
                detail=f"could not ask whether {user} can execute {exe}",
                remediation=f"`sudo -n -u {user}` must work for the supervisor (see agy_isolation).",
            )
        if not got:
            return CheckResult(
                name="agy_binary",
                status=CheckStatus.FAIL,
                detail=f"{user} cannot execute {exe}",
                remediation=(
                    "Install agy where the worker's user can run it (e.g. /usr/local/bin/agy)."
                ),
            )
    return CheckResult(name="agy_binary", status=CheckStatus.PASS, detail=f"found at {exe}")


def check_agy_models(settings: Settings) -> CheckResult:
    """Every row of the model table is a model ``agy models`` lists, at each effort it names.

    ``agy`` lists ``<bare id>-<effort>`` for each effort a model has, and the runner
    passes the bare id with ``--effort``; a row naming an id or an effort that is not
    listed would be refused by ``agy`` at the first dispatch. Runs ``agy models`` as the
    first ``agy`` account (its login is the one that lists), from an empty directory.
    """
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    exe = cfg.resolved_executable()
    if shutil.which(exe) is None:
        return CheckResult(
            name="agy_models",
            status=CheckStatus.WARN,
            detail=f"skipped: {cfg.executable!r} not found on PATH (see agy_binary)",
        )
    env = dict(os.environ)
    home = _first_home(settings)
    user = _first_user(settings)
    try:
        argv = [exe, "models"]
        if home:
            home_path = str(expand_config_dir(home))
            if needs_sudo(user):
                argv = sudo_command(str(user), argv, home=home_path).argv
            else:
                env["HOME"] = home_path
        with empty_workdir("agy-doctor-") as empty:
            done = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=AGY_MODELS_TIMEOUT_S,
                check=False,
                cwd=empty,
                env=env,
            )
    except (ConfigDirError, SudoUnavailable, OSError, subprocess.SubprocessError) as exc:
        return CheckResult(
            name="agy_models",
            status=CheckStatus.WARN,
            detail=f"could not run `agy models`: {exc}",
            remediation="Sign in with the account's HOME (`HOME=<dir> agy login`).",
        )
    if done.returncode != 0:
        return CheckResult(
            name="agy_models",
            status=CheckStatus.WARN,
            detail=f"`agy models` exited {done.returncode}: {said(done.stdout, done.stderr)[:200]}",
            remediation="Sign in with the account's HOME (`HOME=<dir> agy login`).",
        )
    listed = {m["id"] for line in done.stdout.splitlines() if (m := _MODEL_LINE.match(line))}
    problems = [
        f"{name}: {row.agy_model}-{effort} is not listed"
        for name, row in sorted(cfg.model_table().items())
        for effort in row.efforts
        if f"{row.agy_model}-{effort}" not in listed
    ]
    if problems:
        return CheckResult(
            name="agy_models",
            status=CheckStatus.WARN,
            detail=f"{len(problems)} model row(s) name something `agy models` does not list",
            remediation="\n".join(problems),
        )
    return CheckResult(
        name="agy_models",
        status=CheckStatus.PASS,
        detail=f"{len(cfg.model_table())} model rows match",
    )


GUARD_PYTHON_TIMEOUT_S = 20


def _python_problem(python: str, run: Runner | None = None) -> str | None:
    """Why ``python -I guard.py`` does not run the guard, or ``None``.

    The guard is started with a config path that does not exist: an interpreter that runs it
    to the end prints the guard's own deny for an unreadable config, and one that cannot start
    or import what the guard needs prints nothing (and exits non-zero), which ``agy`` would
    read as no objection if the hook command did not print a deny itself.
    """
    try:
        done = (run or subprocess.run)(
            [python, "-I", guard_module.__file__, "/nonexistent/guard.json"],
            input="{}",
            capture_output=True,
            text=True,
            timeout=GUARD_PYTHON_TIMEOUT_S,
            check=False,
            cwd="/",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if done.returncode == 0 and done.stdout.strip() == guard_module.DENY_ON_ERROR:
        return None
    return f"exit status {done.returncode}: {said(done.stdout, done.stderr)[:200] or 'no output'}"


def check_agy_guard(settings: Settings) -> CheckResult:
    """The operator's guard is configured and passes its self-test; the skills are there.

    Without a working guard ``agy`` refuses every task that needs ``git_guard``, which
    is every task by default, so this is a FAIL when ``agy`` is in use.
    """
    from claude_task_runner.backends.agy import AgyBackend
    from claude_task_runner.capabilities import Capability
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    got = AgyBackend().capabilities(_first_home(settings), settings)
    missing = [c for c in Capability if c not in got.provided]
    if missing:
        return CheckResult(
            name="agy_guard",
            status=CheckStatus.FAIL,
            detail="agy cannot give: " + ", ".join(c.value for c in missing),
            remediation="\n".join(
                f"{c.value}: {got.refusals.get(c, 'not available')}" for c in missing
            ),
        )
    broken = _python_problem(cfg.guard_python)
    if broken is not None:
        return CheckResult(
            name="agy_guard",
            status=CheckStatus.FAIL,
            detail=f"the hook's python {cfg.guard_python} cannot run the guard: {broken}",
            remediation=(
                "Set [backends.agy].guard_python to a system interpreter that imports the "
                "standard library and that the worker's user can run. Until then the hook "
                "prints a deny for every tool call."
            ),
        )
    guard = str(expand_task_path(cfg.git_guard, "[backends.agy].git_guard"))
    return CheckResult(
        name="agy_guard",
        status=CheckStatus.PASS,
        detail=f"the guard {guard} allows git status and denies a force-push; the skills are present",
    )


def _writable_below(user: str | None, directory: str, run: Runner | None) -> str | bool | None:
    """The first path under ``directory`` that ``user`` can write, ``False`` if there is
    none, ``None`` when that cannot be asked.

    ``find -writable`` is run as ``user``, so it is that user's permissions it reports; a
    subdirectory ``user`` cannot enter is one it cannot write in, and find's complaint
    about it is not a failure to ask.
    """
    try:
        done = run_as_user(
            str(user),
            ["find", directory, "-writable", "-print", "-quit"],
            timeout=AS_USER_TIMEOUT_S * 4,
            run=run,
        )
    except AsUserError:
        return None
    hit = done.stdout.strip()
    if hit:
        return hit.splitlines()[0]
    complaints = [ln for ln in done.stderr.splitlines() if ln.strip()]
    if done.returncode == 0 or (complaints and all("Permission denied" in ln for ln in complaints)):
        return False
    return None


def _canary(user: str | None, run: Runner | None) -> str | None:
    """Why ``sudo -n -u <user> true`` does not work, or ``None``: no probe means anything
    until it does."""
    try:
        done = run_as_user(str(user), ["true"], run=run)
    except AsUserError as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired):
            return f"sudo -n -u {user} true did not answer in {AS_USER_TIMEOUT_S} s"
        return f"sudo -n -u {user} true could not run: {exc.__cause__ or exc}"
    if done.returncode != 0:
        why = said(done.stdout, done.stderr)[:200]
        return f"sudo -n -u {user} true exited {done.returncode}: {why or '(no message)'}"
    return None


def _expand_all(patterns: list[str]) -> tuple[list[str], list[str], list[str]]:
    """The paths the glob ``patterns`` match, the patterns that match nothing, and the
    entries that cannot be expanded at all (each with its reason)."""
    found: list[str] = []
    empty: list[str] = []
    unresolvable: list[str] = []
    for pattern in patterns:
        try:
            expanded = str(expand_task_path(pattern, "[backends.agy].unreadable_paths"))
        except ValueError as exc:
            unresolvable.append(str(exc))
            continue
        matches = sorted(glob.glob(expanded))
        if matches:
            found.extend(matches)
        else:
            empty.append(pattern)
    return found, empty, unresolvable


def _ancestors(path: Path) -> list[str]:
    """``path`` and every directory above it up to ``/``, those a user cannot rename an
    entry of (a sticky directory, as ``/tmp``) left out except ``path`` itself."""
    out = [str(path)]
    for parent in path.parents:
        try:
            sticky = bool(parent.stat().st_mode & stat.S_ISVTX)
        except OSError:
            sticky = False
        if not sticky:
            out.append(str(parent))
    return out


def _what_runs(cfg: AgySettings) -> list[tuple[str, str]]:
    """The interpreter, the shell and the ``agy`` binary the worker's hook and the worker
    itself run, each with its resolved path and the directory of both: ``(what, path)``."""
    found: list[tuple[str, str]] = []
    exe = cfg.resolved_executable()
    for what, path in (
        ("the hook's python", cfg.guard_python),
        ("the guard's bash", cfg.guard_bash),
        ("the agy binary", exe or ""),
    ):
        if not path:
            continue
        real = os.path.realpath(path)
        for candidate in (path, real, os.path.dirname(path), os.path.dirname(real)):
            if (what, candidate) not in found:
                found.append((what, candidate))
    return found


def check_agy_isolation(settings: Settings, *, run: Runner | None = None) -> CheckResult:
    """The ``agy`` user cannot reach what the guard cannot protect it from (ADR-0045 §8).

    The guard is a hook the worker's own user runs; the barrier is the Unix permissions
    around it. For each ``agy`` account's user this first checks that ``sudo -n -u <user>
    true`` works, since no answer means anything before that, then asks, as that user,
    whether it can:

    * read the state directory that holds the hook roots (it must), and write it, any
      directory above it up to ``/``, an account directory or a root in it (it must not);
    * write the interpreter and shell the hook runs, or the ``agy`` binary, or the
      directories they are in (it must not), which would let it replace what the guard
      runs as;
    * read the operator's credentials and keys (``[backends.agy].unreadable_paths``);
    * write anything at all in the operator's repositories (``operator_repos``), whose
      ``.git`` is where a hook would run as the operator.

    A FAIL names each. A probe that could not be asked is a FAIL as well: an isolation
    that was checked in part is not known to hold. So is an empty ``operator_repos``,
    which leaves the last check without anything to look at.
    """
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    users = sorted(
        {(a.linux_user, a.name) for a in settings.accounts if a.backend == "agy"},
        key=lambda pair: (pair[0] or "", pair[1]),
    )
    if not users:
        return CheckResult(name="agy_isolation", status=CheckStatus.PASS, detail="no agy account")
    problems: list[str] = []
    unchecked: list[str] = []
    try:
        state = state_root(cfg)
    except RootError as exc:
        return CheckResult(
            name="agy_isolation",
            status=CheckStatus.FAIL,
            detail=str(exc),
            remediation="Set [backends.agy].state_dir to a directory the operator owns.",
        )
    secrets, unmatched, unresolvable = _expand_all(cfg.unreadable_paths)
    for reason in unresolvable:
        problems.append(f"an [backends.agy].unreadable_paths entry cannot be resolved: {reason}")
    repos: list[str] = []
    for entry in cfg.operator_repos:
        try:
            repos.append(str(expand_task_path(entry, "[backends.agy].operator_repos")))
        except ValueError as exc:
            problems.append(f"an [backends.agy].operator_repos entry cannot be resolved: {exc}")
    if not repos and not cfg.operator_repos:
        problems.append(
            "[backends.agy].operator_repos is empty: no repository was checked, so nothing "
            "shows the agy user cannot write where a hook would run as the operator"
        )
    canaries: dict[str | None, str | None] = {}
    for user, account in users:
        if not needs_sudo(user):
            problems.append(
                f"account {account}: its linux_user {user!r} is the supervisor's own user, so "
                "nothing separates the worker from the operator"
            )
            continue
        if user not in canaries:
            canaries[user] = _canary(user, run)
        broken = canaries[user]
        if broken is not None:
            problems.append(f"{user}: {broken}; no isolation check can run")
            continue

        def ask(flag: str, path: str, user: str | None = user) -> bool | None:
            return can(str(user), flag, path, run)

        watched = _ancestors(state)
        reached = [str(state)]
        try:
            accounts_dir = account_dir(cfg, account)
        except RootError:
            accounts_dir = state / account
        if accounts_dir.is_dir():
            roots = [str(p) for p in sorted(accounts_dir.glob("root-*")) if p.is_dir()]
            watched.extend([str(accounts_dir), *roots])
            reached.extend([str(accounts_dir), *roots])
        # The hook is read from the root, so the user must be able to enter every directory on
        # the way to it: a state directory made under a restrictive umask is not one.
        above = [str(p) for p in state.parents]
        for flag, verb, paths in (("-r", "read", reached), ("-x", "enter", [*above, *reached])):
            for path in paths:
                got = ask(flag, path)
                if got is None:
                    unchecked.append(f"{user}: could not ask about {path}")
                elif not got:
                    problems.append(f"{user} cannot {verb} {path}, which leads to its hook roots")
        for path in watched:
            got = ask("-w", path)
            if got is None:
                unchecked.append(f"{user}: could not ask about {path}")
            elif got:
                problems.append(f"{user} can write {path}, which holds or leads to its guard")
        for what, path in _what_runs(cfg):
            if not Path(path).exists():
                continue
            got = ask("-w", path)
            if got is None:
                unchecked.append(f"{user}: could not ask about {path}")
            elif got:
                problems.append(f"{user} can write {path}, which is or holds {what}")
        for path in secrets:
            got = ask("-r", path)
            if got is None:
                unchecked.append(f"{user}: could not ask about {path}")
            elif got:
                problems.append(f"{user} can read {path}, a credential of the operator")
        for repo in repos:
            if not Path(repo).is_dir():
                unchecked.append(f"operator_repos names {repo}, which is not a directory")
                continue
            hit = _writable_below(user, repo, run)
            if hit is None:
                unchecked.append(f"{user}: could not look for writable paths under {repo}")
            elif hit:
                problems.append(
                    f"{user} can write {hit} in {repo}: it could plant code that runs as the "
                    "operator"
                )
    problems = list(dict.fromkeys(problems))
    unchecked = list(dict.fromkeys(unchecked))
    if problems or unchecked:
        lines = problems + [f"not checked: {note}" for note in unchecked]
        return CheckResult(
            name="agy_isolation",
            status=CheckStatus.FAIL,
            detail=(
                f"{len(problems)} way(s) the agy user reaches the operator's side"
                + (f", {len(unchecked)} check(s) that could not be made" if unchecked else "")
            ),
            remediation="\n".join(lines) + "\nSee docs/runbook.md, Adding an agy account.",
        )
    detail = (
        f"{', '.join(sorted({str(u) for u, _ in users}))} reads the hook roots, writes none of "
        "them or of what leads to them, and reads none of the operator's credentials"
    )
    if not secrets:
        # Not one file was asked about, so the credential check checked nothing.
        why = (
            "no entry matched a file: " + ", ".join(unmatched)
            if unmatched
            else "none is configured"
        )
        return CheckResult(
            name="agy_isolation",
            status=CheckStatus.WARN,
            detail=f"{detail}, but no credential was checked ([backends.agy].unreadable_paths: {why})",
            remediation=(
                "Name the operator's credentials and keys (globs allowed) in "
                "[backends.agy].unreadable_paths, so the doctor can show the agy user cannot "
                "read them."
            ),
        )
    if unmatched:
        # Some entries matched, so the check did look. The shipped defaults name credentials
        # a host may not have (no ``oauth-token``): the detail names the ones that matched nothing.
        detail += "; [backends.agy].unreadable_paths matched nothing for: " + ", ".join(unmatched)
    return CheckResult(name="agy_isolation", status=CheckStatus.PASS, detail=detail)


ACL_DEFAULT_XATTR = "system.posix_acl_default"
"""The extended attribute the kernel keeps a directory's default ACL in."""

ACL_ACCESS_XATTR = "system.posix_acl_access"
"""The extended attribute the kernel keeps a file's own (access) ACL in."""

UNWRITABLE_EXAMPLES = 3
"""How many of the worker's files the operator cannot read and write the doctor names."""

UNWRITABLE_SCAN_LIMIT = 20_000
"""How many files under one shared directory the doctor looks at for ones the operator
cannot read and write; past it the count is a lower bound and the detail says so."""

_ACL_VERSION = 2
_ACL_USER_OBJ = 0x01
_ACL_USER = 0x02
_ACL_GROUP_OBJ = 0x04
_ACL_GROUP = 0x08
_ACL_MASK = 0x10
_ACL_OTHER = 0x20
_ACL_HEADER = struct.Struct("<I")
_ACL_ENTRY = struct.Struct("<HHI")

PROBE_PREFIX = ".ctr-doctor-probe-"
"""The name a probe file starts with; the rest is random, so two doctors never meet."""

_PROBE_SCRIPT = (
    'p="$1/$2"; '
    'if (set -C; : > "$p"); then trap \'rm -f -- "$p"\' EXIT; '
    'if rm -- "$p"; then echo yes; else echo kept; fi; '
    "else echo no; fi"
)
"""Create ``$1/$2`` (never one that is there: ``set -C``), remove it, and say ``yes``;
``no`` when it could not be created, ``kept`` when it could not be removed. The trap is
armed only once the file is the probe's own, so a file already at that path is never
removed; it removes the probe on any other way out of the script that runs the trap."""


class AclUnreadable(Exception):
    """The default ACL of a directory could not be read (no ACL support, or no access)."""


def parse_posix_acl(blob: bytes) -> dict[tuple[int, int], int]:
    """The entries of a POSIX ACL in the kernel's xattr form, ``{(tag, id): perm}``; the id
    is ``-1`` for an entry that names no user or group. Raises :class:`ValueError` for
    another version or a truncated blob."""
    if len(blob) < _ACL_HEADER.size or (len(blob) - _ACL_HEADER.size) % _ACL_ENTRY.size:
        raise ValueError(f"an ACL of {len(blob)} bytes is not whole entries")
    (version,) = _ACL_HEADER.unpack_from(blob)
    if version != _ACL_VERSION:
        raise ValueError(f"ACL version {version} is not {_ACL_VERSION}")
    entries: dict[tuple[int, int], int] = {}
    for offset in range(_ACL_HEADER.size, len(blob), _ACL_ENTRY.size):
        tag, perm, ident = _ACL_ENTRY.unpack_from(blob, offset)
        entries[(tag, -1 if ident == 0xFFFFFFFF else ident)] = perm
    return entries


def default_acl(path: str) -> dict[tuple[int, int], int]:
    """The default ACL of the directory ``path`` (:func:`parse_posix_acl`), ``{}`` when it
    has none. Raises :class:`AclUnreadable` when it cannot be read."""
    return _read_acl(path, ACL_DEFAULT_XATTR)


def access_acl(path: str, mode: int) -> dict[tuple[int, int], int]:
    """The ACL that decides access to ``path``, whose mode is ``mode``: its own ACL, or,
    when it has none, the three entries its mode bits stand for. Raises
    :class:`AclUnreadable` when it cannot be read."""
    entries = _read_acl(path, ACL_ACCESS_XATTR)
    if entries:
        return entries
    return {
        (_ACL_USER_OBJ, -1): (mode >> 6) & 0o7,
        (_ACL_GROUP_OBJ, -1): (mode >> 3) & 0o7,
        (_ACL_OTHER, -1): mode & 0o7,
    }


def _read_acl(path: str, xattr: str) -> dict[tuple[int, int], int]:
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        raise AclUnreadable("this platform has no extended attributes")
    try:
        blob = getxattr(path, xattr, follow_symlinks=False)
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return {}
        raise AclUnreadable(f"{path}: {exc.strerror or exc}") from exc
    try:
        return parse_posix_acl(blob)
    except ValueError as exc:
        raise AclUnreadable(f"{path}: {exc}") from exc


def acl_permits(
    entries: dict[tuple[int, int], int],
    uid: int,
    groups: set[int],
    owner_uid: int,
    owner_gid: int,
    want: int,
) -> bool:
    """Whether a file with the ACL ``entries``, owned by ``owner_uid`` and the group
    ``owner_gid``, gives the user ``uid`` in ``groups`` every bit of ``want``, as the kernel
    decides (``posix_acl_permission``): the owner entry for the owner; else a named user
    entry, through the mask; else the first group entry that matches (the owning group or a
    named one) and holds all of ``want`` through the mask, and no access when some match
    and none does; else other."""
    mask = entries.get((_ACL_MASK, -1), 0o7)
    if uid == owner_uid:
        return entries.get((_ACL_USER_OBJ, -1), 0) & want == want
    if (_ACL_USER, uid) in entries:
        return entries[(_ACL_USER, uid)] & mask & want == want
    matched = False
    for (tag, ident), perm in entries.items():
        if (tag == _ACL_GROUP_OBJ and owner_gid in groups) or (
            tag == _ACL_GROUP and ident in groups
        ):
            matched = True
            if perm & mask & want == want:
                return True
    if matched:
        return False
    return entries.get((_ACL_OTHER, -1), 0) & want == want


@dataclass(frozen=True)
class _Sharer:
    """A user that makes files in a shared directory and uses the other's."""

    name: str
    uid: int
    gid: int
    """The group a file it makes gets, unless the directory is setgid."""
    groups: frozenset[int]


def _default_acl_problems(path: str, a: _Sharer, b: _Sharer) -> tuple[list[str], list[str]] | None:
    """What the default ACL of ``path`` keeps each of ``a`` and ``b`` from doing with what
    the other makes there, and the fixes; ``None`` when it cannot be read. A default ACL
    becomes the ACL of a file made in ``path``: its owner is the file's maker and its owning
    group the maker's group (the directory's, when the directory is setgid), so each
    ordered pair is judged with :func:`acl_permits` on those, wanting ``rwx``."""
    try:
        entries = default_acl(path)
        st = os.stat(path)
    except (AclUnreadable, OSError):
        return None
    if not entries:
        return (
            [
                f"{path} has no default ACL; one is required, since without it what {a.name} "
                f"or {b.name} makes there gets its maker's umask, and setgid alone does not "
                "give the other write access"
            ],
            [f"setfacl -d -m u:{a.name}:rwx,u:{b.name}:rwx {path}"],
        )
    problems: list[str] = []
    fixes: list[str] = []
    for maker, user in ((a, b), (b, a)):
        gid = st.st_gid if st.st_mode & stat.S_ISGID else maker.gid
        if not acl_permits(entries, user.uid, set(user.groups), maker.uid, gid, 0o7):
            problems.append(
                f"{path}: by its default ACL, {user.name} cannot read, write and enter what "
                f"{maker.name} makes there"
            )
            fixes.append(f"setfacl -d -m u:{user.name}:rwx {path}")
    return problems, fixes


def _write_probe(user: str, directory: str, run: Runner | None) -> str | None:
    """Why ``user`` cannot create and remove a file in ``directory``; ``None`` when it can.
    A real write: ``test -w`` can say no for a directory an ACL lets the user write. When
    the probe's own call does not answer cleanly, the probe is removed again as the user,
    since the supervisor may not be able to see that directory at all."""
    name = f"{PROBE_PREFIX}{uuid.uuid4().hex}"
    probe = os.path.join(directory, name)
    try:
        done = run_as_user(user, ["sh", "-c", _PROBE_SCRIPT, "sh", directory, name], run=run)
    except AsUserError as exc:
        why = f"the probe as {user} in {directory} could not run: {exc.__cause__ or exc}"
        return _with_cleanup(user, probe, run, why)
    answer = (done.stdout or "").strip()
    if done.returncode == 0 and answer == "yes":
        return None
    if done.returncode == 0 and answer == "no":
        why = (done.stderr or "").strip()[:200]
        return f"{user} cannot create a file in {directory}" + (f": {why}" if why else "")
    if done.returncode == 0 and answer == "kept":
        why = f"{user} can create a file in {directory} but not remove it"
        return _with_cleanup(user, probe, run, why)
    why = (
        f"the probe as {user} in {directory} exited {done.returncode}: "
        f"{said(done.stdout, done.stderr)[:200] or '(no message)'}"
    )
    return _with_cleanup(user, probe, run, why)


def _with_cleanup(user: str, probe: str, run: Runner | None, why: str) -> str:
    """``why``, after removing ``probe`` as ``user`` (``rm -f``, so a probe never made is
    no error), and naming the probe when that removal did not work."""
    try:
        done = run_as_user(user, ["rm", "-f", "--", probe], run=run)
    except AsUserError as exc:
        failed = f"{exc.__cause__ or exc}"
    else:
        if done.returncode == 0:
            return why
        failed = said(done.stdout, done.stderr)[:200] or f"rm exited {done.returncode}"
    return (
        f"{why}; the doctor's probe {probe} may be left behind ({failed}): remove it by "
        "hand if it is there"
    )


def _workspace_parent(template: str) -> Path | None:
    """The directory that holds every workspace ``template`` makes: the deepest one whose
    path does not depend on the task. ``None`` for an empty template."""
    marker = f"ctr-doctor-{uuid.uuid4().hex}"
    path = workspace_for(template, marker)
    if path is None:
        return None
    while marker in str(path):
        path = path.parent
    return path


def _refuser(path: Path) -> tuple[Path, int]:
    """The first directory on the way to ``path`` that this process may not use, and the
    access it lacks there (``os.X_OK`` to pass through, ``R_OK | X_OK`` to list ``path``).
    ``path`` itself when nothing on the way says no."""
    for above in reversed(path.parents):
        if not os.access(above, os.X_OK):
            return above, os.X_OK
    return path, os.R_OK | os.X_OK


def _owner(path: Path) -> str | None:
    """The name of the user that owns ``path``, its uid when it has no name, or ``None``
    when ``path`` cannot be looked at."""
    try:
        uid = path.stat().st_uid
    except OSError:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _group_note(path: Path, need: int) -> str:
    """Why this process lacks access its user would have: ``path``'s group is one the user
    belongs to and the process does not have (the user joined it after the process's
    session, its systemd user manager, started), and that group's mode bits on ``path``
    give ``need``. Empty otherwise, and for the owner, whose own bits decide."""
    try:
        st = path.stat()
        group = grp.getgrgid(st.st_gid)
        me = pwd.getpwuid(os.getuid())
    except (OSError, KeyError):
        return ""
    if st.st_uid == os.getuid() or st.st_gid in os.getgroups() or st.st_gid == os.getegid():
        return ""
    bits = {os.R_OK: 0o040, os.W_OK: 0o020, os.X_OK: 0o010}
    if any(need & flag and not st.st_mode & bit for flag, bit in bits.items()):
        return ""
    if me.pw_name in group.gr_mem or me.pw_gid == st.st_gid:
        return (
            f"; {me.pw_name} is in its group {group.gr_name}, which would let it in, but the "
            "running process is not (a group joined after the systemd user manager started "
            "reaches it only after a full logout or a reboot), so use an ACL"
        )
    return ""


def _cannot_list(path: Path, me: str, *, holds_workspaces: bool) -> tuple[str, str | None] | None:
    """Why this process cannot list ``path``, and the ACL that would let it (``None`` when
    there is none to give), or ``None`` when it can. The fix is for the directory that
    refused, set by its owner: ``x`` on a directory on the way, ``rx`` on ``path`` (and its
    default, for the directory of the workspaces)."""
    try:
        with os.scandir(path) as entries:
            next(entries, None)
        return None
    except FileNotFoundError:
        return f"{path}: it does not exist", None
    except OSError as exc:
        reason = exc.strerror or str(exc)
    where, need = _refuser(path)
    owner = _owner(where)
    if owner is None:
        return f"{path}: {reason}", None
    sudo = "sudo" if owner == "root" else f"sudo -u {owner}"
    if where != path:
        line = f"{path}: {reason} at {where}{_group_note(where, need)}"
        return line, f"{sudo} setfacl -m u:{me}:x {where}"
    acl = f"-m u:{me}:rx -m d:u:{me}:rx" if holds_workspaces else f"-m u:{me}:rx"
    return f"{path}: {reason}{_group_note(path, need)}", f"{sudo} setfacl {acl} {path}"


def _supervisor_lists(directory: Path, me: str) -> list[tuple[str, str | None]]:
    """What the supervisor cannot list, with the fix for each: ``directory`` and each
    directory in it (each a workspace), by a real listing, as the dispatch does before it
    starts a worker."""
    refused = _cannot_list(directory, me, holds_workspaces=True)
    if refused is not None:
        return [refused]
    try:
        with os.scandir(directory) as entries:
            inside = sorted(Path(e.path) for e in entries if e.is_dir(follow_symlinks=False))
    except OSError as exc:
        return [(f"{directory}: {exc.strerror or exc}", None)]
    return [r for p in inside if (r := _cannot_list(p, me, holds_workspaces=False)) is not None]


def _unwritable_files(
    root: str, worker_uid: int, operator: _Sharer, *, limit: int | None = None
) -> tuple[int, list[str], bool]:
    """How many regular files under ``root`` that ``worker_uid`` owns the operator cannot
    both read and write, by the ACL or mode each has now, the first few of them, and whether every file
    was looked at (``False`` once ``limit`` files, by default :data:`UNWRITABLE_SCAN_LIMIT`,
    have been). Symbolic links are not followed; a file or directory that cannot be looked
    at is passed over."""
    limit = UNWRITABLE_SCAN_LIMIT if limit is None else limit
    count = 0
    seen = 0
    examples: list[str] = []
    for top, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            if seen >= limit:
                return count, examples, False
            seen += 1
            path = os.path.join(top, name)
            try:
                st = os.lstat(path)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != worker_uid:
                    continue
                entries = access_acl(path, st.st_mode)
            except (OSError, AclUnreadable):
                continue
            if not acl_permits(
                entries, operator.uid, set(operator.groups), st.st_uid, st.st_gid, os.R_OK | os.W_OK
            ):
                count += 1
                if len(examples) < UNWRITABLE_EXAMPLES:
                    examples.append(path)
    return count, examples, True


def _group_members(gid: int) -> set[str] | None:
    """The users in group ``gid``, by the group database and each user's primary group;
    ``None`` when the group is not known."""
    try:
        members = set(grp.getgrgid(gid).gr_mem)
    except KeyError:
        return None
    members |= {login.pw_name for login in pwd.getpwall() if login.pw_gid == gid}
    return members


def _broad_setgid_group(root: str, sharers: set[str]) -> str | None:
    """A warning when ``root`` is setgid to a group with members beyond ``sharers``: what
    is made there takes that group, and the group read and write the runner gives the
    worker's files
    after each run reaches every member where a file has no ACL of its own."""
    try:
        st = os.stat(root)
    except OSError:
        return None
    if not st.st_mode & stat.S_ISGID:
        return None
    members = _group_members(st.st_gid)
    if members is None:
        return (
            f"{root} is setgid to group {st.st_gid}, which this host cannot list: the group "
            "read and write the runner gives the agy user's files there reach all its members"
        )
    others = sorted(members - sharers)
    if not others:
        return None
    try:
        name = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        name = str(st.st_gid)
    return (
        f"{root} is setgid to group {name}, which also holds {', '.join(others)}: the group "
        "read and write the runner gives the agy user's files there reach them too; make the "
        f"directory not setgid (chmod g-s {shlex.quote(root)}) or its group one only the "
        "operator and the agy user are in"
    )


def check_agy_access(
    settings: Settings, queue_dir: Path, *, run: Runner | None = None
) -> CheckResult:
    """The supervisor and each ``agy`` account's user can reach what they share.

    * As the supervisor (this process, with the groups it really has): the directory that
      holds the workspaces (``workspace_template``) and each workspace in it can be listed.
      When one cannot, the directory that refused is named, with the ACL its owner can set,
      and so is a group the operator joined that this process does not have. With no
      ``workspace_template`` the workspaces are the tasks' own directories, and this part
      does not apply.
    * As each user: a file can be created and removed in the queue's sidecar directory, in
      one task directory under it, and in each ``[backends.agy].write_roots`` directory, by
      a real write, never ``test -w``.
    * Each of those directories, and each task directory under the sidecar directory, has
      a default ACL that gives the user and the operator ``rwx`` (:func:`acl_permits`: a
      named user, a group either is in, or the owner entry for the directory's owner), so
      what one of them makes there the other can still write.

    * The files the user owns there can be read and written by the operator, by the ACL
      or mode each has now. The mode a file is made with caps its ACL mask whatever the
      default ACL grants: ``0644`` (``agy``'s file tool) at read, ``0600`` (a file renamed
      into place from a temporary file) at nothing. The runner gives the worker's files
      group read and write after every run (:meth:`AgyBackend.repair_after_run`), so a
      file left closed to the operator is one made before that, or by a run whose repair
      failed: a WARN that counts them, names a few, and gives the repair to run by hand.

    A FAIL names each problem; a probe that could not be run is one, since then nothing was
    checked. What could not be looked at (no ACL support, a sidecar directory not made yet,
    no ``write_roots``) is a WARN, never a PASS.
    """
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    users = sorted(
        {
            a.linux_user
            for a in settings.accounts
            if a.backend == "agy" and a.linux_user and needs_sudo(a.linux_user)
        }
    )
    if not users:
        return CheckResult(
            name="agy_access", status=CheckStatus.PASS, detail="no agy account runs as another user"
        )
    problems: list[str] = []
    unchecked: list[str] = []
    warnings: list[str] = []
    fixes: list[str] = []
    passed: list[str] = []
    me = pwd.getpwuid(os.getuid()).pw_name

    try:
        parent = _workspace_parent(cfg.workspace_template)
    except ValueError as exc:
        problems.append(f"[backends.agy].workspace_template cannot be resolved: {exc}")
    else:
        if parent is None:
            passed.append("the workspaces are the tasks' own directories (no workspace_template)")
        else:
            refused = _supervisor_lists(parent, me)
            for line, fix in refused:
                problems.append(f"the supervisor cannot list {line}")
                if fix is not None:
                    fixes.append(fix)
            if not refused:
                passed.append(f"the supervisor lists the workspaces in {parent}")

    roots: list[tuple[str, str]] = []
    try:
        sidecar = runtime_path(queue_dir) / "sidecar"
    except OSError:
        unchecked.append(f"the queue directory {queue_dir} is not there, so no sidecar was checked")
    else:
        if sidecar.is_dir():
            roots.append(("the sidecar directory", str(sidecar)))
        else:
            unchecked.append(
                f"{sidecar} does not exist yet (the supervisor makes it when it starts)"
            )
    for entry in cfg.write_roots:
        try:
            path = str(expand_task_path(entry, "[backends.agy].write_roots"))
        except ValueError as exc:
            problems.append(f"a [backends.agy].write_roots entry cannot be resolved: {exc}")
            continue
        if Path(path).is_symlink():
            problems.append(
                f"[backends.agy].write_roots names {path}, a symbolic link, which the repair "
                f"after each run does not follow: name {os.path.realpath(path)} instead"
            )
        elif Path(path).is_dir():
            roots.append(("a write root", path))
        else:
            problems.append(f"[backends.agy].write_roots names {path}, which is not a directory")
    if not cfg.write_roots:
        unchecked.append(
            "[backends.agy].write_roots is empty, so no directory the tasks write reports to "
            "was checked"
        )

    as_root = os.getuid() == 0
    if as_root:
        unchecked.append(
            "the doctor runs as root, which ACLs do not bind, so no default ACL was judged; "
            "run it as the supervisor's user"
        )
    operator = _Sharer(me, os.getuid(), os.getegid(), frozenset({*os.getgroups(), os.getegid()}))
    for user in users:
        broken = _canary(user, run)
        if broken is not None:
            problems.append(f"{user}: {broken}; nothing was written as it")
            continue
        try:
            login = pwd.getpwnam(user)
        except KeyError:
            problems.append(f"{user} is not a user on this host")
            continue
        worker = _Sharer(
            user, login.pw_uid, login.pw_gid, frozenset(os.getgrouplist(user, login.pw_gid))
        )
        written = 0
        for what, root in roots:
            targets = [root]
            tasks: list[str] = []
            if what == "the sidecar directory":
                try:
                    with os.scandir(root) as entries:
                        found = [
                            (e.stat(follow_symlinks=False).st_mtime, e.path)
                            for e in entries
                            if e.is_dir(follow_symlinks=False)
                        ]
                except OSError as exc:
                    unchecked.append(f"the task directories in {root}: {exc.strerror or exc}")
                else:
                    tasks = sorted(path for _, path in found)
                    if found:
                        # The worker writes its requests in its own task's directory; the
                        # newest is the one most like a new task's.
                        targets.append(max(found)[1])
                    else:
                        unchecked.append(
                            f"{root} has no task directory yet, so none was written as {user}"
                        )
            for target in targets:
                failed = _write_probe(user, target, run)
                if failed is None:
                    written += 1
                else:
                    problems.append(f"{failed} ({what})")
            if as_root:
                continue
            for path in [root, *tasks]:
                judged = _default_acl_problems(path, worker, operator)
                if judged is None:
                    unchecked.append(f"the default ACL of {path} could not be read")
                else:
                    problems += judged[0]
                    fixes += judged[1]
            broad = _broad_setgid_group(root, {me, user})
            if broad is not None:
                warnings.append(broad)
            count, examples, complete = _unwritable_files(root, worker.uid, operator)
            if count:
                warnings.append(
                    f"{'' if complete else 'at least '}{count} file(s) {user} owns under "
                    f"{root} cannot be read and written by {me}, by their ACL mask or mode (for example "
                    f"{', '.join(examples)}"
                    + (
                        ""
                        if complete
                        else f"; the doctor stopped after {UNWRITABLE_SCAN_LIMIT} files"
                    )
                    + "); to repair them: "
                    + shlex.join(["sudo", "-u", user, *repair_argv(user, root)])
                )
        if written:
            passed.append(
                f"{user} wrote {written} shared director{'y' if written == 1 else 'ies'}"
                + (
                    ""
                    if as_root
                    else ", each with a default ACL that lets it and the operator use what the "
                    "other makes there (the operator's groups are this process's own)"
                )
            )

    problems = list(dict.fromkeys(problems))
    unchecked = list(dict.fromkeys(unchecked))
    fixes = list(dict.fromkeys(fixes))
    see = "See docs/runbook.md, Adding an agy account, step 6."
    if problems:
        lines = (
            problems
            + warnings
            + [f"not checked: {note}" for note in unchecked]
            + (["To fix:", *fixes] if fixes else [])
        )
        return CheckResult(
            name="agy_access",
            status=CheckStatus.FAIL,
            detail=f"{len(problems)} place(s) the supervisor and the agy user cannot share",
            remediation="\n".join(lines) + "\n" + see,
        )
    if warnings:
        return CheckResult(
            name="agy_access",
            status=CheckStatus.WARN,
            detail=f"{len(warnings)} warning(s) about what the agy user and the operator share",
            remediation="\n".join(warnings + [f"not checked: {note}" for note in unchecked])
            + "\n"
            + see,
        )
    if unchecked:
        return CheckResult(
            name="agy_access",
            status=CheckStatus.WARN,
            detail=f"{len(unchecked)} access check(s) could not be made",
            remediation="\n".join(f"not checked: {note}" for note in unchecked)
            + "\nName the directories the tasks write reports to in [backends.agy].write_roots. "
            + see,
        )
    return CheckResult(name="agy_access", status=CheckStatus.PASS, detail="; ".join(passed))


def check_agy_commit_trailer(settings: Settings) -> CheckResult:
    """Whether commits an ``agy`` worker makes will say which model made them.

    An ``agy`` worker commits with the operator's git identity and, without
    ``[backends.agy].commit_trailer``, writes no ``Co-Authored-By`` of its own, so its
    work is indistinguishable in the history from the operator's and from a Claude
    worker's. That is how 1,176 of nlmixr2lib's 10,431 model files came to be
    unattributed. A WARN and not a FAIL: it costs attribution, not correctness or
    isolation.

    Whether the hook itself is intact is not checked here -- the hook root is named for
    the digest of its content, so ``agy_guard``'s ``verify_account`` already reports a
    hook that was changed or removed.
    """
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    if not cfg.enabled:
        return CheckResult(name="agy_commit_trailer", status=CheckStatus.PASS, detail="agy is off")
    if not cfg.commit_trailer:
        models = sorted({row.agy_model for row in cfg.model_table().values()})
        return CheckResult(
            name="agy_commit_trailer",
            status=CheckStatus.WARN,
            detail=(
                "no [backends.agy].commit_trailer: commits an agy worker makes will "
                "carry the operator's git identity and no trailer naming the model"
            ),
            remediation=(
                "Set [backends.agy].commit_trailer to the model the pool serves, for "
                'example commit_trailer = "Gemini 4 Neon <noreply@google.com>"'
                + (f" (this queue serves: {', '.join(models)})" if models else "")
            ),
        )
    return CheckResult(
        name="agy_commit_trailer",
        status=CheckStatus.PASS,
        detail=f"every agy commit carries Co-Authored-By: {cfg.commit_trailer}",
    )


def agy_checks(settings: Settings, queue_dir: Path) -> list[Callable[[], CheckResult]]:
    """The checks, in the order to run them."""
    return [
        lambda: check_agy_binary(settings),
        lambda: check_agy_models(settings),
        lambda: check_agy_guard(settings),
        lambda: check_agy_commit_trailer(settings),
        lambda: check_agy_isolation(settings),
        lambda: check_agy_access(settings, queue_dir),
    ]


__all__ = [
    "agy_checks",
    "check_agy_access",
    "check_agy_binary",
    "check_agy_commit_trailer",
    "check_agy_guard",
    "check_agy_isolation",
    "check_agy_models",
]
