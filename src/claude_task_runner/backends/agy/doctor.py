"""The doctor's checks for the ``agy`` backend (ADR-0045)."""

from __future__ import annotations

import contextlib
import errno
import glob
import grp
import os
import pwd
import re
import shutil
import stat
import struct
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from claude_task_runner.as_user import AS_USER_TIMEOUT_S, AsUserError, Runner, can, run_as_user
from claude_task_runner.backends.agy import guard as guard_module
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

_ACL_VERSION = 2
_ACL_USER = 0x02
_ACL_MASK = 0x10
_ACL_HEADER = struct.Struct("<I")
_ACL_ENTRY = struct.Struct("<HHI")

PROBE_PREFIX = ".ctr-doctor-probe-"
"""The name a probe file starts with; the rest is random, so two doctors never meet."""

_PROBE_SCRIPT = (
    'p="$1/$2"; trap \'rm -f -- "$p"\' EXIT; '
    'if (set -C; : > "$p"); then if rm -- "$p"; then echo yes; else echo kept; fi; '
    "else echo no; fi"
)
"""Create ``$1/$2`` (never one that is there), remove it, and say ``yes``; ``no`` when it
could not be created, ``kept`` when it could not be removed. The trap removes it on every
other way out of the script."""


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
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        raise AclUnreadable("this platform has no extended attributes")
    try:
        blob = getxattr(path, ACL_DEFAULT_XATTR)
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return {}
        raise AclUnreadable(f"{path}: {exc.strerror or exc}") from exc
    try:
        return parse_posix_acl(blob)
    except ValueError as exc:
        raise AclUnreadable(f"{path}: {exc}") from exc


def _acl_lacks(path: str, users: dict[str, int]) -> list[str] | None:
    """The names in ``users`` (name to uid) the default ACL of ``path`` does not give
    ``rwx``, its mask counted; ``None`` when that cannot be read."""
    try:
        entries = default_acl(path)
    except AclUnreadable:
        return None
    mask = entries.get((_ACL_MASK, -1), 0o7)
    return [name for name, uid in users.items() if (entries.get((_ACL_USER, uid), 0) & mask) != 0o7]


def _write_probe(user: str, directory: str, run: Runner | None) -> str | None:
    """Why ``user`` cannot create and remove a file in ``directory``, ``None`` when it can,
    or the text ``"could not ask"`` prefixed. A real write: ``test -w`` can say no for a
    directory an ACL lets the user write. The probe is removed in the same call, and on a
    timeout or a failure to remove it the doctor tries again, as the user, and reports a
    probe it could not remove."""
    name = f"{PROBE_PREFIX}{uuid.uuid4().hex}"
    probe = os.path.join(directory, name)
    try:
        done = run_as_user(user, ["sh", "-c", _PROBE_SCRIPT, "sh", directory, name], run=run)
    except AsUserError as exc:
        return _left_behind(user, probe, run) or f"could not ask: {exc.__cause__ or exc}"
    answer = (done.stdout or "").strip()
    if done.returncode == 0 and answer == "yes":
        return None
    if done.returncode == 0 and answer == "no":
        why = (done.stderr or "").strip()[:200]
        return f"{user} cannot create a file in {directory}" + (f": {why}" if why else "")
    left = _left_behind(user, probe, run)
    if answer == "kept":
        return left or f"{user} can create a file in {directory} but not remove it"
    return left or (
        f"could not ask: the probe as {user} exited {done.returncode}: "
        f"{said(done.stdout, done.stderr)[:200] or '(no message)'}"
    )


def _left_behind(user: str, probe: str, run: Runner | None) -> str | None:
    """Remove ``probe`` as ``user`` when it is there; a problem naming it when it stays."""
    if not os.path.lexists(probe):
        return None
    with contextlib.suppress(AsUserError):
        run_as_user(user, ["rm", "-f", "--", probe], run=run)
    if os.path.lexists(probe):
        return f"the doctor's probe {probe} could not be removed; remove it by hand"
    return None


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


def _group_note(directory: str) -> str:
    """Why the supervisor may lack access that its user has: the directory's group is one
    the user belongs to and the running process does not, which happens when the user
    joined it after the process's session (its systemd user manager) started."""
    try:
        gid = os.stat(directory).st_gid
        group = grp.getgrgid(gid)
        me = pwd.getpwuid(os.getuid())
    except (OSError, KeyError):
        return ""
    if gid in os.getgroups() or gid == os.getegid():
        return ""
    if me.pw_name in group.gr_mem or me.pw_gid == gid:
        return (
            f"; {me.pw_name} is in its group {group.gr_name} but the running process is not "
            "(a group joined after the systemd user manager started reaches it only after a "
            "full logout or a reboot), so use the ACL"
        )
    return ""


def _supervisor_lists(directory: Path) -> list[str]:
    """What the supervisor cannot list: ``directory`` and each directory in it (each a
    workspace), by a real listing, as the dispatch does before it starts a worker."""
    cannot: list[str] = []
    try:
        with os.scandir(directory) as entries:
            inside = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError as exc:
        return [f"{directory}: {exc.strerror or exc}{_group_note(str(directory))}"]
    for path in sorted(inside):
        try:
            with os.scandir(path) as entries:
                next(entries, None)
        except OSError as exc:
            cannot.append(f"{path}: {exc.strerror or exc}{_group_note(str(path))}")
    return cannot


def check_agy_access(
    settings: Settings, queue_dir: Path, *, run: Runner | None = None
) -> CheckResult:
    """The supervisor and each ``agy`` account's user can reach what they share.

    * As the supervisor (this process, with the groups it really has): the directory that
      holds the workspaces (``workspace_template``) and each workspace in it can be listed.
      A group the operator joined after the supervisor's session started does not count,
      and the detail says so.
    * As each user: a file can be created and removed in the queue's sidecar directory and
      in each ``[backends.agy].write_roots`` directory, by a real write, never ``test -w``.
    * Each of those directories, and each task directory under the sidecar directory, has
      default ACL entries giving the user and the operator ``rwx``, so what one of them
      makes there the other can still write.

    A FAIL names each problem. What could not be checked (no ACL support, a sidecar
    directory not made yet, no ``write_roots``) is a WARN, never a PASS.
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
    fixes: list[str] = []
    me = pwd.getpwuid(os.getuid()).pw_name

    try:
        parent = _workspace_parent(cfg.workspace_template)
    except ValueError as exc:
        problems.append(f"[backends.agy].workspace_template cannot be resolved: {exc}")
        parent = None
    if parent is None:
        unchecked.append("no workspace_template: the workspaces are the tasks' own directories")
    else:
        for line in _supervisor_lists(parent):
            problems.append(f"the supervisor cannot list {line}")
        if problems:
            fixes.append(f"sudo -u {users[0]} setfacl -m u:{me}:rx -m d:u:{me}:rx {parent}")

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
        if Path(path).is_dir():
            roots.append(("a write root", path))
        else:
            problems.append(f"[backends.agy].write_roots names {path}, which is not a directory")
    if not cfg.write_roots:
        unchecked.append(
            "[backends.agy].write_roots is empty, so no directory the tasks write reports to "
            "was checked"
        )

    for user in users:
        broken = _canary(user, run)
        if broken is not None:
            problems.append(f"{user}: {broken}; nothing was written as it")
            continue
        try:
            uid = pwd.getpwnam(user).pw_uid
        except KeyError:
            problems.append(f"{user} is not a user on this host")
            continue
        sharers = {user: uid, me: os.getuid()}
        for what, root in roots:
            why = _write_probe(user, root, run)
            if why is not None and why.startswith("could not ask"):
                unchecked.append(f"{user} in {root}: {why}")
            elif why is not None:
                problems.append(f"{why} ({what})")
            dirs = [root]
            if what == "the sidecar directory":
                try:
                    with os.scandir(root) as entries:
                        dirs += sorted(e.path for e in entries if e.is_dir(follow_symlinks=False))
                except OSError as exc:
                    unchecked.append(f"the task directories in {root}: {exc.strerror or exc}")
            for path in dirs:
                lacks = _acl_lacks(path, sharers)
                if lacks is None:
                    unchecked.append(f"the default ACL of {path} could not be read")
                elif lacks:
                    problems.append(
                        f"{path} has no default ACL entry giving {' and '.join(lacks)} rwx, so "
                        "what one of them makes there the other cannot write"
                    )
                    fixes.append(f"setfacl -d -m u:{user}:rwx,u:{me}:rwx {path}")

    problems = list(dict.fromkeys(problems))
    unchecked = list(dict.fromkeys(unchecked))
    fixes = list(dict.fromkeys(fixes))
    see = "See docs/runbook.md, Adding an agy account, step 6."
    if problems:
        lines = (
            problems
            + [f"not checked: {note}" for note in unchecked]
            + (["To fix:", *fixes] if fixes else [])
        )
        return CheckResult(
            name="agy_access",
            status=CheckStatus.FAIL,
            detail=f"{len(problems)} place(s) the supervisor and the agy user cannot share",
            remediation="\n".join(lines) + "\n" + see,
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
    return CheckResult(
        name="agy_access",
        status=CheckStatus.PASS,
        detail=(
            f"the supervisor lists the workspaces in {parent}; {', '.join(users)} writes "
            f"{len(roots)} shared director{'y' if len(roots) == 1 else 'ies'}, each with "
            "default ACL entries for it and the operator"
        ),
    )


def agy_checks(settings: Settings, queue_dir: Path) -> list[Callable[[], CheckResult]]:
    """The checks, in the order to run them."""
    return [
        lambda: check_agy_binary(settings),
        lambda: check_agy_models(settings),
        lambda: check_agy_guard(settings),
        lambda: check_agy_isolation(settings),
        lambda: check_agy_access(settings, queue_dir),
    ]


__all__ = [
    "agy_checks",
    "check_agy_access",
    "check_agy_binary",
    "check_agy_guard",
    "check_agy_isolation",
    "check_agy_models",
]
