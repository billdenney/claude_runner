"""The doctor's checks for the ``agy`` backend (ADR-0045)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from typing import TYPE_CHECKING

from claude_task_runner.backends.agy.settings import agy_settings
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
    try:
        if home:
            env["HOME"] = str(expand_config_dir(home))
        with tempfile.TemporaryDirectory(prefix="agy-doctor-") as empty:
            done = subprocess.run(
                [exe, "models"],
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


def agy_checks(settings: Settings) -> list[Callable[[], CheckResult]]:
    """The checks, in the order to run them."""
    return [
        lambda: check_agy_binary(settings),
        lambda: check_agy_models(settings),
        lambda: check_agy_guard(settings),
    ]


__all__ = ["agy_checks", "check_agy_binary", "check_agy_guard", "check_agy_models"]
