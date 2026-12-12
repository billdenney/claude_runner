"""An account of another backend is not a Claude config directory (ADR-0045).

Its ``config_dir`` is its worker's home, which the supervisor may not be able to enter, and
which holds no ``.credentials.json`` or skills of Claude Code's. So the commands and checks
that read a Claude account's directory (install-skills, the doctor's ``accounts`` and API
checks, the ``usage`` group) leave it out.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.backends import registry
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.backends.registry import GROUP
from claude_task_runner.cli import app
from claude_task_runner.cli.install_skills_cmd import skills_dirs
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.doctor.checks import (
    CheckStatus,
    check_accounts,
    check_api_usage_source,
)

from ._fake_backend import RecordingBackend, fake_entry_point


@pytest.fixture(autouse=True)
def recording_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [
        fake_entry_point("claude", ClaudeBackend, dist="claude-task-runner"),
        fake_entry_point("recording", RecordingBackend, dist="rec-dist"),
    ]
    monkeypatch.setattr(
        registry,
        "metadata",
        SimpleNamespace(entry_points=lambda *, group: list(entries) if group == GROUP else []),
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


def _settings(tmp_path: Path) -> Settings:
    """A claude account and a ``recording`` account whose home is not there."""
    (tmp_path / "claude-dir").mkdir(exist_ok=True)
    data = load_defaults()
    data["accounts"] = [
        {"name": "mine", "config_dir": str(tmp_path / "claude-dir")},
        {"name": "theirs", "backend": "recording", "config_dir": str(tmp_path / "worker-home")},
    ]
    data["backends"] = {"recording": {"enabled": True}}
    return Settings.model_validate(data)


class TestInstallSkills:
    def test_the_other_backends_home_gets_no_skills_directory(
        self, tmp_path: Path, home: Path
    ) -> None:
        got = skills_dirs(_settings(tmp_path))
        assert [label for label, _ in got] == ["default", "account mine"]
        assert all("worker-home" not in str(path) for _, path in got)


class TestTheDoctor:
    def test_the_accounts_check_does_not_look_in_the_other_backends_home(
        self, tmp_path: Path
    ) -> None:
        got = check_accounts(_settings(tmp_path))
        assert got.status is CheckStatus.WARN  # the claude account has no login yet
        assert "theirs" not in got.remediation
        assert "worker-home" not in got.remediation

    def test_a_claude_account_whose_directory_is_missing_still_fails(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        gone = settings.accounts[0].model_copy(update={"config_dir": str(tmp_path / "gone")})
        got = check_accounts(settings.model_copy(update={"accounts": [gone]}))
        assert got.status is CheckStatus.FAIL

    def test_the_api_check_probes_the_claude_account_only(self, tmp_path: Path) -> None:
        seen: list[str] = []

        class Fake:
            def __init__(self, clock: object, **kwargs: Any) -> None:
                seen.append(kwargs["config_dir"])

            def read(self) -> Any:
                from claude_task_runner.usage.drift import UsageApiAuthExpired

                raise UsageApiAuthExpired("no login")

        with patch("claude_task_runner.usage.api_source.ApiUsageSource", Fake):
            check_api_usage_source(_settings(tmp_path))
        assert seen == [str(tmp_path / "claude-dir")]


class TestTheUsageCommands:
    @pytest.fixture
    def config(self, tmp_path: Path) -> Path:
        path = tmp_path / "claude_runner.toml"
        path.write_text(
            "[backends.recording]\nenabled = true\n\n"
            f'[[accounts]]\nname = "mine"\nconfig_dir = "{tmp_path / "claude-dir"}"\n\n'
            f'[[accounts]]\nname = "theirs"\nbackend = "recording"\n'
            f'config_dir = "{tmp_path / "worker-home"}"\n',
            encoding="utf-8",
        )
        (tmp_path / "claude-dir").mkdir()
        return path

    @pytest.mark.parametrize("subcommand", [["render"], ["json"], ["whoami", "--quick"]])
    def test_naming_the_other_backends_account_is_refused(
        self, config: Path, subcommand: list[str]
    ) -> None:
        with patch("pexpect.spawn", side_effect=AssertionError("claude was started")):
            result = CliRunner().invoke(
                app, ["usage", "--config", str(config), "--account", "theirs", *subcommand]
            )
        assert result.exit_code == 2, result.output
        text = " ".join(result.output.replace("│", " ").split())
        assert "account 'theirs' uses the 'recording' backend" in text
        assert "claude accounts only" in text

    def test_refresh_naming_it_is_a_usage_error_not_a_success(self, config: Path) -> None:
        with patch(
            "claude_task_runner.usage.oauth_refresh.refresh_all_accounts",
            side_effect=AssertionError("refreshed"),
        ):
            result = CliRunner().invoke(
                app, ["usage", "--config", str(config), "--account", "theirs", "refresh"]
            )
        assert result.exit_code == 2, result.output
        text = " ".join(result.output.replace("│", " ").split())
        assert "account 'theirs' uses the 'recording' backend" in text
        assert "claude accounts only" in text

    def test_refresh_naming_a_claude_account_refreshes_that_one(self, config: Path) -> None:
        seen: list[list[str]] = []

        def fake_refresh(*, accounts: list[Any], **_: object) -> list[object]:
            seen.append([a.name for a in accounts])
            return []

        with patch("claude_task_runner.usage.oauth_refresh.refresh_all_accounts", fake_refresh):
            result = CliRunner().invoke(
                app, ["usage", "--config", str(config), "--account", "mine", "refresh"]
            )
        assert result.exit_code == 0, result.output
        assert seen == [["mine"]]

    def test_refresh_leaves_it_out(self, config: Path) -> None:
        seen: list[list[str]] = []

        def fake_refresh(*, accounts: list[Any], **_: object) -> list[object]:
            seen.append([a.name for a in accounts])
            return []

        with patch("claude_task_runner.usage.oauth_refresh.refresh_all_accounts", fake_refresh):
            result = CliRunner().invoke(app, ["usage", "--config", str(config), "refresh"])
        assert result.exit_code == 0, result.output
        assert seen == [["mine"]]

    def test_refresh_with_nothing_to_refresh_says_so(self, tmp_path: Path) -> None:
        path = tmp_path / "claude_runner.toml"
        path.write_text(
            '[backends.recording]\nenabled = true\n\n[[accounts]]\nname = "theirs"\n'
            'backend = "recording"\nconfig_dir = ""\n',
            encoding="utf-8",
        )
        with patch(
            "claude_task_runner.usage.oauth_refresh.refresh_all_accounts",
            side_effect=AssertionError("refreshed"),
        ):
            result = CliRunner().invoke(app, ["usage", "--config", str(path), "refresh"])
        assert result.exit_code == 0, result.output
        assert "no claude account to refresh" in result.output


class TestThePolicyFileIsWhereTheBackendSays:
    """``runner-account.toml`` comes from ``Backend.policy_dir``, not always from ``config_dir``."""

    def test_claude_reads_it_from_the_config_dir(self, tmp_path: Path) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        (tmp_path / "claude-dir").mkdir(exist_ok=True)
        (tmp_path / "claude-dir" / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 4\n", encoding="utf-8"
        )
        got = {a.name: a for a in resolve_accounts(_settings(tmp_path)).accounts}
        assert got["mine"].policy.concurrency.max_concurrency == 4

    def test_another_backend_reads_it_from_the_directory_it_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config.loader import account_policy_dir, resolve_accounts

        elsewhere = tmp_path / "operator-owned"
        elsewhere.mkdir()
        (elsewhere / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 7\n", encoding="utf-8"
        )
        # The worker's home (config_dir) has a file too, which is not the one read.
        home = tmp_path / "worker-home"
        home.mkdir()
        (home / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 2\n", encoding="utf-8"
        )
        monkeypatch.setattr(
            RecordingBackend, "policy_dir", lambda self, account, settings: str(elsewhere)
        )
        settings = _settings(tmp_path)
        assert account_policy_dir(settings, "theirs") == str(elsewhere)
        got = {a.name: a for a in resolve_accounts(settings).accounts}
        assert got["theirs"].policy.concurrency.max_concurrency == 7

    def test_a_home_the_supervisor_cannot_enter_is_not_a_broken_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        monkeypatch.setattr(RecordingBackend, "policy_dir", lambda self, account, settings: "")
        got = resolve_accounts(_settings(tmp_path))
        assert got.broken == ()
        assert {a.name for a in got.accounts} == {"mine", "theirs"}


class TestTheDoctorReadsThePolicyWhereTheBackendKeepsIt:
    """``check_account_policies`` and ``check_dispatch_pct_legacy`` look at the file the loader
    reads: the directory the account's backend names, not its ``config_dir``."""

    @staticmethod
    def _keep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Path:
        elsewhere = tmp_path / "operator-owned"
        elsewhere.mkdir()
        (elsewhere / "runner-account.toml").write_text(text, encoding="utf-8")
        # The worker's home holds a file of its own, which is not the one read.
        (tmp_path / "worker-home").mkdir()
        (tmp_path / "worker-home" / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 2\n[throttle]\nold = 1\n", encoding="utf-8"
        )
        monkeypatch.setattr(
            RecordingBackend, "policy_dir", lambda self, account, settings: str(elsewhere)
        )
        return elsewhere / "runner-account.toml"

    def test_the_policies_check_shows_the_file_it_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.doctor.checks import check_account_policies

        self._keep(tmp_path, monkeypatch, "[concurrency]\nmax_concurrency = 7\n")
        got = check_account_policies(_settings(tmp_path))
        assert got.status.value == "pass", got
        assert "theirs: max_concurrency=7" in got.detail
        assert "max_concurrency=2" not in got.detail

    def test_the_legacy_throttle_check_scans_the_same_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.doctor.checks import check_dispatch_pct_legacy

        path = self._keep(tmp_path, monkeypatch, "[throttle]\nold = 1\n")
        got = check_dispatch_pct_legacy(_settings(tmp_path), tmp_path / "q")
        assert got.status.value in {"warn", "fail"}, got
        assert str(path) in got.detail + got.remediation
        assert str(tmp_path / "worker-home") not in got.detail + got.remediation
