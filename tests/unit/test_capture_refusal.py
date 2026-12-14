"""The TTY usage capture is never used for an account that runs as another Linux user.

The capture starts ``claude`` as the supervisor, with the supervisor's own login. For an
account with a ``linux_user`` that is not the supervisor it would report the supervisor's
usage under that account's name (an empty ``config_dir``), or prepare and read the other
user's directory as the supervisor (a set one). So it is refused wherever it can be
asked for: when the settings load, in the doctor, when a source is built, in ``capture()``
itself and in every ``usage`` subcommand that captures. The API source, which reads that
user's own token, is the way out.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.cli import app
from claude_task_runner.cli.supervisor_cmd import _build_usage_source
from claude_task_runner.clock import FakeClock
from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.config.linux_user import capture_refusal
from claude_task_runner.config.loader import ConfigError, load_defaults, load_settings
from claude_task_runner.config.schema import AccountSettings, Settings
from claude_task_runner.doctor.checks import CheckStatus, check_usage_capture_accounts
from claude_task_runner.usage import capture as capture_mod
from claude_task_runner.usage.api_source import ApiUsageSource
from claude_task_runner.usage.drift import UsageCaptureSpawnError
from claude_task_runner.usage.oauth_refresh import (
    OAuthRefreshFailed,
    refresh_all_accounts,
    refresh_oauth_token,
)
from claude_task_runner.usage.source import ClaudeUsageSource

OTHER = "bob"
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def supervisor_is_alice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")


def _settings(source: str, *accounts: dict[str, object]) -> Settings:
    data = load_defaults()
    data["usage"] = {**data["usage"], "source": source}
    data["accounts"] = list(accounts) or [{"name": "a", "config_dir": "", "linux_user": OTHER}]
    return Settings.model_validate(data)


class TestThePredicate:
    def test_the_supervisors_own_user_and_no_user_are_not_refused(self) -> None:
        assert capture_refusal(None) is None
        assert capture_refusal("") is None
        assert capture_refusal("alice") is None

    def test_another_user_is_refused_with_the_way_out(self) -> None:
        got = capture_refusal(OTHER)
        assert got is not None
        assert "runs claude as the supervisor, not as 'bob'" in got
        assert 'set [usage].source = "api"' in got


class TestSettingsRefuseIt:
    @pytest.mark.parametrize("source", ["tty", "api_then_tty"])
    @pytest.mark.parametrize("config_dir", ["", "/home/bob"], ids=["empty", "set"])
    def test_an_account_run_as_another_user_is_refused_whatever_its_config_dir(
        self, source: str, config_dir: str
    ) -> None:
        with pytest.raises(ValueError, match=r"account 'a' runs as 'bob'") as raised:
            _settings(source, {"name": "a", "config_dir": config_dir, "linux_user": OTHER})
        text = str(raised.value)
        assert f"[usage].source = '{source}'" in text
        assert 'set [usage].source = "api"' in text

    def test_the_api_source_is_accepted(self) -> None:
        assert _settings("api").accounts[0].linux_user == OTHER

    @pytest.mark.parametrize("source", ["tty", "api_then_tty", "api"])
    def test_the_supervisors_own_user_and_no_user_are_accepted(self, source: str) -> None:
        got = _settings(
            source,
            {"name": "own", "config_dir": "", "linux_user": "alice"},
            {"name": "none", "config_dir": ""},
        )
        assert [a.name for a in got.accounts] == ["own", "none"]

    def test_one_account_in_several_is_enough_and_is_named(self) -> None:
        with pytest.raises(ValueError, match=r"account 'second' runs as 'bob'"):
            _settings(
                "tty",
                {"name": "first", "config_dir": ""},
                {"name": "second", "config_dir": "", "linux_user": OTHER},
            )

    def test_a_toml_that_does_it_fails_to_load_naming_it(self, tmp_path: Path) -> None:
        path = tmp_path / "claude_runner.toml"
        path.write_text(
            f'[[accounts]]\nname = "a"\nconfig_dir = ""\nlinux_user = "{OTHER}"\n', encoding="utf-8"
        )
        with pytest.raises(ConfigError, match=r"account 'a' runs as 'bob'"):
            load_settings(path)
        path.write_text(
            f'[usage]\nsource = "api"\n\n[[accounts]]\nname = "a"\nconfig_dir = ""\n'
            f'linux_user = "{OTHER}"\n',
            encoding="utf-8",
        )
        assert load_settings(path).accounts[0].linux_user == OTHER


class TestAnotherBackendIsNotAffected:
    def test_an_agy_account_run_as_another_user_loads_under_the_default_source(
        self, tmp_path: Path
    ) -> None:
        """``agy`` requires a ``linux_user`` and reads its usage through ``agy usage``, not
        the TTY capture, so ``[usage].source`` says nothing about it."""
        from .test_agy_isolation import _settings as agy_settings

        got = agy_settings(tmp_path)
        assert got.usage.source == "tty"
        assert {a.backend for a in got.accounts} == {"agy"}
        assert {a.linux_user for a in got.accounts} == {"agyuser"}

    def test_the_doctor_check_leaves_it_out(self, tmp_path: Path) -> None:
        from .test_agy_isolation import _settings as agy_settings

        assert check_usage_capture_accounts(agy_settings(tmp_path)).status is CheckStatus.PASS


class TestTheDoctorFailsIt:
    """For settings that did not come through validation."""

    @staticmethod
    def _unvalidated(source: str) -> Settings:
        good = _settings("api")
        return good.model_copy(update={"usage": good.usage.model_copy(update={"source": source})})

    @pytest.mark.parametrize("source", ["tty", "api_then_tty"])
    def test_an_account_read_through_the_capture_is_a_fail_that_names_it(self, source: str) -> None:
        got = check_usage_capture_accounts(self._unvalidated(source))
        assert got.status is CheckStatus.FAIL
        assert f"[usage].source = '{source}'" in got.detail
        assert got.remediation.startswith("a: the TTY usage capture runs claude as the supervisor")
        assert 'set [usage].source = "api"' in got.remediation

    def test_the_api_source_passes(self) -> None:
        got = check_usage_capture_accounts(self._unvalidated("api"))
        assert got.status is CheckStatus.PASS

    def test_an_account_of_the_supervisors_own_user_passes(self) -> None:
        got = check_usage_capture_accounts(
            _settings("tty", {"name": "own", "config_dir": "", "linux_user": "alice"})
        )
        assert got.status is CheckStatus.PASS

    def test_it_is_in_the_battery(self, tmp_path: Path) -> None:
        from claude_task_runner.doctor.checks import all_checks

        names = [fn().name for fn in all_checks(_settings("api"), tmp_path / "gone")]
        assert "usage_capture_accounts" in names


class TestSourcesAreNotBuilt:
    def test_a_tty_source_for_another_user_cannot_be_built(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"cannot be built for 'bob'"):
            ClaudeBackend._tty_source(_settings("api"), tmp_path, "", OTHER)

    def test_a_tty_source_for_the_supervisors_own_user_is_built(self, tmp_path: Path) -> None:
        for user in (None, "alice"):
            src = ClaudeBackend._tty_source(_settings("api"), tmp_path, "", user)
            assert isinstance(src, ClaudeUsageSource)

    @pytest.mark.parametrize("source", ["tty", "api_then_tty"])
    def test_the_per_account_builder_refuses_the_capture_modes(
        self, tmp_path: Path, source: str
    ) -> None:
        settings = _settings("api").model_copy(
            update={"usage": _settings("api").usage.model_copy(update={"source": source})}
        )
        with pytest.raises(ValueError, match=r"cannot be built for 'bob'"):
            ClaudeBackend().usage_source(
                settings,
                tmp_path,
                AccountSettings(name="a", config_dir="/home/bob", linux_user=OTHER),
            )

    def test_the_api_mode_builds_the_api_source_for_that_user(self, tmp_path: Path) -> None:
        got = _build_usage_source(_settings("api"), tmp_path, lambda: None)
        assert isinstance(got, ApiUsageSource)


class TestCaptureItselfRefuses:
    def test_it_raises_a_spawn_error_before_anything_is_started(self, tmp_path: Path) -> None:
        settings = _settings("api").usage
        with (
            patch("pexpect.spawn", side_effect=AssertionError("claude was started")),
            patch("shutil.which", side_effect=AssertionError("the binary was looked for")),
            pytest.raises(UsageCaptureSpawnError, match=r"not as 'bob'"),
        ):
            capture_mod.capture(
                settings, FakeClock(NOW), captures_dir=tmp_path / "caps", linux_user=OTHER
            )
        assert not (tmp_path / "caps").exists()

    def test_the_refresh_helper_reports_it_as_a_failed_refresh(self, tmp_path: Path) -> None:
        settings = _settings("api").usage
        with pytest.raises(OAuthRefreshFailed, match=r"not possible for config_dir='/home/bob'"):
            refresh_oauth_token(
                config_dir="/home/bob",
                settings=settings,
                captures_dir=tmp_path,
                clock=FakeClock(NOW),
                linux_user=OTHER,
            )

    def test_refresh_all_carries_on_past_that_account(self, tmp_path: Path) -> None:
        class Acct:
            def __init__(self, name: str, linux_user: str | None) -> None:
                self.name, self.config_dir, self.linux_user = name, f"/{name}", linux_user

        with patch(
            "claude_task_runner.usage.oauth_refresh.refresh_oauth_token",
            side_effect=lambda **kw: (
                (_ for _ in ()).throw(OAuthRefreshFailed("x")) if kw["linux_user"] else _ok()
            ),
        ):
            results = refresh_all_accounts(
                accounts=[Acct("theirs", OTHER), Acct("mine", None)],
                settings=_settings("api").usage,
                captures_dir=tmp_path,
                clock=FakeClock(NOW),
            )
        assert [(r.account, r.success) for r in results] == [("theirs", False), ("mine", True)]


def _ok() -> object:
    from .test_oauth_refresh import _reading

    return _reading()


class TestEveryUsageSubcommandThatCaptures:
    """Through the real ``capture()``: the refusal is the one in the command's output."""

    @pytest.fixture
    def config(self, tmp_path: Path) -> Path:
        path = tmp_path / "claude_runner.toml"
        path.write_text(
            f'[usage]\nsource = "api"\n\n[[accounts]]\nname = "a"\nconfig_dir = "/home/{OTHER}"\n'
            f'linux_user = "{OTHER}"\n',
            encoding="utf-8",
        )
        return path

    @pytest.mark.parametrize(
        "subcommand",
        [["render"], ["json"], ["healthcheck"], ["capture", "--save", "x.cap"], ["whoami"]],
        ids=lambda argv: argv[0],
    )
    def test_each_refuses_with_the_reason_and_starts_nothing(
        self, config: Path, subcommand: list[str]
    ) -> None:
        with patch("pexpect.spawn", side_effect=AssertionError("claude was started")):
            result = CliRunner().invoke(app, ["usage", "--config", str(config), *subcommand])
        assert result.exit_code != 0, result.output
        text = " ".join(result.output.split())
        assert "not as 'bob'" in text, result.output
        assert 'set [usage].source = "api"' in text

    def test_whoami_quick_does_not_capture_and_still_answers(self, config: Path) -> None:
        with (
            patch("pexpect.spawn", side_effect=AssertionError("claude was started")),
            patch("claude_task_runner.usage.whoami.from_credentials_only") as creds,
        ):
            from claude_task_runner.usage.whoami import IdentitySnapshot

            creds.return_value = IdentitySnapshot(config_dir="/home/bob")
            result = CliRunner().invoke(
                app, ["usage", "--config", str(config), "whoami", "--quick"]
            )
        assert result.exit_code == 0, result.output
        creds.assert_called_once_with(f"/home/{OTHER}", OTHER)

    def test_refresh_reports_the_account_as_failed_with_the_reason(self, config: Path) -> None:
        with patch("pexpect.spawn", side_effect=AssertionError("claude was started")):
            result = CliRunner().invoke(app, ["usage", "--config", str(config), "refresh"])
        assert result.exit_code != 0
        assert "not as 'bob'" in " ".join(result.output.split())
