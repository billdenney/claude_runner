"""Tests for doctor/checks.py — one battery of pure-ish self-diagnostics.

Every check is exercised across its PASS / WARN / FAIL branches. The
checks that touch the filesystem (queue layout, state YAMLs,
supervisor state) are tested with real tmp_path scaffolding; the
two that touch external state (``check_claude_binary`` PATH lookup,
``check_global_lock`` PID liveness) are mocked.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.cli.install_skills_cmd import SKILL_NAMES, SkillState
from claude_task_runner.cli.install_skills_cmd import app as install_skills_app
from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import AccountSettings, Settings
from claude_task_runner.cron import systemd_unit as systemd_mod
from claude_task_runner.cron.registry import queues_registry_path, register_queue
from claude_task_runner.doctor.checks import (
    CheckResult,
    CheckStatus,
    _current_username,
    _extract_paths,
    all_checks,
    check_account_sudo,
    check_accounts,
    check_claude_binary,
    check_effort_levels_cli,
    check_global_lock,
    check_legacy_claude_config_dir,
    check_legacy_runner_dir,
    check_orphaned_sessions,
    check_queue_layout,
    check_queue_perms_for_linux_users,
    check_skills_installed,
    check_state_yamls,
    check_supervisor_state,
    check_task_paths,
    check_task_yamls,
    check_watchdog_installed,
)
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.supervisor.persistence import (
    supervisor_state_path,
)
from claude_task_runner.supervisor.persistence import (
    write_atomic as supervisor_write_atomic,
)
from claude_task_runner.supervisor.pidfile import acquire_global_lock
from claude_task_runner.supervisor.states import SupervisorSnapshot, SupervisorState

from ._digit_limit import PAST_DIGIT_LIMIT, digit_limit_error
from ._fs_faults import unsearchable
from ._skill_installs import make


@pytest.fixture
def settings() -> Settings:
    return load_settings(None)


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    todo_dir(qd)
    return qd


# ---------------------------------------------------------------------------
# check_claude_binary
# ---------------------------------------------------------------------------


def test_check_claude_binary_pass(settings: Settings) -> None:
    with patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/claude"):
        result = check_claude_binary(settings)
    assert result.status == CheckStatus.PASS
    assert "/usr/bin/claude" in result.detail


def test_check_claude_binary_fail(settings: Settings) -> None:
    with patch("claude_task_runner.doctor.checks.shutil.which", return_value=None):
        result = check_claude_binary(settings)
    assert result.status == CheckStatus.FAIL
    assert "not found" in result.detail
    assert result.remediation != ""


# ---------------------------------------------------------------------------
# check_effort_levels_cli (ADR-0010)
# ---------------------------------------------------------------------------

_VERSION_LINE = 'echo "2.1.281 (Claude Code)"\n'
_UNKNOWN_EFFORT_WARNING = (
    "Warning: Unknown --effort value 'extra_high' — ignoring it and using the default "
    "effort. Valid values: low, medium, high, xhigh, max."
)
"""What Claude Code 2.1.281 prints on stderr for ``--effort extra_high``."""


def _fake_claude(directory: Path, body: str) -> Path:
    """A ``claude`` that runs ``body`` (bash) with the real argv."""
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "claude"
    exe.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    exe.chmod(0o755)
    return exe


@pytest.fixture(autouse=True)
def _silent_claude_on_path(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every battery run in this module finds a fake ``claude`` that accepts
    any flag, so check_effort_levels_cli never runs the machine's own CLI.
    Its own tests below name their fakes in ``[claude].executable``; a
    ``live`` test gets the machine's real PATH."""
    if request.node.get_closest_marker("live") is not None:
        return
    exe = _fake_claude(tmp_path_factory.mktemp("path-claude"), _VERSION_LINE)
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ.get('PATH', '')}")


def _with_claude(settings: Settings, exe: Path | str) -> Settings:
    return settings.model_copy(
        update={"claude": settings.claude.model_copy(update={"executable": str(exe)})}
    )


def _with_levels(settings: Settings, **extra: list[str]) -> Settings:
    return settings.model_copy(update={"effort_levels": {**settings.effort_levels, **extra}})


def test_check_effort_levels_cli_passes_when_every_level_is_known(
    settings: Settings, tmp_path: Path
) -> None:
    exe = _fake_claude(tmp_path, _VERSION_LINE)
    result = check_effort_levels_cli(_with_claude(settings, exe))
    assert result.status == CheckStatus.PASS
    assert result.detail == (
        f"{exe} accepts all 5 [effort_levels] levels: high, low, max, medium, xhigh"
    )


def test_check_effort_levels_cli_fails_on_a_level_the_cli_ignores(
    settings: Settings, tmp_path: Path
) -> None:
    """The CLI's answer to an unknown level is a stderr warning and exit 0,
    so the check must read stderr, not just the exit code."""
    exe = _fake_claude(
        tmp_path,
        f'if [ "$1" = "--effort" ] && [ "$2" = "extra_high" ]; then\n'
        f'  echo "{_UNKNOWN_EFFORT_WARNING}" >&2\nfi\n' + _VERSION_LINE,
    )
    result = check_effort_levels_cli(
        _with_levels(_with_claude(settings, exe), **{"claude-x": ["extra_high"]})
    )
    assert result.status == CheckStatus.FAIL
    assert result.detail == f"1 of 6 [effort_levels] level(s) not accepted by {exe}"
    assert result.remediation == (
        f"extra_high: {_UNKNOWN_EFFORT_WARNING}\n"
        "Rename each in [effort_levels] (and in the task YAMLs that use it) to a "
        "level `claude --help` lists under --effort."
    )


def test_check_effort_levels_cli_ignores_stderr_every_run_prints(
    settings: Settings, tmp_path: Path
) -> None:
    """A notice the CLI prints whatever the flags (an update nag) is not a
    complaint about the level."""
    exe = _fake_claude(tmp_path, 'echo "A new version is available" >&2\n' + _VERSION_LINE)
    assert check_effort_levels_cli(_with_claude(settings, exe)).status == CheckStatus.PASS


def test_check_effort_levels_cli_fails_on_a_level_that_exits_nonzero(
    settings: Settings, tmp_path: Path
) -> None:
    """A future CLI that refuses an unknown level outright is caught too."""
    exe = _fake_claude(tmp_path, 'if [ "$2" = "max" ]; then exit 2; fi\n' + _VERSION_LINE)
    result = check_effort_levels_cli(_with_claude(settings, exe))
    assert result.status == CheckStatus.FAIL
    assert result.remediation.splitlines()[0] == "max: exited 2"


def test_check_effort_levels_cli_fails_when_version_fails(
    settings: Settings, tmp_path: Path
) -> None:
    exe = _fake_claude(tmp_path, 'echo "config is corrupt" >&2\nexit 1\n')
    result = check_effort_levels_cli(_with_claude(settings, exe))
    assert result.status == CheckStatus.FAIL
    assert result.detail == f"`{exe} --version` exited 1"
    assert result.remediation == "config is corrupt"


def test_check_effort_levels_cli_fails_when_claude_cannot_start(
    settings: Settings, tmp_path: Path
) -> None:
    exe = tmp_path / "claude"
    exe.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
    exe.chmod(0o755)
    result = check_effort_levels_cli(_with_claude(settings, exe))
    assert result.status == CheckStatus.FAIL
    assert result.detail.startswith(f"`{exe} --version` failed: FileNotFoundError: ")


def test_check_effort_levels_cli_reports_a_level_that_hangs(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("claude_task_runner.doctor.checks._CLAUDE_VERSION_TIMEOUT_S", 1)
    exe = _fake_claude(tmp_path, 'if [ "$2" = "low" ]; then sleep 5; fi\n' + _VERSION_LINE)
    result = check_effort_levels_cli(_with_claude(settings, exe))
    assert result.status == CheckStatus.FAIL
    assert result.detail == f"1 of 5 [effort_levels] level(s) not accepted by {exe}"
    assert result.remediation.startswith("low: TimeoutExpired: ")


def test_check_effort_levels_cli_skips_without_claude(settings: Settings, tmp_path: Path) -> None:
    """claude_binary FAILs for a missing CLI; this check does not FAIL twice."""
    missing = tmp_path / "no-such-claude"
    result = check_effort_levels_cli(_with_claude(settings, missing))
    assert result.status == CheckStatus.WARN
    assert result.detail == (f"skipped: {str(missing)!r} not found on PATH (see claude_binary)")


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("CTR_RUN_LIVE_TESTS") != "1", reason="set CTR_RUN_LIVE_TESTS=1 to run"
)
def test_check_effort_levels_cli_passes_with_the_installed_claude(tmp_path: Path) -> None:
    """The packaged [effort_levels] against the real CLI on this machine."""
    exe = shutil.which("claude")
    assert exe is not None, "the live test needs claude on PATH"
    assert not Path(exe).resolve().is_relative_to(tmp_path.parent.parent), exe  # not a fake
    result = check_effort_levels_cli(load_settings(None))
    assert result.status == CheckStatus.PASS, result.remediation
    assert (
        result.detail
        == f"{exe} accepts all 5 [effort_levels] levels: high, low, max, medium, xhigh"
    )


# ---------------------------------------------------------------------------
# check_accounts (replaces the old check_claude_config_dir)
# ---------------------------------------------------------------------------


def _set_accounts(settings: Settings, accounts: list[AccountSettings]) -> Settings:
    """Helper: return a Settings copy with the given [[accounts]] list."""
    return settings.model_copy(update={"accounts": accounts})


def test_check_accounts_default_account_no_config_dir_passes(settings: Settings) -> None:
    """Synthesised default account with empty config_dir → PASS."""
    # The loader's back-compat shim already populated a single
    # 'default' account from the empty legacy field.
    assert len(settings.accounts) == 1
    assert settings.accounts[0].name == "default"
    assert settings.accounts[0].config_dir == ""
    result = check_accounts(settings)
    assert result.status == CheckStatus.PASS
    assert "default" in result.detail


def test_check_accounts_explicit_present_with_creds(settings: Settings, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "claude_personal"
    cfg_dir.mkdir()
    (cfg_dir / ".credentials.json").write_text("{}", encoding="utf-8")
    s = _set_accounts(
        settings,
        [AccountSettings(name="personal", config_dir=str(cfg_dir))],
    )
    result = check_accounts(s)
    assert result.status == CheckStatus.PASS
    assert "personal" in result.detail


def test_check_accounts_explicit_missing_dir_fails(settings: Settings, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "does_not_exist"
    s = _set_accounts(
        settings,
        [AccountSettings(name="personal", config_dir=str(cfg_dir))],
    )
    result = check_accounts(s)
    assert result.status == CheckStatus.FAIL
    assert "does not exist" in result.remediation


def test_check_accounts_no_credentials_warns(settings: Settings, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "claude_unloggedin"
    cfg_dir.mkdir()
    s = _set_accounts(
        settings,
        [AccountSettings(name="personal", config_dir=str(cfg_dir))],
    )
    result = check_accounts(s)
    assert result.status == CheckStatus.WARN
    assert "no .credentials.json" in result.remediation


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches everything")
def test_check_accounts_a_home_the_supervisor_cannot_search_is_a_fail_naming_it(
    settings: Settings, tmp_path: Path
) -> None:
    """A claude account of another user whose home is mode 0750: reported, not raised, and
    the other accounts are still checked."""
    sealed = tmp_path / "sealed"
    (sealed / ".claude").mkdir(parents=True)
    ok = tmp_path / "ok"
    ok.mkdir()
    (ok / ".credentials.json").write_text("{}")
    s = _set_accounts(
        settings,
        [
            AccountSettings(name="theirs", config_dir=str(sealed / ".claude")),
            AccountSettings(name="mine", config_dir=str(ok)),
        ],
    )
    sealed.chmod(0)
    try:
        result = check_accounts(s)
    finally:
        sealed.chmod(0o755)
    assert result.status == CheckStatus.FAIL
    assert "1 of 2 accounts have a missing or unreadable directory" in result.detail
    assert f"theirs: cannot check {sealed / '.claude'}: " in result.remediation
    assert "Permission denied" in result.remediation


def test_check_accounts_multi_mixed_states(settings: Settings, tmp_path: Path) -> None:
    """One PASS + one WARN + one FAIL → FAIL (highest severity wins)."""
    good = tmp_path / "good"
    good.mkdir()
    (good / ".credentials.json").write_text("{}", encoding="utf-8")
    nocreds = tmp_path / "nocreds"
    nocreds.mkdir()
    s = _set_accounts(
        settings,
        [
            AccountSettings(name="a1", config_dir=str(good)),
            AccountSettings(name="a2", config_dir=str(nocreds)),
            AccountSettings(name="a3", config_dir=str(tmp_path / "missing")),
        ],
    )
    result = check_accounts(s)
    assert result.status == CheckStatus.FAIL
    assert "a3" in result.remediation


# ---------------------------------------------------------------------------
# check_legacy_claude_config_dir
# ---------------------------------------------------------------------------


def test_check_legacy_config_dir_unset(settings: Settings) -> None:
    """No legacy field set → PASS."""
    assert settings.claude.config_dir == ""
    result = check_legacy_claude_config_dir(settings)
    assert result.status == CheckStatus.PASS
    assert "no legacy" in result.detail


def test_check_legacy_config_dir_synthesised(settings: Settings) -> None:
    """[claude].config_dir set, no explicit [[accounts]] → PASS (supported)."""
    legacy = "/home/x/.claude_personal"
    s = settings.model_copy(
        update={
            "claude": settings.claude.model_copy(update={"config_dir": legacy}),
            "accounts": [AccountSettings(name="default", config_dir=legacy)],
        }
    )
    result = check_legacy_claude_config_dir(s)
    assert result.status == CheckStatus.PASS
    assert "synthesised" in result.detail


def test_check_legacy_config_dir_conflicts_with_explicit(settings: Settings) -> None:
    """Both legacy field AND explicit [[accounts]] set → WARN."""
    s = settings.model_copy(
        update={
            "claude": settings.claude.model_copy(update={"config_dir": "/legacy/path"}),
            "accounts": [AccountSettings(name="personal", config_dir="/different/path")],
        }
    )
    result = check_legacy_claude_config_dir(s)
    assert result.status == CheckStatus.WARN
    assert "ignored" in result.detail


# ---------------------------------------------------------------------------
# check_account_policies
# ---------------------------------------------------------------------------


def test_check_account_policies_defaults_pass(settings: Settings) -> None:
    """Default settings (single 'default' account, empty config_dir) → PASS.

    Empty config_dir → policy defaults apply. Per-account dispatch_pct
    fields default to None ('inherit queue-wide') under ADR-0022, so the
    doctor report shows them as 'inherit' rather than numeric bands.
    """
    from claude_task_runner.doctor.checks import check_account_policies

    result = check_account_policies(settings)
    assert result.status == CheckStatus.PASS
    assert "max_concurrency=1" in result.detail
    # ADR-0022 — None per-account fields render as 'inherit' for every
    # dispatch_pct field (day, night, week).
    assert "day=inherit/inherit" in result.detail
    assert "night=inherit/inherit" in result.detail
    assert "week early=inherit/eow=inherit" in result.detail


def test_check_account_policies_present_file_reported(settings: Settings, tmp_path: Path) -> None:
    """An on-disk per-account file is parsed and reported."""
    from claude_task_runner.doctor.checks import check_account_policies

    cfg_dir = tmp_path / "personal"
    cfg_dir.mkdir()
    (cfg_dir / "runner-account.toml").write_text(
        "[concurrency]\nmax_concurrency = 5\n", encoding="utf-8"
    )
    s = _set_accounts(settings, [AccountSettings(name="personal", config_dir=str(cfg_dir))])
    result = check_account_policies(s)
    assert result.status == CheckStatus.PASS
    assert "max_concurrency=5" in result.detail


def test_check_account_policies_invalid_file_fails(settings: Settings, tmp_path: Path) -> None:
    from claude_task_runner.doctor.checks import check_account_policies

    cfg_dir = tmp_path / "broken"
    cfg_dir.mkdir()
    (cfg_dir / "runner-account.toml").write_text("] not toml [", encoding="utf-8")
    s = _set_accounts(settings, [AccountSettings(name="broken", config_dir=str(cfg_dir))])
    result = check_account_policies(s)
    assert result.status == CheckStatus.FAIL
    assert "broken" in result.remediation


def test_check_account_policies_unknown_timezone_fails(settings: Settings, tmp_path: Path) -> None:
    """The throttle would raise on the name at its first decision for the account."""
    from claude_task_runner.doctor.checks import check_account_policies

    cfg_dir = tmp_path / "far"
    cfg_dir.mkdir()
    (cfg_dir / "runner-account.toml").write_text(
        '[dispatch_pct]\ntimezone = "Not/AZone"\n', encoding="utf-8"
    )
    s = _set_accounts(settings, [AccountSettings(name="far", config_dir=str(cfg_dir))])
    result = check_account_policies(s)
    assert result.status == CheckStatus.FAIL
    assert "far" in result.remediation
    assert "[dispatch_pct].timezone = 'Not/AZone' is not an IANA time zone name" in (
        result.remediation
    )


# ---------------------------------------------------------------------------
# check_dispatch_pct_legacy (ADR-0022 migration check)
# ---------------------------------------------------------------------------


def test_check_dispatch_pct_legacy_clean_queue_passes(settings: Settings, queue_dir: Path) -> None:
    """No claude_runner.toml, no per-account TOMLs → PASS."""
    from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

    result = check_dispatch_pct_legacy(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "no legacy" in result.detail


def test_check_dispatch_pct_legacy_queue_toml_with_throttle_fails(
    settings: Settings, queue_dir: Path
) -> None:
    """A queue-side claude_runner.toml with a [throttle.*] block → FAIL."""
    from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

    (queue_dir / "claude_runner.toml").write_text(
        "[throttle.five_hour]\nband_full_dispatch_max_pct = 40\n",
        encoding="utf-8",
    )
    result = check_dispatch_pct_legacy(settings, queue_dir)
    assert result.status == CheckStatus.FAIL
    assert "legacy" in result.detail.lower() or "throttle" in result.detail.lower()
    assert "dispatch_pct" in result.remediation


def test_check_dispatch_pct_legacy_per_account_with_throttle_fails(
    settings: Settings, queue_dir: Path, tmp_path: Path
) -> None:
    """A per-account runner-account.toml with [throttle.*] → FAIL."""
    from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

    cfg_dir = tmp_path / "personal"
    cfg_dir.mkdir()
    (cfg_dir / "runner-account.toml").write_text(
        "[throttle.five_hour]\ndaytime_band_full_dispatch_max_pct = 30\n",
        encoding="utf-8",
    )
    s = _set_accounts(settings, [AccountSettings(name="personal", config_dir=str(cfg_dir))])
    result = check_dispatch_pct_legacy(s, queue_dir)
    assert result.status == CheckStatus.FAIL
    assert str(cfg_dir / "runner-account.toml") in result.remediation


def test_check_dispatch_pct_legacy_passes_over_a_toml_that_does_not_load(
    settings: Settings, queue_dir: Path, tmp_path: Path
) -> None:
    """tomllib raises a bare ValueError for an integer past the digit limit.
    check_account_policies reports that file; this check passes over it."""
    from claude_task_runner.doctor.checks import check_account_policies, check_dispatch_pct_legacy

    cfg_dir = tmp_path / "personal"
    cfg_dir.mkdir()
    path = cfg_dir / "runner-account.toml"
    path.write_text(f"[concurrency]\nmax_concurrency = {PAST_DIGIT_LIMIT}\n", encoding="utf-8")
    s = _set_accounts(settings, [AccountSettings(name="personal", config_dir=str(cfg_dir))])

    legacy = check_dispatch_pct_legacy(s, queue_dir)
    policies = check_account_policies(s)

    assert (legacy.status, legacy.detail) == (
        CheckStatus.PASS,
        "no legacy [throttle.*] blocks across 0 TOML(s); 1 that did not load left out "
        "(account_policies reports them)",
    )
    assert (policies.status, policies.remediation) == (
        CheckStatus.FAIL,
        f"personal: Invalid TOML in {path}: {digit_limit_error()}",
    )


def test_check_dispatch_pct_legacy_counts_only_the_tomls_it_read(
    settings: Settings, queue_dir: Path, tmp_path: Path
) -> None:
    """Of two account files, one loads and one does not: the detail counts
    the one it read and says it left the other out."""
    from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

    good = tmp_path / "personal"
    good.mkdir()
    (good / "runner-account.toml").write_text("[concurrency]\nmax_concurrency = 2\n")
    bad = tmp_path / "work"
    bad.mkdir()
    (bad / "runner-account.toml").write_text("[concurrency\n")
    s = _set_accounts(
        settings,
        [
            AccountSettings(name="personal", config_dir=str(good)),
            AccountSettings(name="work", config_dir=str(bad)),
        ],
    )

    legacy = check_dispatch_pct_legacy(s, queue_dir)

    assert (legacy.status, legacy.detail) == (
        CheckStatus.PASS,
        "no legacy [throttle.*] blocks across 1 TOML(s); 1 that did not load left out "
        "(account_policies reports them)",
    )


def test_check_dispatch_pct_legacy_dispatch_pct_block_passes(
    settings: Settings, queue_dir: Path
) -> None:
    """A queue TOML carrying [dispatch_pct.*] (new schema) → PASS."""
    from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

    (queue_dir / "claude_runner.toml").write_text(
        "[dispatch_pct.day]\nfivehr_slowdown_pct = 40\nfivehr_stop_pct = 60\n",
        encoding="utf-8",
    )
    result = check_dispatch_pct_legacy(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_dispatch_pct_legacy_skips_unparseable_toml(
    settings: Settings, queue_dir: Path, tmp_path: Path
) -> None:
    """An unparseable per-account TOML is skipped (the loader / other
    checks surface the parse error). Verifies the defensive
    ``except TOMLDecodeError`` branch in :func:`check_dispatch_pct_legacy`.
    """
    from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

    cfg_dir = tmp_path / "broken"
    cfg_dir.mkdir()
    (cfg_dir / "runner-account.toml").write_text("this is not = valid toml [[\n", encoding="utf-8")
    s = _set_accounts(settings, [AccountSettings(name="broken", config_dir=str(cfg_dir))])
    result = check_dispatch_pct_legacy(s, queue_dir)
    # Unparseable file is skipped; with no other offenders the check passes.
    assert result.status == CheckStatus.PASS


# ---------------------------------------------------------------------------
# check_account_sudo
# ---------------------------------------------------------------------------


def test_check_account_sudo_no_linux_user_passes(settings: Settings) -> None:
    """Default settings have no linux_user → PASS skip."""
    result = check_account_sudo(settings)
    assert result.status == CheckStatus.PASS
    assert "no accounts" in result.detail


def test_check_account_sudo_self_user_is_noop(settings: Settings) -> None:
    """linux_user matching the supervisor's user is treated as no-op."""
    import getpass

    self_user = getpass.getuser()
    s = _set_accounts(
        settings,
        [AccountSettings(name="self", config_dir="", linux_user=self_user)],
    )
    # Patch the helper to avoid pwd lookup variance and force a known
    # username — the check should return PASS without calling sudo.
    with patch("claude_task_runner.doctor.checks._current_username", return_value=self_user):
        result = check_account_sudo(s)
    assert result.status == CheckStatus.PASS
    assert "no-op" in result.detail


def test_check_account_sudo_fail_on_nonzero(settings: Settings) -> None:
    """sudo returns non-zero → FAIL with remediation listing the snippet."""
    s = _set_accounts(
        settings,
        [
            AccountSettings(
                name="work",
                config_dir="",
                linux_user="some-other-user",
            )
        ],
    )

    class _R:
        returncode = 1
        stderr = "sudo: a password is required\n"

    with (
        patch("claude_task_runner.doctor.checks._current_username", return_value="me"),
        patch("claude_task_runner.doctor.checks.subprocess.run", return_value=_R()),
        patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/sudo"),
    ):
        result = check_account_sudo(s)
    assert result.status == CheckStatus.FAIL
    assert "some-other-user" in result.remediation
    assert "NOPASSWD" in result.remediation


def test_check_account_sudo_pass_when_sudo_succeeds(settings: Settings) -> None:
    """sudo returns 0 → PASS."""
    s = _set_accounts(
        settings,
        [
            AccountSettings(
                name="work",
                config_dir="",
                linux_user="bill-work",
            )
        ],
    )

    class _R:
        returncode = 0
        stderr = ""

    with (
        patch("claude_task_runner.doctor.checks._current_username", return_value="bill"),
        patch("claude_task_runner.doctor.checks.subprocess.run", return_value=_R()),
        patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/sudo"),
    ):
        result = check_account_sudo(s)
    assert result.status == CheckStatus.PASS
    assert "work" in result.detail


def test_check_account_sudo_missing_sudo_binary(settings: Settings) -> None:
    """sudo not on PATH but linux_user requested → FAIL."""
    s = _set_accounts(
        settings,
        [AccountSettings(name="work", config_dir="", linux_user="bill-work")],
    )
    with patch("claude_task_runner.doctor.checks.shutil.which", return_value=None):
        result = check_account_sudo(s)
    assert result.status == CheckStatus.FAIL
    assert "sudo" in result.detail


# ---------------------------------------------------------------------------
# _current_username (best-effort; logs at DEBUG on failure)
# ---------------------------------------------------------------------------


def test_current_username_returns_name_normally() -> None:
    """On a normal POSIX host the lookup succeeds and is non-empty."""
    import getpass

    assert _current_username() == getpass.getuser()


def test_current_username_empty_and_debug_logged_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pwd lookup failure → empty string AND a DEBUG log (audit finding:
    the empty-on-failure path was previously silent telemetry gap)."""
    with (
        patch("claude_task_runner.config.linux_user.os.getuid", side_effect=OSError("boom")),
        caplog.at_level("DEBUG", logger="claude_task_runner.config.linux_user"),
    ):
        result = _current_username()
    assert result == ""
    assert any(
        "could not resolve current username" in r.getMessage()
        for r in caplog.records
        if r.levelname == "DEBUG"
    )


# ---------------------------------------------------------------------------
# check_queue_perms_for_linux_users
# ---------------------------------------------------------------------------


def test_check_queue_perms_no_linux_user_skipped(settings: Settings, queue_dir: Path) -> None:
    result = check_queue_perms_for_linux_users(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "skipped" in result.detail


def test_check_queue_perms_missing_queue_dir(settings: Settings, tmp_path: Path) -> None:
    s = _set_accounts(
        settings,
        [AccountSettings(name="work", config_dir="", linux_user="bill-work")],
    )
    result = check_queue_perms_for_linux_users(s, tmp_path / "nope")
    assert result.status == CheckStatus.FAIL
    assert "queue dir not found" in result.detail


def test_check_queue_perms_unknown_linux_user(settings: Settings, queue_dir: Path) -> None:
    """Account linux_user that doesn't exist on this host → FAIL."""
    s = _set_accounts(
        settings,
        [
            AccountSettings(
                name="work",
                config_dir="",
                linux_user="no-such-user-on-any-host",
            )
        ],
    )
    result = check_queue_perms_for_linux_users(s, queue_dir)
    assert result.status == CheckStatus.FAIL
    assert "does not exist" in result.remediation


@pytest.mark.parametrize(
    ("mode", "status"),
    [(0o2750, CheckStatus.FAIL), (0o2770, CheckStatus.PASS), (0o2720, CheckStatus.PASS)],
    ids=["group-read-only", "group-read-write", "group-write-only"],
)
def test_check_queue_perms_wants_the_groups_write_bit(
    settings: Settings, tmp_path: Path, mode: int, status: CheckStatus
) -> None:
    """A queue directory the group can read but not write does not let another account's
    files be created: only the write bit decides."""
    import os
    import pwd

    me = pwd.getpwuid(os.getuid()).pw_name
    queue = tmp_path / "queue"
    for sub in (
        "",
        "todo",
        ".claude_task_runner",
        ".claude_task_runner/state",
        ".claude_task_runner/sidecar",
    ):
        (queue / sub).mkdir(parents=True, exist_ok=True)
    for path in (
        queue,
        queue / "todo",
        queue / ".claude_task_runner",
        queue / ".claude_task_runner" / "state",
        queue / ".claude_task_runner" / "sidecar",
    ):
        path.chmod(mode)
    s = _set_accounts(settings, [AccountSettings(name="work", config_dir="", linux_user=me)])
    got = check_queue_perms_for_linux_users(s, queue)
    assert got.status == status, got.remediation
    if status is CheckStatus.FAIL:
        assert "not group-writable (mode=0o750)" in got.remediation


# ---------------------------------------------------------------------------
# check_global_lock
# ---------------------------------------------------------------------------


@contextmanager
def _global_lock_at(path: Path) -> Iterator[None]:
    with patch(
        "claude_task_runner.doctor.checks.pidfile_mod.global_lock_path",
        return_value=path,
    ):
        yield


FREE_DETAIL = "free (no supervisor running)"


def test_check_global_lock_no_file(settings: Settings, tmp_path: Path) -> None:
    with _global_lock_at(tmp_path / "nonexistent.lock"):
        result = check_global_lock(settings)
    assert result.status == CheckStatus.PASS
    assert result.detail == FREE_DETAIL
    assert not (tmp_path / "nonexistent.lock").exists()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("12345", id="a-pid"),
        pytest.param("not a number", id="unreadable-pid"),
        pytest.param("", id="empty"),
        pytest.param(f"{os.getpid()}", id="a-live-pid-as-after-pid-reuse"),
    ],
)
def test_check_global_lock_file_nobody_holds(
    settings: Settings, tmp_path: Path, content: str
) -> None:
    """Regression: doctor used to judge the lock by the PID in the file.

    The file keeps the last holder's PID after it exits, so doctor warned
    "stale" after every stop and suggested rm, and a PID that the OS had
    given to another process read as a running supervisor. The lock is
    free whatever the file says, and the next supervisor locks it again."""
    lock = tmp_path / "global.lock"
    lock.write_text(content, encoding="utf-8")
    with _global_lock_at(lock):
        result = check_global_lock(settings)
    assert result.status == CheckStatus.PASS
    assert result.detail == FREE_DETAIL


def test_check_global_lock_held(settings: Settings, tmp_path: Path) -> None:
    lock = tmp_path / "global.lock"
    with acquire_global_lock(lock_path=lock), _global_lock_at(lock):
        result = check_global_lock(settings)
    assert result.status == CheckStatus.PASS
    assert result.detail == f"held by the supervisor with PID {os.getpid()}"


def test_check_global_lock_held_before_its_pid_is_written(
    settings: Settings, tmp_path: Path
) -> None:
    lock = tmp_path / "global.lock"
    lock.write_text("", encoding="utf-8")
    with lock.open("a+") as fh, _global_lock_at(lock):
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        result = check_global_lock(settings)
    assert result.status == CheckStatus.PASS
    assert result.detail == "held by a supervisor that has not written its PID yet"


@pytest.mark.skipif(os.geteuid() == 0, reason="root is not denied by file permissions")
def test_check_global_lock_file_that_cannot_be_opened(settings: Settings, tmp_path: Path) -> None:
    lock = tmp_path / "global.lock"
    lock.write_text("", encoding="utf-8")
    lock.chmod(0o000)
    try:
        with _global_lock_at(lock):
            result = check_global_lock(settings)
    finally:
        lock.chmod(0o600)
    assert result.status == CheckStatus.WARN
    assert result.detail == f"could not check {lock}: [Errno 13] Permission denied: '{lock}'"
    assert result.remediation == (
        f"`claude-task-runner supervisor start` must be able to open {lock} for reading "
        f"and writing. Check its owner and mode: ls -l {lock}"
    )


# ---------------------------------------------------------------------------
# check_queue_layout
# ---------------------------------------------------------------------------


def test_check_queue_layout_missing_queue_dir(settings: Settings, tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    result = check_queue_layout(settings, missing)
    assert result.status == CheckStatus.FAIL
    assert result.detail == (
        f"queue dir is not an existing directory: {missing}; "
        "the checks that read the queue did not run"
    )
    assert result.remediation == (
        "Check --queue (it defaults to the current directory). "
        f"To start a new queue there: mkdir -p {missing}/todo"
    )
    assert not missing.exists()


def test_check_queue_layout_file_is_not_a_queue(settings: Settings, tmp_path: Path) -> None:
    """A file passed the old ``exists()`` test, and making its runtime dir raised."""
    path = tmp_path / "q"
    path.write_text("")
    result = check_queue_layout(settings, path)
    assert result.status == CheckStatus.FAIL
    assert result.detail == (
        f"queue dir is not an existing directory: {path}; "
        "the checks that read the queue did not run"
    )
    assert path.read_text() == ""


def test_check_queue_layout_happy_path(settings: Settings, queue_dir: Path) -> None:
    # queue_dir fixture already created todo/ via todo_dir().
    result = check_queue_layout(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_queue_layout_missing_todo_warns(settings: Settings, tmp_path: Path) -> None:
    qd = tmp_path / "q"
    qd.mkdir()
    # No todo/ subdir.
    result = check_queue_layout(settings, qd)
    assert result.status == CheckStatus.WARN
    assert "todo/" in result.detail


# ---------------------------------------------------------------------------
# check_legacy_runner_dir (ADR-0007 — pre-v2 .claude_runner/ surface)
# ---------------------------------------------------------------------------


def test_check_legacy_runner_dir_absent_passes(settings: Settings, queue_dir: Path) -> None:
    """No legacy .claude_runner/ → PASS (the steady state)."""
    result = check_legacy_runner_dir(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "no legacy" in result.detail


def test_check_legacy_runner_dir_present_warns(settings: Settings, queue_dir: Path) -> None:
    """A lingering pre-v2 .claude_runner/ → WARN pointing at archive/delete."""
    legacy = queue_dir / ".claude_runner"
    legacy.mkdir()
    (legacy / "state").mkdir()  # some old cruft inside
    result = check_legacy_runner_dir(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert str(legacy) in result.detail
    assert "ADR-0007" in result.detail
    # Remediation must give an actionable archive/delete command naming
    # the absolute path.
    assert str(legacy) in result.remediation
    assert "rm -rf" in result.remediation or "mv" in result.remediation
    # And it must NOT be confused with the current runtime dir.
    assert ".claude_task_runner" in result.remediation


def test_check_legacy_runner_dir_ignores_current_runtime_dir(
    settings: Settings, queue_dir: Path
) -> None:
    """Only ``.claude_runner`` triggers — the current
    ``.claude_task_runner`` runtime dir must never be flagged."""
    (queue_dir / ".claude_task_runner").mkdir(exist_ok=True)
    # No .claude_runner present.
    result = check_legacy_runner_dir(settings, queue_dir)
    assert result.status == CheckStatus.PASS


# ---------------------------------------------------------------------------
# check_task_yamls
# ---------------------------------------------------------------------------


def _make_task(qd: Path, task_id: str, **overrides: object) -> Task:
    payload: dict[str, object] = {"id": task_id, "title": f"Task {task_id}", "prompt": "do thing"}
    payload.update(overrides)
    task = Task.model_validate(payload)
    write_task_atomic(task, task_path_for(qd, task_id))
    return task


def test_check_task_yamls_empty_passes(settings: Settings, queue_dir: Path) -> None:
    result = check_task_yamls(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "0 valid task YAMLs" in result.detail


def test_check_task_yamls_all_valid(settings: Settings, queue_dir: Path) -> None:
    _make_task(queue_dir, "t1")
    _make_task(queue_dir, "t2")
    result = check_task_yamls(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "2 valid" in result.detail


def test_check_task_yamls_one_invalid(settings: Settings, queue_dir: Path) -> None:
    _make_task(queue_dir, "t1")
    # Write a malformed YAML into todo/.
    bad = queue_dir / "todo" / "bad.yaml"
    bad.write_text("not yaml: ][", encoding="utf-8")
    result = check_task_yamls(settings, queue_dir)
    assert result.status == CheckStatus.FAIL
    assert "1 of 2" in result.detail


def test_check_task_yamls_fails_on_an_effort_the_model_does_not_accept(
    settings: Settings, queue_dir: Path
) -> None:
    """ADR-0010: the schema cannot check the (model, effort) pair, so the
    doctor does, against the queue's [effort_levels]."""
    _make_task(queue_dir, "t1")
    _make_task(queue_dir, "t2", model="claude-sonnet-4-6", effort="max")
    result = check_task_yamls(settings, queue_dir)
    assert result.status == CheckStatus.FAIL
    assert result.detail == "1 of 2 task YAMLs invalid"
    assert result.remediation == (
        "t2.yaml: invalid effort: effort 'max' not in accepted set for model "
        "'claude-sonnet-4-6': ['high', 'low', 'medium']"
    )


def test_check_task_yamls_fails_on_a_model_missing_from_effort_levels(
    settings: Settings, queue_dir: Path
) -> None:
    _make_task(queue_dir, "t1", model="claude-newmodel-99", effort="high")
    result = check_task_yamls(settings, queue_dir)
    assert result.status == CheckStatus.FAIL
    assert result.detail == "1 of 1 task YAMLs invalid"
    assert result.remediation == (
        "t1.yaml: invalid effort: model 'claude-newmodel-99' has no effort levels "
        'configured; add "claude-newmodel-99" = [<levels>] under [effort_levels] in '
        "claude_runner.toml or use a configured model"
    )


def test_check_task_yamls_uses_the_queue_effort_levels(settings: Settings, queue_dir: Path) -> None:
    """A pair only the queue's own [effort_levels] accepts passes, and a
    previous-generation pair the package defaults keep passes too."""
    _make_task(queue_dir, "t1", model="claude-custom-1", effort="low")
    _make_task(queue_dir, "t2", model="claude-opus-4-7", effort="xhigh")
    queue_settings = settings.model_copy(
        update={"effort_levels": {**settings.effort_levels, "claude-custom-1": ["low"]}}
    )
    result = check_task_yamls(queue_settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert result.detail == "2 valid task YAMLs in todo/"


# ---------------------------------------------------------------------------
# _extract_paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prompt, expected",
    [
        ("see /home/user/file.txt for details", {Path("/home/user/file.txt")}),
        (
            "papers at /home/user/a.pdf and /home/user/b.pdf",
            {Path("/home/user/a.pdf"), Path("/home/user/b.pdf")},
        ),
        ("template ${task_id}/output.r is built", set()),  # env-var placeholder
        ("URL https://example.com/path skipped", set()),  # the (?<!://) guard
        ("relative/path/only.txt is fine", set()),  # not absolute
        ("trailing punct /home/x/y.txt,", {Path("/home/x/y.txt")}),
        # Trailing _ and - are stripped from the path, leaving the
        # remainder. /home/x/y_ → /home/x/y.
        ("trailing underscore /home/x/y_", {Path("/home/x/y")}),
    ],
)
def test_extract_paths(prompt: str, expected: set[Path]) -> None:
    assert _extract_paths(prompt) == expected


# ---------------------------------------------------------------------------
# check_task_paths
# ---------------------------------------------------------------------------


def test_check_task_paths_disabled_passes(settings: Settings, queue_dir: Path) -> None:
    result = check_task_paths(settings, queue_dir, enabled=False)
    assert result.status == CheckStatus.PASS
    assert "skipped" in result.detail


def test_check_task_paths_no_paths_referenced(settings: Settings, queue_dir: Path) -> None:
    _make_task(queue_dir, "t1")  # default prompt has no absolute paths
    result = check_task_paths(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_task_paths_all_present(settings: Settings, queue_dir: Path, tmp_path: Path) -> None:
    existing = tmp_path / "real_input.txt"
    existing.write_text("hello", encoding="utf-8")
    task = Task.model_validate({"id": "t1", "title": "t", "prompt": f"read {existing}"})
    write_task_atomic(task, task_path_for(queue_dir, "t1"))
    result = check_task_paths(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_task_paths_warns_on_missing(
    settings: Settings, queue_dir: Path, tmp_path: Path
) -> None:
    missing = tmp_path / "no_such_file.txt"
    task = Task.model_validate({"id": "t1", "title": "t", "prompt": f"read {missing}"})
    write_task_atomic(task, task_path_for(queue_dir, "t1"))
    result = check_task_paths(settings, queue_dir)
    assert result.status == CheckStatus.WARN


def test_check_task_paths_skips_unparseable(settings: Settings, queue_dir: Path) -> None:
    """Unparseable task YAMLs are skipped here (check_task_yamls handles them)."""
    bad = queue_dir / "todo" / "bad.yaml"
    bad.write_text("not yaml: ][", encoding="utf-8")
    result = check_task_paths(settings, queue_dir)
    assert result.status == CheckStatus.PASS  # no countable referenced paths


# ---------------------------------------------------------------------------
# check_state_yamls
# ---------------------------------------------------------------------------


def test_check_state_yamls_empty(settings: Settings, queue_dir: Path) -> None:
    result = check_state_yamls(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_state_yamls_invalid_file(settings: Settings, queue_dir: Path) -> None:
    state_dir = queue_dir / ".claude_task_runner" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "bad.yaml").write_text("not yaml: ][", encoding="utf-8")
    result = check_state_yamls(settings, queue_dir)
    assert result.status == CheckStatus.FAIL


def test_check_state_yamls_flags_a_pid_past_the_digit_limit(
    settings: Settings, queue_dir: Path
) -> None:
    """The check reports the file instead of dying on its ValueError."""
    state_dir = queue_dir / ".claude_task_runner" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "huge.yaml").write_text(
        f"schema_version: 2\ntask_id: huge\npid: {PAST_DIGIT_LIMIT}\n", encoding="utf-8"
    )
    result = check_state_yamls(settings, queue_dir)
    assert (result.status, result.detail, result.remediation) == (
        CheckStatus.FAIL,
        "1 of 1 state YAMLs invalid",
        f"huge.yaml: {state_dir / 'huge.yaml'}: invalid YAML: {digit_limit_error()}",
    )


# ---------------------------------------------------------------------------
# check_orphaned_sessions (ADR-0024)
# ---------------------------------------------------------------------------


def test_check_orphaned_sessions_empty_queue_passes(settings: Settings, queue_dir: Path) -> None:
    result = check_orphaned_sessions(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_orphaned_sessions_no_sessions_passes(settings: Settings, queue_dir: Path) -> None:
    """State YAMLs exist but none carry a session_id — nothing to orphan."""
    write_state_atomic(TaskState(task_id="t1", status="pending"), state_path_for(queue_dir, "t1"))
    result = check_orphaned_sessions(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_orphaned_sessions_all_match_passes(settings: Settings, queue_dir: Path) -> None:
    settings = _set_accounts(
        settings,
        [
            AccountSettings(name="personal", config_dir=""),
            AccountSettings(name="work", config_dir=""),
        ],
    )
    write_state_atomic(
        TaskState(
            task_id="t1",
            status="failed",
            session_id="abc",
            session_account="work",
        ),
        state_path_for(queue_dir, "t1"),
    )
    result = check_orphaned_sessions(settings, queue_dir)
    assert result.status == CheckStatus.PASS


def test_check_orphaned_sessions_warns_on_unknown_account(
    settings: Settings, queue_dir: Path
) -> None:
    settings = _set_accounts(settings, [AccountSettings(name="personal", config_dir="")])
    write_state_atomic(
        TaskState(
            task_id="t1",
            status="failed",
            session_id="abc",
            session_account="work",
        ),
        state_path_for(queue_dir, "t1"),
    )
    result = check_orphaned_sessions(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert "t1" in result.remediation
    assert "work" in result.remediation
    assert "restart-fresh" in result.remediation


def test_check_orphaned_sessions_uses_runs_fallback(settings: Settings, queue_dir: Path) -> None:
    """Legacy state YAML without ``session_account`` field still resolves
    its host via the runs[] fallback."""
    settings = _set_accounts(settings, [AccountSettings(name="personal", config_dir="")])
    from claude_task_runner.queue.schema import RunRecord

    t = datetime(2026, 5, 21, tzinfo=UTC)
    legacy = TaskState(
        task_id="legacy",
        status="failed",
        session_id="abc",
        # session_account intentionally None — pre-ADR-0024 YAML.
        runs=[
            RunRecord(
                attempt=1,
                started_at=t,
                finished_at=t,
                stop_reason="end_turn",
                duration_s=1,
                account="work",
            ),
        ],
    )
    write_state_atomic(legacy, state_path_for(queue_dir, "legacy"))
    result = check_orphaned_sessions(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert "legacy" in result.remediation
    assert "work" in result.remediation


# ---------------------------------------------------------------------------
# check_supervisor_state
# ---------------------------------------------------------------------------


def test_check_supervisor_state_no_file(settings: Settings, queue_dir: Path) -> None:
    result = check_supervisor_state(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "never started" in result.detail


def test_check_supervisor_state_valid(settings: Settings, queue_dir: Path) -> None:
    snap = SupervisorSnapshot.model_validate(
        {
            "state": SupervisorState.IDLE,
            "since": datetime(2026, 5, 16, 12, 0, 0, tzinfo=UTC),
        }
    )
    state_path = supervisor_state_path(queue_dir, settings.supervisor.state_file)
    supervisor_write_atomic(snap, state_path)
    result = check_supervisor_state(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "idle" in result.detail


def test_check_supervisor_state_corrupt(settings: Settings, queue_dir: Path) -> None:
    state_path = supervisor_state_path(queue_dir, settings.supervisor.state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("not json", encoding="utf-8")
    result = check_supervisor_state(settings, queue_dir)
    assert result.status == CheckStatus.FAIL


# ---------------------------------------------------------------------------
# check_skills_installed
# ---------------------------------------------------------------------------


@pytest.fixture
def skills_home(tmp_path: Path) -> Iterator[Path]:
    """An empty ``~/.claude/skills/`` in a HOME of this test's own."""
    home = tmp_path / "homedir"
    (home / ".claude" / "skills").mkdir(parents=True)
    with patch.object(Path, "home", return_value=home), patch.dict(os.environ, {"HOME": str(home)}):
        yield home / ".claude" / "skills"


def test_check_skills_installed_all_present(settings: Settings, skills_home: Path) -> None:
    for i, name in enumerate(SKILL_NAMES):
        make(SkillState.SYMLINKED if i % 2 else SkillState.COPIED, skills_home / name)
    result = check_skills_installed(settings)
    assert result.status == CheckStatus.PASS
    assert result.detail == f"all {len(SKILL_NAMES)} task-runner skills present at {skills_home}"
    assert result.remediation == ""


def test_check_skills_installed_some_missing(settings: Settings, skills_home: Path) -> None:
    """Pointing at an empty skills dir → WARN, naming the command that installs them."""
    result = check_skills_installed(settings)
    assert result.status == CheckStatus.WARN
    assert result.detail == f"{len(SKILL_NAMES)} of {len(SKILL_NAMES)} skills missing or broken"
    assert result.remediation == (
        f"Run `claude-task-runner install-skills --yes`.\nMissing: {', '.join(SKILL_NAMES)}"
    )


def test_check_skills_installed_checks_each_accounts_directory(
    tmp_path: Path, skills_home: Path
) -> None:
    """A worker reads the skills of its own account's config directory: an account
    on another one is checked there, and each problem names its directory."""
    other = tmp_path / "claude_personal"
    path = tmp_path / "claude_runner.toml"
    path.write_text(f'[[accounts]]\nname = "personal"\nconfig_dir = "{other}"\n')
    multi = load_settings(path)
    for name in SKILL_NAMES:
        make(SkillState.COPIED, skills_home / name)
    result = check_skills_installed(multi)
    assert result.status == CheckStatus.WARN
    assert result.detail == f"{len(SKILL_NAMES)} of {2 * len(SKILL_NAMES)} skills missing or broken"
    assert result.remediation == (
        "Run `claude-task-runner install-skills --yes`.\n"
        "It reads the accounts from the queue in the current directory; from elsewhere, "
        "add --queue DIR.\n"
        "Missing: " + ", ".join(f"{other / 'skills'}: {n}" for n in SKILL_NAMES)
    )
    (other / "skills").mkdir(parents=True)
    for name in SKILL_NAMES:
        make(SkillState.SYMLINKED, other / "skills" / name)
    result = check_skills_installed(multi)
    assert result.status == CheckStatus.PASS
    assert result.detail == (
        f"all {len(SKILL_NAMES)} task-runner skills present at {skills_home}, {other / 'skills'}"
    )


def test_check_skills_installed_an_account_directory_that_cannot_be_worked_out(
    tmp_path: Path, skills_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.config import linux_user as linux_user_mod

    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
    path = tmp_path / "claude_runner.toml"
    path.write_text(
        '[usage]\nsource = "api"\n\n'
        '[[accounts]]\nname = "ghost"\nconfig_dir = ""\nlinux_user = "no-such-user-zz9"\n'
    )
    result = check_skills_installed(load_settings(path))
    assert result.status == CheckStatus.WARN
    assert result.detail.startswith("cannot work out where the skills belong: account ghost: ")
    assert (
        result.remediation == "Fix the account's config_dir or linux_user, then re-run the doctor."
    )


def test_check_skills_installed_reports_broken_skills(
    settings: Settings, skills_home: Path
) -> None:
    """A symlink to nothing and an entry without a SKILL.md are broken, not
    installed. Only --overwrite replaces the second."""
    dangling, incomplete, missing, *installed = SKILL_NAMES
    make(SkillState.DANGLING, skills_home / dangling)
    make(SkillState.INCOMPLETE, skills_home / incomplete)
    for name in installed:
        make(SkillState.SYMLINKED, skills_home / name)
    result = check_skills_installed(settings)
    assert result.status == CheckStatus.WARN
    assert result.detail == f"3 of {len(SKILL_NAMES)} skills missing or broken"
    assert result.remediation == (
        "Run `claude-task-runner install-skills --yes --overwrite`.\n"
        f"Missing: {missing}\n"
        f"Broken symlink: {dangling}\n"
        f"No SKILL.md: {incomplete}"
    )


def test_check_skills_installed_a_broken_symlink_needs_no_overwrite(
    settings: Settings, skills_home: Path
) -> None:
    make(SkillState.DANGLING, skills_home / SKILL_NAMES[0])
    for name in SKILL_NAMES[1:]:
        make(SkillState.COPIED, skills_home / name)
    result = check_skills_installed(settings)
    assert result.status == CheckStatus.WARN
    assert result.remediation == (
        f"Run `claude-task-runner install-skills --yes`.\nBroken symlink: {SKILL_NAMES[0]}"
    )


@pytest.mark.parametrize("state", [SkillState.MISSING, SkillState.DANGLING, SkillState.INCOMPLETE])
def test_check_skills_installed_remediation_repairs_it(
    settings: Settings, skills_home: Path, state: SkillState
) -> None:
    """Running the command the remediation names makes the check pass. For
    a broken symlink it used to change nothing: install-skills skipped the
    symlink as already present."""
    make(state, skills_home / SKILL_NAMES[0])
    for name in SKILL_NAMES[1:]:
        make(SkillState.SYMLINKED, skills_home / name)
    before = check_skills_installed(settings)
    assert before.status == CheckStatus.WARN
    command = before.remediation.splitlines()[0].split("`")[1].split()
    assert command[:2] == ["claude-task-runner", "install-skills"]
    result = CliRunner().invoke(install_skills_app, command[2:])
    assert result.exit_code == 0, result.stdout
    assert check_skills_installed(settings).status == CheckStatus.PASS


def test_check_skills_installed_unreadable_claude_dir(
    settings: Settings, skills_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable ``~/.claude`` is a WARN that names the error. On Python
    3.11 to 3.13 the check used to raise PermissionError, which crashed the
    whole doctor run."""
    unsearchable(monkeypatch, skills_home.parent)
    result = check_skills_installed(settings)
    assert result.status == CheckStatus.WARN
    assert result.detail == f"could not check {len(SKILL_NAMES)} of {len(SKILL_NAMES)} skills"
    assert result.remediation == "\n".join(
        [
            "Could not check these; fix the error, then re-run the doctor:",
            *(
                f"  {name}: [Errno {errno.EACCES}] Permission denied: '{skills_home / name}'"
                for name in SKILL_NAMES
            ),
        ]
    )


def test_check_skills_installed_reports_broken_and_unchecked_together(
    settings: Settings, skills_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make(SkillState.DANGLING, skills_home / SKILL_NAMES[0])
    for name in SKILL_NAMES[1:]:
        make(SkillState.COPIED, skills_home / name)
    unsearchable(monkeypatch, skills_home / SKILL_NAMES[1])
    result = check_skills_installed(settings)
    assert result.status == CheckStatus.WARN
    total = len(SKILL_NAMES)
    assert result.detail == (
        f"1 of {total} skills missing or broken; could not check 1 of {total} skills"
    )
    assert result.remediation == (
        "Run `claude-task-runner install-skills --yes`.\n"
        f"Broken symlink: {SKILL_NAMES[0]}\n"
        "Could not check these; fix the error, then re-run the doctor:\n"
        f"  {SKILL_NAMES[1]}: [Errno {errno.EACCES}] Permission denied: "
        f"'{skills_home / SKILL_NAMES[1] / 'SKILL.md'}'"
    )


# ---------------------------------------------------------------------------
# check_watchdog_installed
# ---------------------------------------------------------------------------


def _systemd_unit(
    tmp_path: Path, settings: Settings, queue_dir: Path, *, exe: Path | None = None
) -> tuple[Path, Path]:
    """A unit as ``install`` writes it for ``queue_dir`` and ``settings``,
    starting an executable stand-in for ``claude-task-runner``."""
    if exe is None:
        exe = tmp_path / "bin" / "claude-task-runner"
        exe.parent.mkdir(exist_ok=True)
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
    unit = tmp_path / "claude-task-runner.service"
    unit.write_text(
        systemd_mod.build_unit_text(
            supervisor_command=f"{exe} supervisor start --queue {queue_dir}",
            queue_dir=queue_dir,
            watchdog=settings.watchdog,
            task_caps=settings.task_caps,
            adopt_workers=settings.supervisor.adopt_workers,
        ),
        encoding="utf-8",
    )
    return unit, exe


def _systemd_check(settings: Settings, queue_dir: Path, unit: Path) -> CheckResult:
    with patch(
        "claude_task_runner.doctor.checks.systemd_mod.systemd_unit_path",
        return_value=unit,
    ):
        return check_watchdog_installed(settings, queue_dir)


def test_check_watchdog_systemd_unit_that_matches(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    unit, _exe = _systemd_unit(tmp_path, settings, queue_dir)
    result = _systemd_check(settings, queue_dir, unit)
    assert (result.status, result.detail) == (
        CheckStatus.PASS,
        f"systemd unit runs this queue's supervisor and matches its settings ({unit})",
    )


def test_check_watchdog_systemd_unit_from_older_settings(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    """A [watchdog] or [task_caps] change since the install is named."""
    older = settings.model_copy(
        update={"watchdog": settings.watchdog.model_copy(update={"restart_cooldown_s": 90.0})}
    )
    unit, _exe = _systemd_unit(tmp_path, older, queue_dir)
    result = _systemd_check(settings, queue_dir, unit)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"systemd unit {unit} differs from what install would write now for this queue's "
        "settings: RestartSec"
    )
    assert result.remediation == (
        f"Re-run `claude-task-runner install --queue {queue_dir.resolve()}`. If doctor read "
        "another claude_runner.toml than the unit's --config, run doctor with that --config."
    )


def test_check_watchdog_systemd_unit_for_another_queue(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    other = tmp_path / "other-q"
    other.mkdir()
    unit, _exe = _systemd_unit(tmp_path, settings, other)
    result = _systemd_check(settings, queue_dir, unit)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"systemd unit {unit} runs the supervisor for {other}, not this queue, so nothing "
        "restarts this queue's supervisor"
    )


def test_check_watchdog_systemd_unit_whose_binary_is_gone(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    """A unit left by a removed install points at a binary that is not there."""
    gone = tmp_path / "old-venv" / "bin" / "claude-task-runner"
    unit, _exe = _systemd_unit(tmp_path, settings, queue_dir, exe=gone)
    result = _systemd_check(settings, queue_dir, unit)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"systemd unit {unit} starts {gone}, which is not an executable file, so the unit "
        "cannot start the supervisor"
    )


def test_check_watchdog_systemd_unit_without_a_command(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    unit = tmp_path / "claude-task-runner.service"
    unit.write_text("[Unit]\n", encoding="utf-8")
    result = _systemd_check(settings, queue_dir, unit)
    assert (result.status, result.detail) == (
        CheckStatus.WARN,
        f"systemd unit {unit} has no ExecStart or no WorkingDirectory",
    )


def test_check_watchdog_systemd_unit_that_cannot_be_read(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    unit = tmp_path / "claude-task-runner.service"
    unit.mkdir()
    result = _systemd_check(settings, queue_dir, unit)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"systemd unit {unit} cannot be read: [Errno 21] Is a directory: '{unit}'"
    )


def test_check_watchdog_none(settings: Settings, tmp_path: Path, queue_dir: Path) -> None:
    """No systemd unit and an empty crontab (legitimate 'no crontab') →
    WARN reporting that no watchdog is installed at all."""
    with (
        patch(
            "claude_task_runner.doctor.checks.systemd_mod.systemd_unit_path",
            return_value=tmp_path / "nonexistent.service",
        ),
        patch(
            "claude_task_runner.cron.install.crontab_l",
            return_value="",  # crontab_l's legitimate "no crontab" signal
        ),
    ):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert "no watchdog" in result.detail
    # The legitimate-empty case must NOT mention a probe failure.
    assert "could not inspect" not in result.detail


def test_check_watchdog_crontab_error_distinguished_from_missing(
    settings: Settings, tmp_path: Path, queue_dir: Path
) -> None:
    """A CrontabError (operational failure reading the crontab) must NOT be
    reported as 'no watchdog detected' (audit finding): the check can't
    tell whether a cron watchdog exists, so it surfaces the probe failure
    distinctly so the operator chases the right problem.
    """
    from claude_task_runner.cron.install import CrontabError

    with (
        patch(
            "claude_task_runner.doctor.checks.systemd_mod.systemd_unit_path",
            return_value=tmp_path / "nonexistent.service",
        ),
        patch(
            "claude_task_runner.cron.install.crontab_l",
            side_effect=CrontabError("'crontab' not found on PATH"),
        ),
    ):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    # Distinguishing detail: an inspection failure, not a clean "not installed".
    assert "could not inspect crontab" in result.detail
    assert "crontab" in result.detail
    # The misleading flat "no watchdog (systemd or cron) detected" string
    # must NOT be used for an operational failure.
    assert result.detail != "no watchdog (systemd or cron) detected"
    assert result.remediation != ""


CRONTAB_WITH_BLOCK = "# BEGIN claude_task_runner\n* * * * * /bin/true\n# END claude_task_runner\n"
"""A crontab holding the managed block. The markers use underscores per
BEGIN_MARKER / END_MARKER in cron/install.py."""


@pytest.fixture
def watchdog_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated ``~`` so the cron checks read a test registry, never the real one."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@contextmanager
def _watchdog_probes(unit_path: Path, crontab: str = CRONTAB_WITH_BLOCK) -> Iterator[None]:
    """Point the systemd probe at ``unit_path`` and make ``crontab -l`` print ``crontab``."""
    with (
        patch(
            "claude_task_runner.doctor.checks.systemd_mod.systemd_unit_path",
            return_value=unit_path,
        ),
        patch("claude_task_runner.cron.install.crontab_l", return_value=crontab),
    ):
        yield


def test_check_watchdog_cron_present_and_queue_registered(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """systemd absent; cron has the managed block and lists this queue → PASS (cron)."""
    register_queue(queue_dir)
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert result.detail == "cron watchdog detected; this queue is registered"


def test_check_watchdog_cron_present_but_queue_unregistered(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """Regression: a cron block with an empty registry used to PASS.

    Before ``install`` registered its queue, every cron install looked
    like this, and no tick ever restarted the supervisor."""
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    queue = queue_dir.resolve()
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"cron watchdog detected, but {queues_registry_path()} does not list this queue, "
        "so no tick restarts its supervisor"
    )
    assert result.remediation == (
        f"Run `claude-task-runner watchdog register --queue {queue}`, "
        f"or re-run `claude-task-runner install --queue {queue}`."
    )


def _manage_this_queue_instead(queue: Path) -> str:
    return (
        f"To manage this queue instead, run `claude-task-runner watchdog register --queue "
        f"{queue}`, or re-run `claude-task-runner install --queue {queue}`."
    )


def _manages_another(managed: Path) -> str:
    return f"it manages {managed}, not this queue, so no tick restarts this queue's supervisor"


def _write_older_registry(queues: list[Path]) -> None:
    """Write ``queues.json`` listing several queues, as an older version could."""
    registry = queues_registry_path()
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"queues": [str(q) for q in queues]}), encoding="utf-8")


def test_check_watchdog_cron_manages_another_queue(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """The watchdog manages one queue, and here it is another one."""
    other = tmp_path / "other-queue"
    other.mkdir()
    register_queue(other)
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert result.detail == "cron watchdog detected, but " + _manages_another(other.resolve())
    assert result.remediation == _manage_this_queue_instead(queue_dir.resolve())


def test_check_watchdog_cron_corrupt_registry_reported_without_side_effects(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """A corrupt registry is reported as unreadable, not as "not registered".

    doctor reads it with the strict reader: the file stays as it was and
    no ``queues.json.broken`` copy appears, unlike a watchdog tick."""
    registry = queues_registry_path()
    registry.parent.mkdir(parents=True)
    registry.write_text("{not json", encoding="utf-8")
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert result.detail.startswith(
        f"cron watchdog detected, but its queue registry is unreadable: "
        f"corrupt queues registry at {registry}"
    )
    assert result.remediation == (
        f"Fix or remove {registry}, then run "
        f"`claude-task-runner watchdog register --queue {queue_dir.resolve()}`."
    )
    assert registry.read_text(encoding="utf-8") == "{not json"
    assert sorted(p.name for p in registry.parent.iterdir()) == ["queues.json"]


def test_check_watchdog_systemd_unit_skips_the_cron_registry(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """systemd restarts its own unit, so the cron registry is not consulted."""
    fake_unit, _exe = _systemd_unit(tmp_path, settings, queue_dir)
    registry = queues_registry_path()
    registry.parent.mkdir(parents=True)
    registry.write_text("{not json", encoding="utf-8")
    with _watchdog_probes(fake_unit):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.PASS


UNREGISTER_HEADER = "Register a queue that moved at its new path. Drop one that is gone for good:"


def test_check_watchdog_cron_managed_queue_was_deleted(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """A queue deleted after it was registered stays registered, and every tick skips it."""
    gone = tmp_path / "gone"
    gone.mkdir()
    register_queue(gone)
    gone.rmdir()
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"cron watchdog detected, but {_manages_another(gone.resolve())}; and registered "
        f"queue {gone.resolve()} is not an existing directory, so every tick skips it"
    )
    assert result.remediation.splitlines() == [
        _manage_this_queue_instead(queue_dir.resolve()),
        UNREGISTER_HEADER,
        f"  claude-task-runner watchdog unregister --queue {gone.resolve()}",
    ]


def test_check_watchdog_cron_older_list_ending_with_this_queue(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """The tick manages this queue and ignores the rest, even a gone one."""
    other, gone = tmp_path / "other", tmp_path / "gone"
    other.mkdir()
    _write_older_registry([other, gone, other, queue_dir.resolve()])
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"cron watchdog detected, but {queues_registry_path()} lists 3 queues; one supervisor "
        f"runs per user, so it manages only the last and ignores {other}, {gone}"
    )
    assert result.remediation == (
        "To register just one, run `claude-task-runner watchdog register --queue <queue>`."
    )


def test_check_watchdog_cron_older_list_ending_with_a_missing_queue(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """Every problem is reported, the one about this queue first."""
    queue = queue_dir.resolve()
    gone = tmp_path / "gone"
    now_a_file = tmp_path / "now-a-file"
    now_a_file.write_text("", encoding="utf-8")
    _write_older_registry([queue, gone, now_a_file])
    with _watchdog_probes(tmp_path / "nonexistent.service"):
        result = check_watchdog_installed(settings, queue_dir)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"cron watchdog detected, but {_manages_another(now_a_file)}; and "
        f"{queues_registry_path()} lists 3 queues; one supervisor runs per user, so it "
        f"manages only the last and ignores {queue}, {gone}; and registered queue "
        f"{now_a_file} is not an existing directory, so every tick skips it"
    )
    assert result.remediation.splitlines() == [
        _manage_this_queue_instead(queue),
        "To register just one, run `claude-task-runner watchdog register --queue <queue>`.",
        UNREGISTER_HEADER,
        f"  claude-task-runner watchdog unregister --queue {now_a_file}",
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root is not denied by directory permissions")
def test_check_watchdog_cron_queue_behind_an_unsearchable_directory(
    settings: Settings, tmp_path: Path, queue_dir: Path, watchdog_home: Path
) -> None:
    """Path.is_dir raises PermissionError here on Python 3.12 and 3.13; doctor must not."""
    locked = tmp_path / "locked"
    hidden = locked / "q"
    hidden.mkdir(parents=True)
    register_queue(hidden)
    locked.chmod(0o000)
    try:
        with _watchdog_probes(tmp_path / "nonexistent.service"):
            result = check_watchdog_installed(settings, queue_dir)
    finally:
        locked.chmod(0o700)
    assert result.status == CheckStatus.WARN
    assert result.detail == (
        f"cron watchdog detected, but {_manages_another(hidden.resolve())}; and registered "
        f"queue {hidden.resolve()} is not an existing directory, so every tick skips it"
    )


# ---------------------------------------------------------------------------
# all_checks
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_install() -> Iterator[None]:
    """The installed entry-point metadata lists the built-in backends, as a fresh
    install's does (an editable install from before the entry points were declared
    lacks them, and the doctor then adds a ``backends`` warning)."""
    with patch("claude_task_runner.backends.registry.stale_builtins", return_value=[]):
        yield


def test_all_checks_returns_runnable_callables(settings: Settings, queue_dir: Path) -> None:
    checks = list(all_checks(settings, queue_dir))
    # 15 checks as of multi-account PR1 (added accounts, legacy,
    # account_policies, sudo, perms); +1 for legacy_runner_dir.
    assert len(checks) >= 16
    # Each is callable and produces a CheckResult.
    names: set[str] = set()
    for fn in checks:
        result = fn()
        assert hasattr(result, "status")
        assert hasattr(result, "name")
        names.add(result.name)
    # The legacy-runner-dir surface (ADR-0007) is wired into the battery.
    assert "legacy_runner_dir" in names


_QUEUE_CHECKS = [
    "legacy_runner_dir",
    "task_yamls",
    "task_paths",
    "working_dir_template",
    "state_yamls",
    "orphaned_sessions",
    "supervisor_state",
]
"""The checks that read the queue's files, in battery order."""


@pytest.mark.usefixtures("fresh_install")
def test_all_checks_missing_queue_leaves_out_the_queue_checks(
    settings: Settings, tmp_path: Path, watchdog_home: Path
) -> None:
    """queue_layout FAILs, the rest still run, and nothing is created.

    The queue checks used to run anyway: ``task_yamls`` created
    ``<queue>/todo/`` and ``state_yamls`` created
    ``<queue>/.claude_task_runner/``, so a second ``doctor`` passed
    ``queue_layout`` on a queue that had never existed."""
    gone = tmp_path / "gone"
    results = [fn() for fn in all_checks(settings, gone / "q")]
    assert [r.name for r in results] == [
        "claude_binary",
        "effort_levels_cli",
        "accounts",
        "data_rules",
        "legacy_claude_config_dir",
        "account_policies",
        "dispatch_pct_legacy",
        "account_sudo",
        "usage_capture_accounts",
        "queue_perms_multi_user",
        "global_lock",
        "queue_layout",
        "skills_installed",
        "watchdog_installed",
    ]
    assert results[11].status is CheckStatus.FAIL
    assert not gone.exists()


@pytest.mark.usefixtures("fresh_install")
def test_all_checks_existing_queue_runs_the_queue_checks(
    settings: Settings, queue_dir: Path, tmp_path: Path, watchdog_home: Path
) -> None:
    """The contrast to the test above: the same battery plus the queue checks."""
    present = [fn().name for fn in all_checks(settings, queue_dir)]
    missing = [fn().name for fn in all_checks(settings, tmp_path / "gone")]
    assert present[12:19] == _QUEUE_CHECKS
    assert [name for name in present if name not in _QUEUE_CHECKS] == missing


def test_all_checks_can_disable_paths_check(settings: Settings, queue_dir: Path) -> None:
    """The check_paths=False param toggles the task_paths check off."""
    checks_off = list(all_checks(settings, queue_dir, check_paths=False))
    results_off = [fn() for fn in checks_off]
    task_paths_result = next(r for r in results_off if r.name == "task_paths")
    assert "skipped" in task_paths_result.detail


def test_all_checks_api_usage_off_by_default(settings: Settings, queue_dir: Path) -> None:
    """The API usage probe is opt-in so doctor doesn't spend tokens unprompted."""
    checks = list(all_checks(settings, queue_dir))
    results = [fn() for fn in checks]
    assert not any(r.name == "api_usage_source" for r in results)


def test_all_checks_api_usage_on_when_enabled(
    settings: Settings,
    queue_dir: Path,
    tmp_path: Path,
) -> None:
    """--check-api-usage adds the probe; with a missing creds file it
    surfaces as FAIL with a remediation pointing at `claude /login`."""
    from claude_task_runner.config.schema import AccountSettings

    s = settings.model_copy(
        update={
            "accounts": [AccountSettings(name="probe", config_dir=str(tmp_path / "nope"))],
        }
    )
    checks = list(all_checks(s, queue_dir, check_api_usage=True))
    results = [fn() for fn in checks]
    api_result = next(r for r in results if r.name == "api_usage_source")
    assert api_result.status == CheckStatus.FAIL
    assert "claude /login" in api_result.remediation


def test_check_api_usage_source_reports_a_missing_5h_window_as_not_reported(
    settings: Settings,
) -> None:
    """An account the API gives no 5-hour window (ADR-0038) passes, with its
    5h shown as "not reported" and no 5h reset."""
    from claude_task_runner.doctor.checks import check_api_usage_source
    from claude_task_runner.usage.models import UsageReading, WindowReading

    captured = datetime(2026, 10, 31, 1, 10, tzinfo=UTC)
    readings = [
        UsageReading(
            captured_at=captured,
            five_hour=None,
            seven_day=WindowReading(
                utilization_pct=12,
                resets_at_raw="1794394800",
                resets_at=datetime(2026, 11, 11, 11, 0, tzinfo=UTC),
            ),
        ),
        UsageReading(
            captured_at=captured,
            five_hour=WindowReading(
                utilization_pct=11,
                resets_at_raw="1793908800",
                resets_at=datetime(2026, 11, 5, 20, 0, tzinfo=UTC),
            ),
            seven_day=WindowReading(
                utilization_pct=61,
                resets_at_raw="1794193200",
                resets_at=datetime(2026, 11, 9, 3, 0, tzinfo=UTC),
            ),
        ),
    ]
    s = settings.model_copy(
        update={
            "accounts": [
                AccountSettings(name="personal", config_dir=""),
                AccountSettings(name="work", config_dir=""),
            ]
        }
    )
    with patch("claude_task_runner.usage.api_source.ApiUsageSource.read", side_effect=readings):
        result = check_api_usage_source(s)
    assert result.status is CheckStatus.PASS
    assert result.detail == (
        "API readings: personal: 5h=not reported weekly=12% "
        "(weekly resets 2026-11-11 11:00:00+00:00); "
        "work: 5h=11% weekly=61% "
        "(5h resets 2026-11-05 20:00:00+00:00, weekly resets 2026-11-09 03:00:00+00:00)"
    )


# ---------------------------------------------------------------------------
# check_working_dir_template — ADR-0023.
# ---------------------------------------------------------------------------


def _with_hook_and_template(settings: Settings, *, hook: str, template: str) -> Settings:
    """Helper: set [hooks].pre_dispatch_command and [queue].working_dir_template
    on a copied Settings without disturbing other sections."""
    return settings.model_copy(
        update={
            "hooks": settings.hooks.model_copy(update={"pre_dispatch_command": hook}),
            "queue": settings.queue.model_copy(update={"working_dir_template": template}),
        }
    )


def test_check_working_dir_template_no_hook_passes(settings: Settings, queue_dir: Path) -> None:
    """No pre-dispatch hook → check is irrelevant → PASS."""
    from claude_task_runner.doctor.checks import check_working_dir_template

    # Default settings have no hook configured.
    assert settings.hooks.pre_dispatch_command == ""
    result = check_working_dir_template(settings, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "no pre-dispatch hook" in result.detail


def test_check_working_dir_template_set_passes(settings: Settings, queue_dir: Path) -> None:
    """Hook present AND template set → operator has wired it up → PASS."""
    from claude_task_runner.doctor.checks import check_working_dir_template

    s = _with_hook_and_template(
        settings,
        hook="/tmp/hook.sh",
        template="/repo/.wt/{task_id}",
    )
    result = check_working_dir_template(s, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "template set" in result.detail


def test_check_working_dir_template_warns_on_null_with_hook(
    settings: Settings, queue_dir: Path
) -> None:
    """Hook present, no template, and a task in todo/ has working_dir: null
    → WARN, naming the offending task IDs and pointing at backfill."""
    from claude_task_runner.doctor.checks import check_working_dir_template

    # Seed two null-valued tasks and one with working_dir already set.
    write_task_atomic(
        Task.model_validate({"id": "210-null-a", "title": "a", "prompt": "x"}),
        task_path_for(queue_dir, "210-null-a"),
    )
    write_task_atomic(
        Task.model_validate({"id": "211-null-b", "title": "b", "prompt": "x"}),
        task_path_for(queue_dir, "211-null-b"),
    )
    write_task_atomic(
        Task.model_validate(
            {
                "id": "212-set",
                "title": "c",
                "prompt": "x",
                "working_dir": "/already/set",
            }
        ),
        task_path_for(queue_dir, "212-set"),
    )

    s = _with_hook_and_template(
        settings,
        hook="/tmp/hook.sh",
        template="",  # no template configured
    )
    result = check_working_dir_template(s, queue_dir)
    assert result.status == CheckStatus.WARN
    assert "2 pending task" in result.detail
    assert "210-null-a" in result.detail
    assert "211-null-b" in result.detail
    # The presets one MUST NOT be in the warning.
    assert "212-set" not in result.detail
    # ADR-0023: the remediation must print the EXACT copy-pasteable command
    # with the resolved queue dir, so operators don't have to guess the flag.
    assert (
        f"claude-task-runner queue backfill-working-dir --queue {queue_dir}" in result.remediation
    )


def test_check_working_dir_template_no_null_tasks_passes(
    settings: Settings, queue_dir: Path
) -> None:
    """Hook present, no template, but every pending task already has a
    working_dir → nothing to warn about → PASS."""
    from claude_task_runner.doctor.checks import check_working_dir_template

    write_task_atomic(
        Task.model_validate(
            {
                "id": "220-set",
                "title": "x",
                "prompt": "y",
                "working_dir": "/repo/.wt/220-set",
            }
        ),
        task_path_for(queue_dir, "220-set"),
    )
    s = _with_hook_and_template(settings, hook="/tmp/hook.sh", template="")
    result = check_working_dir_template(s, queue_dir)
    assert result.status == CheckStatus.PASS
    assert "no pending tasks with working_dir: null" in result.detail


def test_check_account_sudo_asks_for_every_command_the_supervisor_runs_as_the_user(
    settings: Settings,
) -> None:
    """``sh`` is how the supervisor reads and replaces the user's files: a sudoers rule that
    lists commands and lacks it is found here, naming the command."""
    from types import SimpleNamespace

    s = _set_accounts(
        settings, [AccountSettings(name="work", config_dir="", linux_user="bill-work")]
    )
    asked: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> SimpleNamespace:
        asked.append(cmd[4:])
        refuse = cmd[4:6] == ["sh", "-c"]
        return SimpleNamespace(
            returncode=1 if refuse else 0, stderr="sudo: command not allowed\n" if refuse else ""
        )

    with (
        patch("claude_task_runner.doctor.checks._current_username", return_value="me"),
        patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/sudo"),
        patch("claude_task_runner.as_user.subprocess.run", run),
    ):
        result = check_account_sudo(s)
    assert [argv[0] for argv in asked] == ["/bin/true", "sh"]  # it stops at the first refused
    assert result.status == CheckStatus.FAIL
    assert "sudo -n -u bill-work sh failed (rc=1): sudo: command not allowed" in result.remediation


_REAL_RUN = subprocess.run  # kept before a test patches ``subprocess.run`` with a stand-in


def _sudo_run_in_place(cmd: list[str], **kw: object) -> object:
    """``sudo -n -u <user>`` replaced by running the rest here: the wrapper's own script runs."""
    return _REAL_RUN(
        cmd[4:], input=kw.get("input"), capture_output=True, text=True, check=False, cwd="/"
    )


def test_check_account_sudo_runs_the_secret_hand_off_and_passes_when_it_works(
    settings: Settings,
) -> None:
    """The account's token reaches the worker on its standard input, through the user's ``sh``:
    the probe sends a value that way and asks for it back."""
    s = _set_accounts(
        settings, [AccountSettings(name="work", config_dir="", linux_user="bill-work")]
    )
    with (
        patch("claude_task_runner.doctor.checks._current_username", return_value="me"),
        patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/sudo"),
        patch("claude_task_runner.as_user.subprocess.run", _sudo_run_in_place),
    ):
        result = check_account_sudo(s)
    assert result.status == CheckStatus.PASS, result.remediation


def test_check_account_sudo_names_the_secret_hand_off_when_it_does_not_arrive(
    settings: Settings,
) -> None:
    from types import SimpleNamespace

    s = _set_accounts(
        settings, [AccountSettings(name="work", config_dir="", linux_user="bill-work")]
    )

    def run(cmd: list[str], **kw: object) -> object:
        if kw.get("input") is not None:  # the hand-off: the value never arrives
            return SimpleNamespace(returncode=1, stderr="")
        return _sudo_run_in_place(cmd, **kw)

    with (
        patch("claude_task_runner.doctor.checks._current_username", return_value="me"),
        patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/sudo"),
        patch("claude_task_runner.as_user.subprocess.run", run),
    ):
        result = check_account_sudo(s)
    assert result.status == CheckStatus.FAIL
    assert "sudo -n -u bill-work the secret hand-off failed (rc=1)" in result.remediation


def test_check_account_sudo_asks_for_kill_too_and_names_it_when_refused(
    settings: Settings,
) -> None:
    """A worker is stopped as its user with ``kill``: a rule that lacks it turns every cap kill
    into a task that could not be stopped, which is found here instead."""
    from types import SimpleNamespace

    s = _set_accounts(
        settings, [AccountSettings(name="work", config_dir="", linux_user="bill-work")]
    )
    asked: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> object:
        asked.append(cmd[4:])
        if cmd[4] == "kill":
            return SimpleNamespace(returncode=1, stderr="sudo: a terminal is required\n")
        return _sudo_run_in_place(cmd, **kw)

    with (
        patch("claude_task_runner.doctor.checks._current_username", return_value="me"),
        patch("claude_task_runner.doctor.checks.shutil.which", return_value="/usr/bin/sudo"),
        patch("claude_task_runner.as_user.subprocess.run", run),
    ):
        result = check_account_sudo(s)
    assert [argv[0] for argv in asked] == ["/bin/true", "sh", "sh", "kill"]
    assert asked[-1] == ["kill", "-l"]
    assert result.status == CheckStatus.FAIL
    assert "sudo -n -u bill-work kill failed (rc=1): sudo: a terminal is required" in (
        result.remediation
    )


class TestAnIsolatedUsersAccountIsNotAskedForTheQueueGroup:
    """An ``agy`` worker runs as a user kept apart from the operator and must not be given the
    queue directory: the check that asks every ``linux_user`` to share it leaves it out, and
    never tells the operator to put it in the queue's group or to ``chmod -R g+rwX`` the queue."""

    @staticmethod
    def _settings(base: Settings, *accounts: AccountSettings) -> Settings:
        return base.model_copy(
            update={"accounts": list(accounts), "backends": {"agy": {"enabled": True}}}
        )

    def test_an_agy_account_is_left_out_and_a_claude_account_of_the_same_user_is_not(
        self, settings: Settings, queue_dir: Path
    ) -> None:
        agy = AccountSettings(
            name="work.3p", backend="agy", pool="3p", config_dir="", linux_user="agy-worker"
        )
        claude = AccountSettings(name="shared", config_dir="", linux_user="agy-worker")
        left_out = check_queue_perms_for_linux_users(self._settings(settings, agy), queue_dir)
        assert left_out.status == CheckStatus.PASS
        assert "skipped" in left_out.detail
        assert "chmod -R g+rwX" not in left_out.remediation
        asked = check_queue_perms_for_linux_users(self._settings(settings, agy, claude), queue_dir)
        assert asked.status == CheckStatus.FAIL  # the claude account is still checked
        assert "agy-worker" in asked.remediation

    def test_the_queue_directory_is_never_offered_to_it(
        self, settings: Settings, queue_dir: Path
    ) -> None:
        agy = AccountSettings(
            name="work.3p", backend="agy", pool="3p", config_dir="", linux_user="agy-worker"
        )
        got = check_queue_perms_for_linux_users(self._settings(settings, agy), queue_dir)
        assert "usermod" not in got.remediation
        assert "g+rwX" not in got.remediation
