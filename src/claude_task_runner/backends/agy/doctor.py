"""The doctor's checks for the ``agy`` backend (ADR-0045)."""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from claude_task_runner.backends.agy.root import RootError, account_dir, state_root
from claude_task_runner.backends.agy.settings import agy_settings
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.paths import ConfigDirError, expand_config_dir, expand_task_path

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


def _as_user(user: str | None, *argv: str) -> list[str]:
    """``argv`` run as ``user``: through ``sudo -n -u`` when that is another user."""
    if not needs_sudo(user):
        return list(argv)
    sudo = shutil.which("sudo") or "sudo"
    return [sudo, "-n", "-u", str(user), *argv]


def check_agy_binary(settings: Settings) -> CheckResult:
    """The ``agy`` binary must be on ``PATH``."""
    from claude_task_runner.doctor.checks import CheckResult, CheckStatus

    cfg = agy_settings(settings.backends.get("agy"))
    exe = shutil.which(cfg.executable)
    if exe is None:
        return CheckResult(
            name="agy_binary",
            status=CheckStatus.FAIL,
            detail=f"{cfg.executable!r} not found on PATH",
            remediation="Install the Antigravity CLI, or set [backends.agy].executable.",
        )
    user = _first_user(settings)
    if needs_sudo(user) and _can(user, "-x", exe, subprocess.run) is False:
        return CheckResult(
            name="agy_binary",
            status=CheckStatus.FAIL,
            detail=f"{user} cannot execute {exe}",
            remediation="Install agy where the worker's user can run it (e.g. /usr/local/bin/agy).",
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
    exe = shutil.which(cfg.executable)
    if exe is None:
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
                argv = _as_user(user, "env", f"HOME={home_path}", *argv)
            else:
                env["HOME"] = home_path
        with tempfile.TemporaryDirectory(prefix="agy-doctor-") as empty:
            os.chmod(empty, 0o755)
            done = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=AGY_MODELS_TIMEOUT_S,
                check=False,
                cwd=empty,
                env=env,
            )
    except (ConfigDirError, OSError, subprocess.SubprocessError) as exc:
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
            detail=f"`agy models` exited {done.returncode}: {(done.stderr or done.stdout).strip()[:200]}",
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
    guard = str(expand_task_path(cfg.git_guard, "[backends.agy].git_guard"))
    return CheckResult(
        name="agy_guard",
        status=CheckStatus.PASS,
        detail=f"the guard {guard} allows git status and denies a force-push; the skills are present",
    )


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _can(user: str | None, flag: str, path: str, run: Runner) -> bool | None:
    """Whether ``user`` passes ``test <flag> <path>``; ``None`` when that cannot be asked."""
    try:
        done = run(
            _as_user(user, "test", flag, path),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return True
    return False if done.returncode == 1 else None


def _expand_all(patterns: list[str]) -> list[str]:
    found: list[str] = []
    for pattern in patterns:
        try:
            expanded = str(expand_task_path(pattern, "[backends.agy].unreadable_paths"))
        except ValueError:
            continue
        found.extend(sorted(glob.glob(expanded)))
    return found


def check_agy_isolation(settings: Settings, *, run: Runner = subprocess.run) -> CheckResult:
    """The ``agy`` user cannot reach what the guard cannot protect it from (ADR-0045 §8).

    The guard is a hook the worker's own user runs; the barrier is the Unix permissions
    around it. For each ``agy`` account's user this asks, as that user, whether it can:

    * read the state directory that holds the hook roots (it must), and write it, its
      parent, an account directory or a root in it (it must not);
    * read the operator's credentials and keys (``[backends.agy].unreadable_paths``);
    * write the ``.git``, ``.git/hooks`` or ``.git/config`` of the operator's
      repositories (``operator_repos``), where a hook would run as the operator.

    A FAIL names each. A user that cannot be asked (no ``sudo``) is a WARN, and an
    empty ``operator_repos`` is one too: that check did not run.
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
    secrets = _expand_all(cfg.unreadable_paths)
    repos = [str(expand_task_path(r, "[backends.agy].operator_repos")) for r in cfg.operator_repos]
    for user, account in users:
        if not needs_sudo(user):
            problems.append(
                f"account {account}: its linux_user {user!r} is the supervisor's own user, so "
                "nothing separates the worker from the operator"
            )
            continue

        def ask(flag: str, path: str, user: str | None = user) -> bool | None:
            return _can(user, flag, path, run)

        for flag, path in (("-r", str(state)), ("-x", str(state))):
            got = ask(flag, path)
            if got is None:
                unchecked.append(f"{user}: could not ask about {path}")
            elif not got:
                problems.append(f"{user} cannot read {path}, where its hook roots are")
        watched = [str(state), str(state.parent)]
        try:
            accounts_dir = account_dir(cfg, account)
        except RootError:
            accounts_dir = state / account
        if accounts_dir.is_dir():
            watched.append(str(accounts_dir))
            watched.extend(str(p) for p in sorted(accounts_dir.glob("root-*")) if p.is_dir())
        for path in watched:
            got = ask("-w", path)
            if got is None:
                unchecked.append(f"{user}: could not ask about {path}")
            elif got:
                problems.append(f"{user} can write {path}, which holds or leads to its guard")
        for path in secrets:
            got = ask("-r", path)
            if got is None:
                unchecked.append(f"{user}: could not ask about {path}")
            elif got:
                problems.append(f"{user} can read {path}, a credential of the operator")
        for repo in repos:
            for sub in (".git", ".git/hooks", ".git/config"):
                path = str(Path(repo) / sub)
                if not Path(path).exists():
                    continue
                got = ask("-w", path)
                if got is None:
                    unchecked.append(f"{user}: could not ask about {path}")
                elif got:
                    problems.append(
                        f"{user} can write {path}: it could plant code that runs as the operator"
                    )
    problems = list(dict.fromkeys(problems))
    unchecked = list(dict.fromkeys(unchecked))
    if problems:
        return CheckResult(
            name="agy_isolation",
            status=CheckStatus.FAIL,
            detail=f"{len(problems)} way(s) the agy user reaches the operator's side",
            remediation="\n".join(problems) + "\nSee docs/runbook.md, Adding an agy account.",
        )
    notes = unchecked + (
        [] if repos else ["[backends.agy].operator_repos is empty: no repository was checked"]
    )
    if notes:
        return CheckResult(
            name="agy_isolation",
            status=CheckStatus.WARN,
            detail="the isolation of the agy user was checked in part",
            remediation="\n".join(notes),
        )
    return CheckResult(
        name="agy_isolation",
        status=CheckStatus.PASS,
        detail=f"{', '.join(sorted({str(u) for u, _ in users}))} reads the hook roots, writes none of them "
        "and reads none of the operator's credentials",
    )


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
