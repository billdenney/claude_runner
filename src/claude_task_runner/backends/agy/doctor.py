"""The doctor's checks for the ``agy`` backend (ADR-0045)."""

from __future__ import annotations

import glob
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from claude_task_runner.as_user import AS_USER_TIMEOUT_S, AsUserError, Runner, can, run_as_user
from claude_task_runner.backends.agy import guard as guard_module
from claude_task_runner.backends.agy.root import RootError, account_dir, state_root
from claude_task_runner.backends.agy.settings import AgySettings, agy_settings
from claude_task_runner.backends.agy.workdir import empty_workdir
from claude_task_runner.config.linux_user import SudoUnavailable, needs_sudo, sudo_command
from claude_task_runner.config.paths import ConfigDirError, expand_config_dir, expand_task_path
from claude_task_runner.process_output import said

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


def agy_checks(settings: Settings) -> list[Callable[[], CheckResult]]:
    """The checks, in the order to run them."""
    return [
        lambda: check_agy_binary(settings),
        lambda: check_agy_models(settings),
        lambda: check_agy_guard(settings),
        lambda: check_agy_isolation(settings),
    ]


__all__ = [
    "agy_checks",
    "check_agy_binary",
    "check_agy_guard",
    "check_agy_isolation",
    "check_agy_models",
]
