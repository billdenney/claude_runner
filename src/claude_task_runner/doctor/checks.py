"""Self-diagnostic battery — operator's first stop when something feels off.

Each check is a small, pure-ish function that returns a
:class:`CheckResult`. The CLI runs them in order and prints PASS /
FAIL / WARN per check. Exit code is non-zero on any FAIL.

Checks are deliberately isolated so they survive partial failures:
a corrupt ``supervisor.json`` shouldn't prevent the binary-existence
check from running.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from claude_task_runner import path_stat
from claude_task_runner.as_user import AsUserError, run_as_user
from claude_task_runner.backends.routing import describe_request_refusal, request_refusal
from claude_task_runner.config.linux_user import current_username
from claude_task_runner.config.loader import (
    ConfigError,
    account_policy_dir,
    per_account_toml_path,
    resolve_accounts,
)
from claude_task_runner.config.paths import ConfigDirError, expand_config_dir
from claude_task_runner.config.schema import AccountSettings, Settings
from claude_task_runner.cron import registry as registry_mod
from claude_task_runner.cron import systemd_unit as systemd_mod
from claude_task_runner.queue.store import (
    QueueIOError,
    QueueSchemaError,
    list_pending_tasks,
    list_state_files,
    load_state,
    load_task,
    queue_runtime_dir,
)
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor import pidfile as pidfile_mod

logger = logging.getLogger(__name__)


class CheckStatus(StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one check.

    Attributes
    ----------
    name
        Short label for telemetry / display.
    status
        PASS / WARN / FAIL.
    detail
        Human-readable one-liner.
    remediation
        Optional next step the operator can take. Empty when the
        check passed.
    """

    name: str
    status: CheckStatus
    detail: str
    remediation: str = ""


def check_claude_binary(settings: Settings) -> CheckResult:
    """The ``claude`` binary must be on PATH."""
    exe = shutil.which(settings.claude.executable)
    if exe is None:
        return CheckResult(
            name="claude_binary",
            status=CheckStatus.FAIL,
            detail=f"{settings.claude.executable!r} not found on PATH",
            remediation="Install Claude Code, or set [claude].executable.",
        )
    return CheckResult(
        name="claude_binary",
        status=CheckStatus.PASS,
        detail=f"found at {exe}",
    )


_CLAUDE_VERSION_TIMEOUT_S = 15
"""How long one ``claude ... --version`` may take in
:func:`check_effort_levels_cli`. It makes no API call, and returns in well
under a second when the binary is healthy."""


def _run_claude_version(exe: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``<exe> <args> --version``, which parses the flags and makes no API call."""
    return subprocess.run(
        [exe, *args, "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=_CLAUDE_VERSION_TIMEOUT_S,
    )


def _stderr_lines(completed: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in completed.stderr.splitlines() if line.strip()]


def check_effort_levels_cli(settings: Settings) -> CheckResult:
    """The installed ``claude`` knows every level in ``[effort_levels]``.

    The dispatcher passes each task's effort as ``claude --effort <level>``.
    Claude Code does not fail on a level it does not know: it warns on
    stderr and runs at the model's default effort, so a misspelled, retired
    or renamed level would quietly cost every task that names it the effort
    it asks for. ``claude --effort <level> --version`` parses the flag and
    exits without an API call, so each distinct level is tried that way. A
    level is reported when that run exits non-zero or prints a stderr line
    that a plain ``claude --version`` does not, whatever the CLI's wording.

    This checks the level names only. Whether a model supports a level is
    the CLI's call at request time, and it downgrades an unsupported one
    silently; ``[effort_levels]`` should list only levels the model
    supports.
    """
    name = "effort_levels_cli"
    exe = shutil.which(settings.claude.executable)
    if exe is None:
        return CheckResult(
            name=name,
            status=CheckStatus.WARN,
            detail=f"skipped: {settings.claude.executable!r} not found on PATH (see claude_binary)",
        )
    levels = sorted({level for accepted in settings.effort_levels.values() for level in accepted})
    try:
        baseline = _run_claude_version(exe)
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            detail=f"`{exe} --version` failed: {type(exc).__name__}: {exc}",
            remediation="Check the claude install: `claude --version` must run.",
        )
    if baseline.returncode != 0:
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            detail=f"`{exe} --version` exited {baseline.returncode}",
            remediation="\n".join(_stderr_lines(baseline)) or "Check the claude install.",
        )
    usual = set(_stderr_lines(baseline))

    rejected: list[str] = []
    for level in levels:
        try:
            completed = _run_claude_version(exe, "--effort", level)
        except (OSError, subprocess.SubprocessError) as exc:
            rejected.append(f"{level}: {type(exc).__name__}: {exc}")
            continue
        extra = [line for line in _stderr_lines(completed) if line not in usual]
        if completed.returncode != 0 or extra:
            said = "; ".join(extra) or f"exited {completed.returncode}"
            rejected.append(f"{level}: {said}")
    if rejected:
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            detail=(
                f"{len(rejected)} of {len(levels)} [effort_levels] level(s) not accepted by {exe}"
            ),
            remediation=(
                "\n".join(rejected) + "\nRename each in [effort_levels] (and in the task "
                "YAMLs that use it) to a level `claude --help` lists under --effort."
            ),
        )
    return CheckResult(
        name=name,
        status=CheckStatus.PASS,
        detail=f"{exe} accepts all {len(levels)} [effort_levels] levels: {', '.join(levels)}",
    )


def check_accounts(settings: Settings) -> CheckResult:
    """Every configured account's ``config_dir`` exists and is authenticated.

    Iterates ``settings.accounts`` (which the loader always populates —
    legacy ``[claude].config_dir`` is folded into a single
    ``"default"`` entry). FAILs on any missing directory, and on one the
    supervisor cannot check (it names the path and the error); WARNs on a
    directory without ``.credentials.json``; PASSes when all accounts
    are wired up.
    """
    if not settings.accounts:
        # The model validator forbids this; defensive guard for type
        # checkers and any future loader change.
        return CheckResult(
            name="accounts",
            status=CheckStatus.FAIL,
            detail="no [[accounts]] configured",
            remediation="Add at least one [[accounts]] block to claude_runner.toml.",
        )

    fails: list[str] = []
    warns: list[str] = []
    oks: list[str] = []
    for acct in settings.accounts:
        if acct.backend != "claude":
            # Another backend's account directory is its worker's home, which the
            # supervisor may not be able to enter; its own doctor checks cover it.
            oks.append(f"{acct.name} ({acct.backend} backend: checked by its own checks)")
            continue
        if not acct.config_dir:
            oks.append(f"{acct.name} (default ~/.claude)")
            continue
        # load_settings refused a config_dir that cannot be expanded.
        path = expand_config_dir(acct.config_dir)
        creds = path / ".credentials.json"
        try:
            exists = path_stat.exists(path)
            has_creds = exists and path_stat.exists(creds)
        except OSError as exc:
            # An account home the supervisor may not enter (another user's, mode 0750):
            # a diagnostic that raised here would hide every other account's state.
            fails.append(
                f"{acct.name}: cannot check {path}: {exc}\n"
                f"      Fix: make it searchable by the supervisor, or run the check as "
                f"the account's user"
            )
            continue
        if not exists:
            fails.append(
                f"{acct.name}: CLAUDE_CONFIG_DIR does not exist: {path}\n"
                f"      Fix: mkdir -p {path} && "
                f"CLAUDE_CONFIG_DIR={path} claude /login"
            )
            continue
        if not has_creds:
            warns.append(
                f"{acct.name}: {path} exists but has no .credentials.json\n"
                f"      Fix: CLAUDE_CONFIG_DIR={path} claude /login"
            )
            continue
        oks.append(f"{acct.name} -> {path}")

    if fails:
        return CheckResult(
            name="accounts",
            status=CheckStatus.FAIL,
            detail=(
                f"{len(fails)} of {len(settings.accounts)} accounts have a missing or "
                "unreadable directory"
            ),
            remediation="\n".join(fails + warns),
        )
    if warns:
        return CheckResult(
            name="accounts",
            status=CheckStatus.WARN,
            detail=f"{len(warns)} of {len(settings.accounts)} accounts not authenticated",
            remediation="\n".join(warns),
        )
    return CheckResult(
        name="accounts",
        status=CheckStatus.PASS,
        detail=f"{len(oks)} accounts: " + ", ".join(oks),
    )


def check_legacy_claude_config_dir(settings: Settings) -> CheckResult:
    """WARN when ``[claude].config_dir`` is set alongside explicit ``[[accounts]]``.

    The legacy field is ignored when ``[[accounts]]`` is declared
    explicitly. Surfacing the conflict here lets operators clean up
    their TOMLs rather than wondering why the legacy value has no
    effect.
    """
    legacy = settings.claude.config_dir
    explicit_accounts = [a for a in settings.accounts if not _looks_like_legacy_default(a, legacy)]
    if not legacy:
        return CheckResult(
            name="legacy_claude_config_dir",
            status=CheckStatus.PASS,
            detail="no legacy [claude].config_dir set",
        )
    if not explicit_accounts:
        # Single-account back-compat: the legacy field WAS the source
        # of the synthesised account. That's the supported path; not a
        # warning.
        return CheckResult(
            name="legacy_claude_config_dir",
            status=CheckStatus.PASS,
            detail=f"[claude].config_dir={legacy!r} -> synthesised account 'default'",
        )
    return CheckResult(
        name="legacy_claude_config_dir",
        status=CheckStatus.WARN,
        detail=(
            f"[claude].config_dir={legacy!r} is ignored because explicit [[accounts]] are declared"
        ),
        remediation=(
            "Remove [claude].config_dir from claude_runner.toml — the "
            "explicit [[accounts]] list supersedes it."
        ),
    )


def _looks_like_legacy_default(acct: object, legacy_config_dir: str) -> bool:
    """Heuristic: is this account the loader's synthesised default?

    Returns True for an account with name=='default' and the same
    config_dir as the legacy field. Lets ``check_legacy_claude_config_dir``
    distinguish "legacy was folded in" from "operator wrote both".
    """
    name = getattr(acct, "name", None)
    config_dir = getattr(acct, "config_dir", None)
    return name == "default" and config_dir == legacy_config_dir


def _current_username() -> str:
    """The supervisor's own Linux username; empty if unknown.

    Only renders advisory text in ``check_account_sudo`` (the suggested
    sudoers snippet) and skips same-user sudo probes, so a failed lookup
    must not abort the doctor run: :func:`config.linux_user.current_username`
    returns an empty string and logs why at DEBUG.
    """
    return current_username()


def check_account_policies(settings: Settings) -> CheckResult:
    """Each account's ``<config_dir>/runner-account.toml`` parses; report resolved policy.

    Reads every account through :func:`config.loader.resolve_accounts`. A
    ``config_dir`` that exists without the file means the defaults, and
    says so. A file that does not load, and a ``config_dir`` that does not
    exist, are FAIL, with the error: the supervisor gives that account no
    new tasks, and refuses to start. The detail string is a
    one-line-per-account summary of resolved ``max_concurrency`` and
    band thresholds so the operator can verify what the supervisor
    will use.
    """
    if not settings.accounts:
        return CheckResult(
            name="account_policies",
            status=CheckStatus.PASS,
            detail="no [[accounts]] configured (defaults apply)",
        )

    resolution = resolve_accounts(settings)
    fails = [f"{b.name}: {b.error}" for b in resolution.broken]
    rows: list[str] = []
    for acct in resolution.accounts:
        policy = acct.policy
        path = per_account_toml_path(account_policy_dir(settings, acct.name))
        source = "defaults" if path is None or not path.is_file() else str(path)

        def _fmt(v: object) -> str:
            """Render a per-account override field, treating None as 'inherit'.

            Every per-account ``[dispatch_pct.*]`` field defaults to None,
            meaning "inherit the queue-wide value." Showing 'inherit' in
            the doctor report makes the per-account file's overrides
            obvious."""
            return "inherit" if v is None else str(v)

        dp = policy.dispatch_pct
        rows.append(
            f"{acct.name}: max_concurrency={policy.concurrency.max_concurrency}, "
            f"day={_fmt(dp.day.fivehr_slowdown_pct)}/"
            f"{_fmt(dp.day.fivehr_stop_pct)}, "
            f"night={_fmt(dp.night.fivehr_slowdown_pct)}/"
            f"{_fmt(dp.night.fivehr_stop_pct)}"
            f"@[{_fmt(dp.night.time_start)}-{_fmt(dp.night.time_end)}], "
            f"week early={_fmt(dp.week.early_pct)}/"
            f"eow={_fmt(dp.week.eow_pct)}@{_fmt(dp.week.eow_time_switch)} "
            f"({source})"
        )

    if fails:
        return CheckResult(
            name="account_policies",
            status=CheckStatus.FAIL,
            detail=f"{len(fails)} of {len(settings.accounts)} accounts cannot take tasks",
            remediation="\n".join(fails),
        )
    return CheckResult(
        name="account_policies",
        status=CheckStatus.PASS,
        detail=" | ".join(rows),
    )


def check_dispatch_pct_legacy(settings: Settings, queue_dir: Path) -> CheckResult:
    """Operator-visible migration check: flag lingering ``[throttle.*]`` blocks.

    ADR-0022 renamed ``[throttle.*]`` to ``[dispatch_pct.*]``. The loader
    refuses a queue TOML with the legacy block and reports an account
    file with it as broken (``config.loader.BrokenAccount``); this check
    points to the exact files that need editing.

    Scans the queue's ``claude_runner.toml`` and every account's
    ``runner-account.toml``, from the directory its backend names
    (:func:`config.loader.account_policy_dir`), for a top-level
    ``[throttle]`` table.
    """
    import tomllib

    candidates: list[Path] = []
    queue_toml = queue_dir / "claude_runner.toml"
    if queue_toml.exists():
        candidates.append(queue_toml)
    for acct in settings.accounts:
        try:
            path = per_account_toml_path(account_policy_dir(settings, acct.name))
            present = path is not None and path.is_file()
        except (ConfigError, OSError):
            # No path can be built, or its directory cannot be read;
            # check_account_policies reports it.
            continue
        if path is not None and present:
            candidates.append(path)

    offenders: list[str] = []
    unread = 0
    for path in candidates:
        try:
            with path.open("rb") as fh:
                payload = tomllib.load(fh)
        except (OSError, ValueError):
            # check_account_policies reports a file that does not load: the
            # ValueError is TOMLDecodeError, UnicodeDecodeError, or the bare
            # one tomllib raises for an integer past the digit limit. Only
            # the legacy throttle key matters here.
            unread += 1
            continue
        if "throttle" in payload:
            offenders.append(str(path))

    if offenders:
        return CheckResult(
            name="dispatch_pct_legacy",
            status=CheckStatus.FAIL,
            detail=(f"{len(offenders)} TOML file(s) still carry a legacy [throttle.*] block."),
            remediation=(
                "Rename [throttle.*] to [dispatch_pct.*] in:\n  "
                + "\n  ".join(offenders)
                + "\nSee docs/decisions/0022-dispatch-pct-trace-following.md "
                "and docs/cheatsheet.md#migration-from-throttle."
            ),
        )
    detail = f"no legacy [throttle.*] blocks across {len(candidates) - unread} TOML(s)"
    if unread:
        detail += f"; {unread} that did not load left out (account_policies reports them)"
    return CheckResult(
        name="dispatch_pct_legacy",
        status=CheckStatus.PASS,
        detail=detail,
    )


SUDO_PROBES: list[tuple[str, list[str], dict[str, str]]] = [
    ("true", ["/bin/true"], {}),
    ("sh", ["sh", "-c", "exit 0"], {}),
    (
        "the secret hand-off",
        ["sh", "-c", 'test "$CTR_PROBE_TOKEN" = handed-over'],
        {"CTR_PROBE_TOKEN": "handed-over"},
    ),
    ("kill", ["kill", "-l"], {}),
]
"""What the supervisor runs as an account's user, each ``(name, argv, secrets)``: the worker
itself (``true`` stands for it, since a probe must not start a worker), and ``sh``, through which
it reads and replaces the user's ``.claude.json`` and asks yes/no questions of its files, and
which is also how an account's secrets (its long-lived OAuth token) reach the worker, on its
standard input and never on a command line (the third probe runs that hand-off and asks
for the secret back). ``kill`` is how a worker is stopped as its user: the runner's own
``killpg`` reaches the ``sudo`` wrapper and not the command, so without it every cap kill ends
as a task that could not be stopped. ``kill -l`` lists the signals and so asks for the command
without signalling anything. A ``sudoers`` rule that lists commands has to list each."""


def _refused_sudo_probe(target: str) -> str | None:
    """Why ``sudo -n -u <target>`` does not run one of :data:`SUDO_PROBES`, or ``None``."""
    for name, argv, secrets in SUDO_PROBES:
        try:
            completed = run_as_user(target, argv, secrets=secrets or None, timeout=5)
        except AsUserError as exc:
            return f"sudo invocation could not run {name!r}: {exc}"
        if completed.returncode != 0:
            tail = (completed.stderr or "").strip().splitlines()[-1:] or [""]
            return f"sudo -n -u {target} {name} failed (rc={completed.returncode}): {tail[0]}"
    return None


def check_account_sudo(settings: Settings) -> CheckResult:
    """Each account with ``linux_user`` set has passwordless sudo wired up.

    Runs ``sudo -n -u <linux_user> /bin/true`` for every account whose
    ``linux_user`` differs from the supervisor's own user. ``-n`` makes
    the sudo call non-interactive: if a password would be prompted,
    sudo exits non-zero immediately rather than hanging.

    PASSes silently (with the count) when no account uses
    ``linux_user``. FAILs on the first sudo failure, listing every
    account that needs fixing.
    """
    targets = [a for a in settings.accounts if a.linux_user]
    if not targets:
        return CheckResult(
            name="account_sudo",
            status=CheckStatus.PASS,
            detail="no accounts use linux_user (single-user supervisor)",
        )

    self_user = _current_username()
    sudo_path = shutil.which("sudo")
    if sudo_path is None:
        return CheckResult(
            name="account_sudo",
            status=CheckStatus.FAIL,
            detail="sudo binary not on PATH but accounts request linux_user",
            remediation="Install sudo or remove linux_user from [[accounts]].",
        )

    failures: list[str] = []
    same_user: list[str] = []
    ok: list[str] = []
    for acct in targets:
        target = acct.linux_user or ""
        if target == self_user:
            same_user.append(f"{acct.name} (linux_user={target!r} == supervisor user)")
            continue
        refused = _refused_sudo_probe(target)
        if refused is None:
            ok.append(f"{acct.name} -> {target}")
        else:
            failures.append(f"{acct.name}: {refused}")

    if failures:
        suid = self_user or "<unknown>"
        remediation = (
            "Configure passwordless sudo for the supervisor user "
            f"({suid}) to each target user. Recommended snippet in "
            "/etc/sudoers.d/claude-task-runner:\n"
            + "\n".join(
                f"  {suid} ALL=({t}) NOPASSWD: ALL"
                for t in sorted({a.linux_user for a in targets if a.linux_user})
            )
            + "\n\nFailures:\n  "
            + "\n  ".join(failures)
        )
        return CheckResult(
            name="account_sudo",
            status=CheckStatus.FAIL,
            detail=f"sudo unreachable for {len(failures)} of {len(targets)} multi-user accounts",
            remediation=remediation,
        )
    detail_parts = []
    if ok:
        detail_parts.append(f"{len(ok)} verified: " + ", ".join(ok))
    if same_user:
        detail_parts.append(
            f"{len(same_user)} no-op (same as supervisor user): " + ", ".join(same_user)
        )
    return CheckResult(
        name="account_sudo",
        status=CheckStatus.PASS,
        detail="; ".join(detail_parts) or "all targets resolved",
    )


def _runs_in_isolation(settings: Settings, acct: AccountSettings) -> bool:
    """Whether ``acct``'s backend runs its workers as a user kept apart from the operator
    (``requires_linux_user``, ADR-0045 section 8), which must *not* be given the queue
    directory: it gets only the access the runbook names (ACLs on the sidecar and report
    directories), and its own ``agy_isolation`` check judges the rest."""
    from claude_task_runner.backends.registry import BackendLoadError
    from claude_task_runner.backends.routing import backend_of

    try:
        return bool(backend_of(settings, acct.name).requires_linux_user)
    except BackendLoadError:
        return False


def check_queue_perms_for_linux_users(settings: Settings, queue_dir: Path) -> CheckResult:
    """Queue dir is reachable by every configured ``linux_user``.

    When at least one account has ``linux_user`` set, the queue
    directory and key subdirectories (``todo/``,
    ``.claude_task_runner/state/``, ``.claude_task_runner/sidecar/``)
    must be readable+writable by every target uid. We check by
    verifying the queue dir's group is one each linux_user belongs to,
    and that the dir is group-writable. The setgid bit is checked so
    new files inherit the group.

    Accounts of a backend that runs its workers as a user kept apart from the operator
    (``agy``) are left out, and never told to join the queue's group or to ``chmod -R g+rwX``
    the queue directory: that would give the worker write access to everything under it,
    the queue's ``claude_runner.toml`` included. Returns PASS (skipped) when no other account
    uses ``linux_user``. The
    check is informational rather than authoritative — final perms
    enforcement lives at the kernel level when files are written. The
    suggested fix command always names absolute paths so the operator
    can copy/paste.
    """
    shared = [a for a in settings.accounts if a.linux_user and not _runs_in_isolation(settings, a)]
    targets = sorted({a.linux_user for a in shared if a.linux_user})
    if not targets:
        return CheckResult(
            name="queue_perms_multi_user",
            status=CheckStatus.PASS,
            detail="no account shares the queue directory with another Linux user "
            "(perms check skipped)",
        )

    if not queue_dir.exists():
        return CheckResult(
            name="queue_perms_multi_user",
            status=CheckStatus.FAIL,
            detail=f"queue dir not found: {queue_dir}",
            remediation=f"mkdir -p {queue_dir}/todo",
        )

    issues: list[str] = []
    fix_lines: list[str] = []

    try:
        import grp
        import pwd
    except ImportError:  # pragma: no cover — non-POSIX platforms
        return CheckResult(
            name="queue_perms_multi_user",
            status=CheckStatus.WARN,
            detail="grp/pwd modules unavailable; cannot verify multi-user perms",
        )

    # Each linux_user's group memberships (gid set).
    user_gids: dict[str, set[int]] = {}
    for user in targets:
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            issues.append(f"linux_user {user!r} does not exist on this host")
            continue
        gids = {pw.pw_gid}
        # Supplementary groups.
        for g in grp.getgrall():
            if user in g.gr_mem:
                gids.add(g.gr_gid)
        user_gids[user] = gids

    # For each key path, verify the group is in every configured user's
    # gid set AND the group-write bit is on.
    paths_to_check: list[Path] = [
        queue_dir,
        queue_dir / "todo",
        queue_dir / ".claude_task_runner",
        queue_dir / ".claude_task_runner" / "state",
        queue_dir / ".claude_task_runner" / "sidecar",
    ]
    target_group = None
    for path in paths_to_check:
        if not path.exists():
            # The runner auto-creates state/ and sidecar/ at startup,
            # so a missing path here is a fresh queue; defer to
            # check_queue_layout's WARN rather than double-counting.
            continue
        st = path.stat()
        if target_group is None:
            target_group = st.st_gid
        mode = st.st_mode
        if not mode & 0o020:  # the group's write bit alone: read does not let it create files
            issues.append(
                f"{path}: not group-writable (mode={oct(mode & 0o777)}). "
                "Newly-created files will not inherit write access for other "
                "accounts running under linux_user."
            )
        # Reject paths whose group differs from the queue root's group.
        if st.st_gid != target_group:
            try:
                gname = grp.getgrgid(st.st_gid).gr_name
            except KeyError:
                gname = str(st.st_gid)
            issues.append(
                f"{path}: group {gname!r} differs from queue root group; "
                "linux_user accounts may lose access on file creation."
            )
        if path.is_dir() and not (mode & 0o2000):
            issues.append(
                f"{path}: missing setgid bit; new files will not inherit the queue group."
            )

    if target_group is not None:
        try:
            queue_group_name = grp.getgrgid(target_group).gr_name
        except KeyError:
            queue_group_name = str(target_group)
        for user, gids in user_gids.items():
            if target_group not in gids:
                issues.append(
                    f"linux_user {user!r} is not a member of the queue's group {queue_group_name!r}."
                )

    if issues:
        if target_group is not None:
            try:
                queue_group_name = grp.getgrgid(target_group).gr_name
            except KeyError:
                queue_group_name = str(target_group)
        else:
            queue_group_name = "<shared-group>"
        fix_lines = [
            f"sudo groupadd -f {queue_group_name}",
            *[f"sudo usermod -aG {queue_group_name} {u}" for u in targets],
            f"sudo chgrp -R {queue_group_name} {queue_dir}",
            f"sudo chmod -R g+rwX {queue_dir}",
            f"sudo find {queue_dir} -type d -exec chmod g+s {{}} +",
        ]
        return CheckResult(
            name="queue_perms_multi_user",
            status=CheckStatus.FAIL,
            detail=f"{len(issues)} perms issues for multi-user dispatch",
            remediation="Issues:\n  "
            + "\n  ".join(issues)
            + "\n\nSuggested fix:\n  "
            + "\n  ".join(fix_lines),
        )
    return CheckResult(
        name="queue_perms_multi_user",
        status=CheckStatus.PASS,
        detail=f"queue dir group + setgid OK for {len(targets)} multi-user accounts",
    )


def check_global_lock(_settings: Settings) -> CheckResult:
    """Report whether a supervisor holds ``global.lock``.

    Asks the lock itself, through :func:`pidfile_mod.probe_global_lock`.
    The PID written in the file stays after its holder exits, and may by
    now belong to an unrelated process, so it cannot tell a running
    supervisor from a leftover file. A leftover file is harmless: the OS
    released its lock when the holder exited, and the next
    ``supervisor start`` locks the same file. Removing the file while a
    supervisor holds the lock is what does harm, since the next
    ``supervisor start`` would lock a new file and run beside it."""
    path = pidfile_mod.global_lock_path()
    try:
        probe = pidfile_mod.probe_global_lock(lock_path=path)
    except OSError as exc:
        return CheckResult(
            name="global_lock",
            status=CheckStatus.WARN,
            detail=f"could not check {path}: {exc}",
            remediation=(
                f"`claude-task-runner supervisor start` must be able to open {path} "
                f"for reading and writing. Check its owner and mode: ls -l {path}"
            ),
        )
    if not probe.held:
        return CheckResult(
            name="global_lock",
            status=CheckStatus.PASS,
            detail="free (no supervisor running)",
        )
    if probe.pid is None:
        return CheckResult(
            name="global_lock",
            status=CheckStatus.PASS,
            detail="held by a supervisor that has not written its PID yet",
        )
    return CheckResult(
        name="global_lock",
        status=CheckStatus.PASS,
        detail=f"held by the supervisor with PID {probe.pid}",
    )


def check_queue_layout(_settings: Settings, queue_dir: Path) -> CheckResult:
    """The queue's ``todo/`` and ``.claude_task_runner/`` are valid.

    A ``queue_dir`` that is not an existing directory FAILs, and
    :func:`all_checks` then leaves out the checks that read the queue's
    files. Uses :func:`os.path.isdir`, like
    :func:`~claude_task_runner.queue.store.require_queue_dir`, so a file
    or a path that cannot be examined counts as missing.
    """
    todo = queue_dir / "todo"
    runtime = queue_dir / ".claude_task_runner"
    missing: list[str] = []
    if not os.path.isdir(queue_dir):
        return CheckResult(
            name="queue_layout",
            status=CheckStatus.FAIL,
            detail=(
                f"queue dir is not an existing directory: {queue_dir}; "
                "the checks that read the queue did not run"
            ),
            remediation=(
                "Check --queue (it defaults to the current directory). "
                f"To start a new queue there: mkdir -p {queue_dir}/todo"
            ),
        )
    if not todo.exists():
        missing.append("todo/")
    if not runtime.exists():
        missing.append(".claude_task_runner/")
    if missing:
        # Auto-create runtime; flag missing todo only.
        if ".claude_task_runner/" in missing:
            queue_runtime_dir(queue_dir)
            missing.remove(".claude_task_runner/")
        if missing:
            return CheckResult(
                name="queue_layout",
                status=CheckStatus.WARN,
                detail=f"missing dirs in {queue_dir}: {missing}",
                remediation=f"mkdir -p {queue_dir}/{missing[0]}",
            )
    return CheckResult(
        name="queue_layout",
        status=CheckStatus.PASS,
        detail=str(queue_dir),
    )


def check_legacy_runner_dir(_settings: Settings, queue_dir: Path) -> CheckResult:
    """WARN when a pre-v2 ``<queue>/.claude_runner/`` directory lingers.

    ADR-0007 ("fresh schema, no migration") moved all runtime state to
    ``<queue>/.claude_task_runner/`` and deliberately left any old
    ``.claude_runner/`` directory in place untouched as historical
    reference. The runner never reads it, so it's harmless — but an
    operator migrating from v1 may be confused that the old tasks don't
    show up, and the stale directory just accumulates cruft. This LOW-
    priority check surfaces its presence and suggests archiving or
    deleting it once the operator has confirmed nothing there is needed.

    PASS when no legacy directory exists (the steady state).
    """
    legacy = queue_dir / ".claude_runner"
    if not legacy.exists():
        return CheckResult(
            name="legacy_runner_dir",
            status=CheckStatus.PASS,
            detail="no legacy .claude_runner/ directory",
        )
    return CheckResult(
        name="legacy_runner_dir",
        status=CheckStatus.WARN,
        detail=(f"legacy pre-v2 directory present: {legacy} (ignored by the runner; see ADR-0007)"),
        remediation=(
            "The current runner stores all state under "
            f"{queue_dir / '.claude_task_runner'}; the old {legacy} is never "
            "read. Once you've confirmed nothing there is needed, archive or "
            f"delete it:\n  mv {legacy} {legacy}.archived\n  # or: rm -rf {legacy}"
        ),
    )


def check_task_yamls(settings: Settings, queue_dir: Path) -> CheckResult:
    """Every YAML in ``todo/`` validates against the schema and names a
    (model, effort) pair ``[effort_levels]`` accepts.

    The schema cannot check the pair, since the accepted sets live in the
    settings (ADR-0010), so this check does. The supervisor parks a
    pending task that fails it as ``deferred`` instead of dispatching it.
    Every YAML is checked whatever its state, as ``queue list`` does: a
    completed task's file still names a pair the queue's config should
    know.
    """
    bad: list[str] = []
    count = 0
    for path in list_pending_tasks(queue_dir):
        count += 1
        try:
            task = load_task(path)
        except (QueueIOError, QueueSchemaError) as exc:
            bad.append(f"{path.name}: {exc}")
            continue
        refusal = request_refusal(task, settings)
        if refusal is not None:
            bad.append(f"{path.name}: {describe_request_refusal(refusal)}")
    if bad:
        return CheckResult(
            name="task_yamls",
            status=CheckStatus.FAIL,
            detail=f"{len(bad)} of {count} task YAMLs invalid",
            remediation="\n".join(bad),
        )
    return CheckResult(
        name="task_yamls",
        status=CheckStatus.PASS,
        detail=f"{count} valid task YAMLs in todo/",
    )


# Absolute paths embedded in task prompts. Restricted to filesystem-rooted
# directories we actually want to validate; skips URLs, env-var placeholders,
# and template fragments like `${task_id}`.
_PROMPT_PATH_RE = re.compile(
    r"(?<!://)"
    r"/(?:home|gitlab|github|var|tmp|opt|usr|etc|mnt|srv|run|data)"
    r"/[A-Za-z0-9_.][\w./+\-]*"
)
# Trailing punctuation that prose puts after a path but isn't part of it.
# ``_`` and ``-`` are stripped only when trailing — they almost always signal
# a documentation fragment like ``_supplement_{1..N}.docx`` where the regex
# stopped at the brace-expansion boundary.
_PROMPT_PATH_TRIM = ".,:;)`\"'_-"


def _extract_paths(prompt: str) -> set[Path]:
    """Pull absolute-looking filesystem paths out of a task prompt string."""
    found: set[Path] = set()
    for raw in _PROMPT_PATH_RE.findall(prompt):
        stripped = raw.rstrip(_PROMPT_PATH_TRIM)
        # Skip env-var / shell-expansion placeholders, and anything that
        # ended up with no extension AND no path component after the last
        # ``/`` — those are usually directory-like sentinel matches against
        # an opening brace that the regex didn't include.
        if not stripped or "${" in stripped or "$(" in stripped:
            continue
        found.add(Path(stripped))
    return found


def check_task_paths(
    _settings: Settings,
    queue_dir: Path,
    *,
    enabled: bool = True,
) -> CheckResult:
    """Each absolute path referenced inside a Task prompt exists on disk.

    Default-on; disable with ``claude-task-runner doctor --no-check-paths``.
    A missing path is **WARN**, not FAIL: prompts also reference
    yet-to-be-created output paths (reports, model files), and there's no
    cheap way to tell input from output. The remediation lists the
    offenders so the operator can triage.
    """
    if not enabled:
        return CheckResult(
            name="task_paths",
            status=CheckStatus.PASS,
            detail="skipped (--no-check-paths)",
        )

    missing_by_task: list[tuple[str, list[Path]]] = []
    total_paths = 0
    total_missing = 0
    n_tasks = 0
    for path in list_pending_tasks(queue_dir):
        try:
            task = load_task(path)
        except (QueueIOError, QueueSchemaError):
            # check_task_yamls reports this; don't double-count here.
            continue
        n_tasks += 1
        referenced = _extract_paths(task.prompt or "")
        if not referenced:
            continue
        total_paths += len(referenced)
        missing = sorted(p for p in referenced if not p.exists())
        if missing:
            total_missing += len(missing)
            missing_by_task.append((path.name, missing))

    if not missing_by_task:
        return CheckResult(
            name="task_paths",
            status=CheckStatus.PASS,
            detail=f"{total_paths} referenced paths across {n_tasks} tasks all exist",
        )

    sample = []
    for name, paths in missing_by_task[:20]:
        sample.append(f"{name}:")
        for p in paths[:5]:
            sample.append(f"  - {p}")
        if len(paths) > 5:
            sample.append(f"  ... +{len(paths) - 5} more")
    if len(missing_by_task) > 20:
        sample.append(f"... +{len(missing_by_task) - 20} more tasks with missing paths")
    return CheckResult(
        name="task_paths",
        status=CheckStatus.WARN,
        detail=(
            f"{total_missing} missing of {total_paths} referenced paths "
            f"across {len(missing_by_task)} of {n_tasks} tasks"
        ),
        remediation="\n".join(sample),
    )


def check_working_dir_template(settings: Settings, queue_dir: Path) -> CheckResult:
    """WARN when ``working_dir`` is null on pending tasks AND a pre-dispatch hook runs.

    The combination is a near-certain dispatch failure on queues whose
    hook depends on ``working_dir`` (e.g. setting up a per-task git
    worktree before the agent runs): the hook receives an empty
    ``$TASK_WORKING_DIR``, short-circuits, the agent runs in the queue
    dir, and the run fails for reasons unrelated to the task itself.
    See ADR-0023 — the operator-facing fix is to set
    ``[queue].working_dir_template`` and run ``queue
    backfill-working-dir`` once.

    PASS when no pre-dispatch hook is configured, or when the template
    is configured, or when every pending task already has
    ``working_dir`` set. Otherwise the check tallies the null-valued
    tasks and points at the backfill subcommand.
    """
    if not settings.hooks.pre_dispatch_command.strip():
        return CheckResult(
            name="working_dir_template",
            status=CheckStatus.PASS,
            detail="no pre-dispatch hook configured (working_dir gate not in play)",
        )
    if settings.queue.working_dir_template.strip():
        return CheckResult(
            name="working_dir_template",
            status=CheckStatus.PASS,
            detail=f"template set: {settings.queue.working_dir_template!r}",
        )

    null_ids: list[str] = []
    for path in list_pending_tasks(queue_dir):
        try:
            task = load_task(path)
        except (QueueIOError, QueueSchemaError):
            # check_task_yamls reports parse errors; don't double-count.
            continue
        if task.working_dir is None:
            null_ids.append(task.id)

    if not null_ids:
        return CheckResult(
            name="working_dir_template",
            status=CheckStatus.PASS,
            detail="no pending tasks with working_dir: null",
        )

    sample = ", ".join(null_ids[:5])
    if len(null_ids) > 5:
        sample += f", ... +{len(null_ids) - 5} more"
    return CheckResult(
        name="working_dir_template",
        status=CheckStatus.WARN,
        detail=(
            f"{len(null_ids)} pending task(s) have working_dir: null and a "
            f"pre-dispatch hook is configured: {sample}"
        ),
        remediation=(
            "Set [queue].working_dir_template in claude_runner.toml "
            "(supports {task_id}), then:\n"
            "  claude-task-runner queue backfill-working-dir --queue "
            f"{queue_dir}\n"
            "Tasks that legitimately need no working_dir can stay null; "
            "this check only WARNs when the combination is likely a bug."
        ),
    )


def check_state_yamls(_settings: Settings, queue_dir: Path) -> CheckResult:
    """Every YAML in ``state/`` validates."""
    bad: list[str] = []
    count = 0
    for path in list_state_files(queue_dir):
        count += 1
        try:
            load_state(path)
        except (QueueIOError, QueueSchemaError) as exc:
            bad.append(f"{path.name}: {exc}")
    if bad:
        return CheckResult(
            name="state_yamls",
            status=CheckStatus.FAIL,
            detail=f"{len(bad)} of {count} state YAMLs invalid",
            remediation="\n".join(bad),
        )
    return CheckResult(
        name="state_yamls",
        status=CheckStatus.PASS,
        detail=f"{count} valid state YAMLs",
    )


def check_orphaned_sessions(settings: Settings, queue_dir: Path) -> CheckResult:
    """Warn when a task's session is affined to an account no longer configured.

    Walks ``state/*.yaml``; for each task with ``session_id != null``,
    resolve the host account via :meth:`TaskState.session_host_account`
    and confirm it's still listed in ``[[accounts]]``. An orphan
    happens when an operator removes an ``[[accounts]]`` block while
    a task that had run on it carries an unfinished session — the
    orchestrator's affinity check (ADR-0024) refuses to dispatch
    against an unknown account, so the task is stuck.

    WARNs (not FAILs) because the task isn't broken — it just can't
    move forward until the operator either restores the missing
    account or runs ``queue restart-fresh <task_id>`` to clear the
    session and dispatch fresh.
    """
    known = {a.name for a in settings.accounts}
    orphans: list[tuple[str, str]] = []
    inspected = 0
    for path in list_state_files(queue_dir):
        try:
            state = load_state(path)
        except (QueueIOError, QueueSchemaError):
            # check_state_yamls already flags this as FAIL.
            continue
        if state.session_id is None:
            continue
        inspected += 1
        host = state.session_host_account()
        if host is None:
            continue
        if host not in known:
            orphans.append((state.task_id, host))
    if not orphans:
        return CheckResult(
            name="orphaned_sessions",
            status=CheckStatus.PASS,
            detail=f"{inspected} sessioned task(s) all map to a configured account",
        )
    lines = [f"  {tid}: session host {host!r} not in [[accounts]]" for tid, host in orphans]
    return CheckResult(
        name="orphaned_sessions",
        status=CheckStatus.WARN,
        detail=f"{len(orphans)} orphaned session(s) of {inspected} sessioned task(s)",
        remediation=(
            "Either restore the missing [[accounts]] block, or for each "
            "task run `claude-task-runner queue restart-fresh <task_id>` "
            "to clear the session and dispatch fresh:\n" + "\n".join(lines)
        ),
    )


def check_supervisor_state(settings: Settings, queue_dir: Path) -> CheckResult:
    """The supervisor's ``supervisor.json`` (if present) parses cleanly."""
    path = persist_mod.supervisor_state_path(queue_dir, settings.supervisor.state_file)
    if not path.exists():
        return CheckResult(
            name="supervisor_state",
            status=CheckStatus.PASS,
            detail="no supervisor.json (never started here)",
        )
    try:
        snap = persist_mod.load(path)
    except persist_mod.SupervisorPersistenceError as exc:
        return CheckResult(
            name="supervisor_state",
            status=CheckStatus.FAIL,
            detail=str(exc),
            remediation=f"Inspect / remove the corrupt file: {path}",
        )
    if snap is None:
        # Shouldn't happen since path.exists() — defensive.
        return CheckResult(
            name="supervisor_state",
            status=CheckStatus.WARN,
            detail=f"{path} loaded as None unexpectedly",
        )
    return CheckResult(
        name="supervisor_state",
        status=CheckStatus.PASS,
        detail=f"state={snap.state.value}, since={snap.since}",
    )


def check_skills_installed(settings: Settings) -> CheckResult:
    """Every skill should be in the ``skills/`` of each account's config directory.

    The directories are those ``install-skills`` installs into
    (:func:`cli.install_skills_cmd.skills_dirs`): the default
    ``~/.claude/skills/`` and one per account, where that account's workers
    read the agent skills. A symlink to nothing or a directory without a
    ``SKILL.md`` counts as broken, not installed. A skill that cannot be
    checked, for instance because the config directory is not readable, is
    reported instead of raised, so the rest of the doctor still runs.
    """
    from claude_task_runner.cli.install_skills_cmd import (
        SKILL_NAMES,
        SkillState,
        skill_state,
        skills_dirs,
    )

    try:
        targets = [path for _label, path in skills_dirs(settings)]
    except ConfigDirError as exc:
        return CheckResult(
            name="skills_installed",
            status=CheckStatus.WARN,
            detail=f"cannot work out where the skills belong: {exc}",
            remediation="Fix the account's config_dir or linux_user, then re-run the doctor.",
        )
    many = len(targets) > 1
    missing: list[str] = []
    dangling: list[str] = []
    incomplete: list[str] = []
    unchecked: list[str] = []
    for target in targets:
        where = f"{target}: " if many else ""
        for name in SKILL_NAMES:
            try:
                state = skill_state(target / name)
            except OSError as exc:
                unchecked.append(f"  {where}{name}: {exc}")
                continue
            if state is SkillState.MISSING:
                missing.append(f"{where}{name}")
            elif state is SkillState.DANGLING:
                dangling.append(f"{where}{name}")
            elif state is SkillState.INCOMPLETE:
                incomplete.append(f"{where}{name}")
    total = len(SKILL_NAMES) * len(targets)
    bad = len(missing) + len(dangling) + len(incomplete)
    if not bad and not unchecked:
        return CheckResult(
            name="skills_installed",
            status=CheckStatus.PASS,
            detail=(
                f"all {len(SKILL_NAMES)} task-runner skills present at "
                f"{', '.join(str(t) for t in targets)}"
            ),
        )
    details: list[str] = []
    remediation: list[str] = []
    if bad:
        details.append(f"{bad} of {total} skills missing or broken")
        # install-skills replaces a broken symlink by itself, but only
        # --overwrite replaces something without a SKILL.md. Both commands
        # are written out so test_docs_cli_refs.py checks them.
        remediation.append(
            "Run `claude-task-runner install-skills --yes --overwrite`."
            if incomplete
            else "Run `claude-task-runner install-skills --yes`."
        )
        if many:
            remediation.append(
                "It reads the accounts from the queue in the current directory; "
                "from elsewhere, add --queue DIR."
            )
        for label, names in (
            ("Missing", missing),
            ("Broken symlink", dangling),
            ("No SKILL.md", incomplete),
        ):
            if names:
                remediation.append(f"{label}: {', '.join(names)}")
    if unchecked:
        details.append(f"could not check {len(unchecked)} of {total} skills")
        remediation.append("Could not check these; fix the error, then re-run the doctor:")
        remediation.extend(unchecked)
    return CheckResult(
        name="skills_installed",
        status=CheckStatus.WARN,
        detail="; ".join(details),
        remediation="\n".join(remediation),
    )


def check_usage_capture_accounts(settings: Settings) -> CheckResult:
    """No account that runs as another Linux user is read through the TTY capture.

    The capture runs ``claude`` as the supervisor, so for such an account it would report
    the supervisor's own usage under the account's name (or write the other user's
    directory as the supervisor). Settings validation refuses the combination when the
    settings load; this is the check for settings that got here another way, and it names
    each account with the way out (``[usage].source = "api"``).
    """
    from claude_task_runner.config.linux_user import capture_refusal

    if settings.usage.source == "api":
        return CheckResult(
            name="usage_capture_accounts",
            status=CheckStatus.PASS,
            detail='[usage].source = "api": no account is read through the TTY capture',
        )
    problems = [
        f"{acct.name}: {refusal}"
        for acct in settings.accounts
        if acct.backend == "claude" and (refusal := capture_refusal(acct.linux_user)) is not None
    ]
    if problems:
        return CheckResult(
            name="usage_capture_accounts",
            status=CheckStatus.FAIL,
            detail=(
                f"{len(problems)} account(s) run as another Linux user and "
                f"[usage].source = {settings.usage.source!r} reads them through the TTY capture"
            ),
            remediation="\n".join(problems),
        )
    return CheckResult(
        name="usage_capture_accounts",
        status=CheckStatus.PASS,
        detail="every account the TTY capture reads runs as the supervisor's own user",
    )


def check_api_usage_source(settings: Settings) -> CheckResult:
    """Probe the API usage source against each configured account.

    Off by default (the doctor CLI exposes ``--check-api-usage`` to
    opt in) because it sends one real ``/v1/messages`` call per account
    — a few tokens each, but not free. When enabled, surfaces:

    * Missing / unparseable ``<config_dir>/.credentials.json``.
    * 401/403 from the API (token expired; operator should run
      ``claude /login`` against that config_dir to refresh).
    * Missing rate-limit headers (Anthropic side may have changed
      them; the runner will fall back to TTY in ``api_then_tty`` mode
      but ``api``-only configurations would stop working).

    Reports the resolved 5h / weekly utilization per account (5h "not
    reported" for an account the API gives no 5-hour window, ADR-0038)
    so the operator can compare against ``claude /usage`` and confirm the
    API path is trustworthy before flipping ``[usage].source`` to
    ``"api_then_tty"``.
    """
    # Local imports to keep the doctor module's top-level import graph
    # narrow — the API source pulls in urllib, json, etc. but isn't
    # used by most check functions.
    from claude_task_runner.clock import RealClock
    from claude_task_runner.usage.api_source import ApiUsageSource
    from claude_task_runner.usage.drift import (
        UsageApiAuthExpired,
        UsageApiHeaderMissing,
        UsageApiNetworkError,
    )
    from claude_task_runner.usage.models import utilization_text

    if not settings.accounts:
        return CheckResult(
            name="api_usage_source",
            status=CheckStatus.PASS,
            detail="no accounts configured (skipped)",
        )

    rows: list[str] = []
    failures: list[str] = []
    for acct in settings.accounts:
        if acct.backend != "claude":
            continue  # the API usage source reads a claude account's login
        src = ApiUsageSource(
            RealClock(),
            config_dir=acct.config_dir,
            linux_user=acct.linux_user,
            probe_model=settings.usage.api_probe_model,
            timeout_s=settings.usage.api_timeout_s,
        )
        try:
            reading = src.read()
        except UsageApiAuthExpired as exc:
            failures.append(
                f"{acct.name}: auth expired ({exc}). "
                f"Fix: CLAUDE_CONFIG_DIR={acct.config_dir or '~/.claude'} claude /login"
            )
            continue
        except UsageApiHeaderMissing as exc:
            failures.append(
                f"{acct.name}: headers missing ({exc}). "
                'API source unusable; stay on `[usage].source = "tty"`.'
            )
            continue
        except UsageApiNetworkError as exc:
            failures.append(f"{acct.name}: network ({exc})")
            continue
        five_h_resets = (
            f"5h resets {reading.five_hour.resets_at}, " if reading.five_hour is not None else ""
        )
        rows.append(
            f"{acct.name}: 5h={utilization_text(reading.five_hour_util_pct)} "
            f"weekly={reading.seven_day.utilization_pct}% "
            f"({five_h_resets}weekly resets {reading.seven_day.resets_at})"
        )

    if failures:
        return CheckResult(
            name="api_usage_source",
            status=CheckStatus.FAIL,
            detail=f"{len(failures)} of {len(settings.accounts)} accounts failed API probe",
            remediation="\n".join(failures + rows),
        )
    return CheckResult(
        name="api_usage_source",
        status=CheckStatus.PASS,
        detail="API readings: " + "; ".join(rows),
    )


def _systemd_watchdog_result(settings: Settings, queue_dir: Path) -> CheckResult:
    """PASS only when the installed unit runs this queue's supervisor, its
    command's binary is there, and it is what ``install`` would write now.

    The unit is compared with one built from the queue's current settings
    around the unit's own ``ExecStart``, so a ``--config`` given to
    ``install`` is kept; what differs is a setting changed since the
    install (``[watchdog]``, ``[task_caps]``, ``[supervisor].adopt_workers``)
    or a unit an older ``install`` wrote. Drop-ins from ``systemctl --user
    edit`` live in another file and are not read."""
    unit_path = systemd_mod.systemd_unit_path()
    queue = queue_dir.resolve()
    install = f"`claude-task-runner install --queue {queue}`"
    reinstall = f"Re-run {install}."
    try:
        text = unit_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=f"systemd unit {unit_path} cannot be read: {exc}",
            remediation=f"Fix its permissions, or re-run {install}.",
        )
    exec_start = systemd_mod.unit_exec_start(text)
    unit_queue = systemd_mod.unit_queue(text)
    if exec_start is None or unit_queue is None:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=f"systemd unit {unit_path} has no ExecStart or no WorkingDirectory",
            remediation=reinstall,
        )
    if unit_queue.resolve() != queue:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=(
                f"systemd unit {unit_path} runs the supervisor for {unit_queue}, not this "
                "queue, so nothing restarts this queue's supervisor"
            ),
            remediation=f"To run this queue's supervisor instead, re-run {install}.",
        )
    exe = exec_start.split(maxsplit=1)[0]
    if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=(
                f"systemd unit {unit_path} starts {exe}, which is not an executable file, "
                "so the unit cannot start the supervisor"
            ),
            remediation=reinstall,
        )
    try:
        expected = systemd_mod.build_unit_text(
            supervisor_command=exec_start,
            queue_dir=unit_queue,
            watchdog=settings.watchdog,
            task_caps=settings.task_caps,
            adopt_workers=settings.supervisor.adopt_workers,
        )
    except systemd_mod.UnitSettingError as exc:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=f"systemd unit detected, but the queue's settings cannot be written to one: {exc}",
            remediation="Fix the setting named above, then re-run `claude-task-runner install`.",
        )
    changed = systemd_mod.changed_directives(text, expected)
    if changed:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=(
                f"systemd unit {unit_path} differs from what install would write now for this "
                f"queue's settings: {', '.join(changed)}"
            ),
            remediation=(
                f"{reinstall} If doctor read another claude_runner.toml than the unit's "
                "--config, run doctor with that --config."
            ),
        )
    return CheckResult(
        name="watchdog_installed",
        status=CheckStatus.PASS,
        detail=f"systemd unit runs this queue's supervisor and matches its settings ({unit_path})",
    )


def _cron_watchdog_result(queue_dir: Path) -> CheckResult:
    """PASS only when the cron watchdog manages ``queue_dir``, the
    registry lists no other queue, and the queue is an existing directory.

    The crontab line runs ``watchdog tick`` with no ``--queue``, and a
    tick manages one queue: the last in the registry, since only one
    supervisor runs per user. A cron watchdog that an older ``install``
    set up has an empty registry, and without this check doctor passed
    it while no tick ever restarted the supervisor. An older registry can
    also list several queues, and a tick ignores all but the last. A
    managed queue that was later deleted or moved stays registered, and
    every tick skips it with an ERROR line, so it is reported here too.
    Reads the registry without side effects, so a corrupt file is
    reported instead of being backed up and treated as empty."""
    queue = queue_dir.resolve()
    registry = registry_mod.queues_registry_path()
    register = f"claude-task-runner watchdog register --queue {queue}"
    try:
        registered = registry_mod.read_registered_queues()
    except registry_mod.RegistryError as exc:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=f"cron watchdog detected, but its queue registry is unreadable: {exc}",
            remediation=f"Fix or remove {registry}, then run `{register}`.",
        )
    managed = registry_mod.managed_queue(registered)
    ignored = registry_mod.ignored_queues(registered)
    problems: list[str] = []
    fixes: list[str] = []
    if managed is None:
        problems.append(f"{registry} does not list this queue, so no tick restarts its supervisor")
        fixes.append(f"Run `{register}`, or re-run `claude-task-runner install --queue {queue}`.")
    elif managed != queue:
        problems.append(
            f"it manages {managed}, not this queue, so no tick restarts this queue's supervisor"
        )
        fixes.append(
            f"To manage this queue instead, run `{register}`, or re-run "
            f"`claude-task-runner install --queue {queue}`."
        )
    if ignored:
        problems.append(
            f"{registry} lists {len(ignored) + 1} queues; one supervisor runs per user, so "
            f"it manages only the last and ignores {', '.join(str(q) for q in ignored)}"
        )
        fixes.append(
            "To register just one, run `claude-task-runner watchdog register --queue <queue>`."
        )
    # os.path.isdir is False where Path.is_dir raises (a parent that
    # denies access), as in the tick, so such a path cannot end doctor.
    if managed is not None and not os.path.isdir(managed):
        problems.append(
            f"registered queue {managed} is not an existing directory, so every tick skips it"
        )
        fixes.append("Register a queue that moved at its new path. Drop one that is gone for good:")
        fixes.append(f"  claude-task-runner watchdog unregister --queue {managed}")
    if not problems:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.PASS,
            detail="cron watchdog detected; this queue is registered",
        )
    return CheckResult(
        name="watchdog_installed",
        status=CheckStatus.WARN,
        detail="cron watchdog detected, but " + "; and ".join(problems),
        remediation="\n".join(fixes),
    )


def check_watchdog_installed(settings: Settings, queue_dir: Path) -> CheckResult:
    """A systemd unit, or a cron managed-block that lists this queue, should exist.

    With the cron block, every queue the registry lists should also
    still be an existing directory."""
    systemd_present = systemd_mod.systemd_unit_path().exists()

    # Try to read the crontab non-destructively. ``crontab_l`` already
    # distinguishes "no crontab" (returns "") from a real failure
    # (raises CrontabError — e.g. crontab(1) missing, or `crontab -l`
    # erroring for a reason other than an empty crontab). We must
    # preserve that distinction here: a CrontabError means we could NOT
    # determine whether a cron watchdog exists, which is an operational
    # issue, NOT evidence that no watchdog is installed.
    cron_present = False
    cron_probe_error: str | None = None
    from claude_task_runner.cron.install import BLOCK_RE, CrontabError, crontab_l

    try:
        existing = crontab_l()
        cron_present = BLOCK_RE.search(existing) is not None
    except CrontabError as exc:
        cron_probe_error = str(exc)
        logger.debug("crontab probe failed: %s", exc)
    except Exception as exc:  # pragma: no cover — defensive, crontab_l raises CrontabError
        cron_probe_error = f"{type(exc).__name__}: {exc}"
        logger.debug("unexpected error probing crontab: %s", exc)

    if systemd_present:
        return _systemd_watchdog_result(settings, queue_dir)
    if cron_present:
        return _cron_watchdog_result(queue_dir)

    preferred = settings.supervisor.preferred_init_system

    # No systemd unit, and the cron side could not be inspected. Don't
    # claim "no watchdog" — we genuinely don't know whether a cron
    # watchdog is present. Surface the probe failure so the operator
    # chases the real problem (e.g. crontab(1) not on PATH) rather than
    # re-running `install` against a host that already has a cron entry.
    if cron_probe_error is not None:
        return CheckResult(
            name="watchdog_installed",
            status=CheckStatus.WARN,
            detail=(
                "no systemd unit; could not inspect crontab to confirm a cron "
                f"watchdog ({cron_probe_error})"
            ),
            remediation=(
                "Resolve the crontab access issue above (is `crontab` on PATH "
                "for this user?), then re-run `claude-task-runner doctor`. If no "
                f"watchdog is installed, run `claude-task-runner install --queue "
                f"<PATH>` (preferred init: {preferred})."
            ),
        )

    return CheckResult(
        name="watchdog_installed",
        status=CheckStatus.WARN,
        detail="no watchdog (systemd or cron) detected",
        remediation=(
            f"Run `claude-task-runner install --queue <PATH>` (preferred init: {preferred})."
        ),
    )


def _backends_in_use(settings: Settings) -> list[str]:
    """The names of the backends the accounts use, ``claude`` first, then in declaration order."""
    names = [acct.backend for acct in settings.accounts]
    ordered = [n for n in ("claude",) if n in names]
    ordered += [n for n in dict.fromkeys(names) if n != "claude"]
    return ordered


def check_data_rules(settings: Settings) -> CheckResult:
    """Every account's provider is allowed by the default data rule (ADR-0047 section 4).

    WARNs naming each account whose provider ``[queue].default_data_rule`` (``anthropic``
    only when unset) does not allow: it takes no task that names no data rule, and none
    at all when no ``[data_rules.<name>]`` allows its provider. The remediation names the
    keys to set.
    """
    from claude_task_runner.backends.routing import data_rule_notices

    notices = data_rule_notices(settings)
    if not notices:
        return CheckResult(
            name="data_rules",
            status=CheckStatus.PASS,
            detail="the default data rule allows every account's provider",
        )
    return CheckResult(
        name="data_rules",
        status=CheckStatus.WARN,
        detail=f"{len(notices)} provider(s) the default data rule does not allow",
        remediation="\n".join(notices),
    )


def check_backends(settings: Settings) -> CheckResult:
    """Every backend an account uses loads, and the built-ins are registered (ADR-0045).

    FAILs naming the account and the distribution when a backend cannot be loaded:
    its package is not installed, does not import, or does not implement the
    interface. WARNs when the installed entry-point metadata lacks a built-in
    (the package was updated without being reinstalled); the built-ins still load,
    from the table the registry keeps for that case.
    """
    from claude_task_runner.backends.registry import BackendLoadError, load_backend, stale_builtins

    problems: list[str] = []
    notes: list[str] = []
    for name in _backends_in_use(settings):
        try:
            backend = load_backend(name)
        except BackendLoadError as exc:
            users = ", ".join(a.name for a in settings.accounts if a.backend == name)
            problems.append(f"accounts {users}: {exc}")
            continue
        if name != "claude":
            notes.append(f"{name} (prompts and files go to {backend.data_egress})")
    if problems:
        return CheckResult(
            name="backends",
            status=CheckStatus.FAIL,
            detail=f"{len(problems)} backend(s) cannot be loaded",
            remediation="\n".join(problems),
        )
    stale = stale_builtins()
    if stale:
        return CheckResult(
            name="backends",
            status=CheckStatus.WARN,
            detail=f"the installed entry-point metadata lacks the built-in backend(s) {stale}",
            remediation=(
                "The package was updated without being reinstalled. The backends still "
                "load, but a new plugin is found only from fresh metadata. Reinstall the "
                "package (e.g. `pipx reinstall claude-task-runner`, or `pip install -e .` "
                "for an editable install)."
            ),
        )
    return CheckResult(
        name="backends",
        status=CheckStatus.PASS,
        detail="; ".join(notes) if notes else "claude",
    )


def _backend_checks(settings: Settings, queue_dir: Path) -> list[Callable[[], CheckResult]]:
    """The checks of each backend an account uses, then the registry check when it has news.

    A claude-only queue with a fresh install gets exactly the checks it always had.
    """
    from claude_task_runner.backends.registry import BackendLoadError, load_backend, stale_builtins

    checks: list[Callable[[], CheckResult]] = []
    in_use = _backends_in_use(settings)
    if stale_builtins() or any(name != "claude" for name in in_use):
        checks.append(lambda: check_backends(settings))
    for name in in_use:
        try:
            checks.extend(load_backend(name).doctor_checks(settings, queue_dir))
        except BackendLoadError:
            continue  # check_backends reports it
    return checks


def all_checks(
    settings: Settings,
    queue_dir: Path,
    *,
    check_paths: bool = True,
    check_api_usage: bool = False,
) -> Iterable[Callable[[], CheckResult]]:
    """Return zero-arg callables, in the order to run them.

    ``check_paths`` toggles :func:`check_task_paths`. Defaults to True;
    the doctor CLI exposes ``--no-check-paths`` to skip it on large
    queues where the existence sweep is unwanted.

    ``check_api_usage`` toggles :func:`check_api_usage_source`. Defaults
    to False because the probe sends a real (cheap) ``/v1/messages``
    call per account; the doctor CLI exposes ``--check-api-usage`` to
    opt in. Useful before flipping ``[usage].source`` to
    ``"api_then_tty"``.

    When ``queue_dir`` is not an existing directory, the checks that read
    the queue's files are left out: ``queue_layout`` already FAILs for
    it, and they would only raise on the missing directory. They used to
    create it instead, through the store's directory helpers, and report
    an empty queue.
    """
    checks: list[Callable[[], CheckResult]] = [
        *_backend_checks(settings, queue_dir),
        lambda: check_accounts(settings),
        lambda: check_data_rules(settings),
        lambda: check_legacy_claude_config_dir(settings),
        lambda: check_account_policies(settings),
        lambda: check_dispatch_pct_legacy(settings, queue_dir),
        lambda: check_account_sudo(settings),
        lambda: check_usage_capture_accounts(settings),
        lambda: check_queue_perms_for_linux_users(settings, queue_dir),
        lambda: check_global_lock(settings),
        lambda: check_queue_layout(settings, queue_dir),
    ]
    if os.path.isdir(queue_dir):
        checks += [
            lambda: check_legacy_runner_dir(settings, queue_dir),
            lambda: check_task_yamls(settings, queue_dir),
            lambda: check_task_paths(settings, queue_dir, enabled=check_paths),
            lambda: check_working_dir_template(settings, queue_dir),
            lambda: check_state_yamls(settings, queue_dir),
            lambda: check_orphaned_sessions(settings, queue_dir),
            lambda: check_supervisor_state(settings, queue_dir),
        ]
    checks += [
        lambda: check_skills_installed(settings),
        lambda: check_watchdog_installed(settings, queue_dir),
    ]
    if check_api_usage:
        checks.append(lambda: check_api_usage_source(settings))
    return checks
