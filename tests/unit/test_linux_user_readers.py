"""Every reader of an account's state asks for the account's own user's directory.

An account that runs as another Linux user, with an empty ``config_dir``, keeps its state in
that user's ``~/.claude`` (dispatch pins ``HOME`` to that user's home), so each reader that
takes the account's ``config_dir`` takes its ``linux_user`` too, and a reader that was not
given one reads the supervisor's own.
"""

from __future__ import annotations

import json
import pwd
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from claude_task_runner.backends import claude as claude_backend
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.claude_init import ensure_initialized
from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.config.schema import AccountSettings
from claude_task_runner.usage import api_source, whoami
from claude_task_runner.usage.api_source import ApiUsageSource, _read_oauth_token
from claude_task_runner.usage.drift import UsageApiAuthExpired
from claude_task_runner.usage.oauth_token_file import oauth_token_path, read_long_lived_token


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The supervisor's home (user ``alice``) and ``bob``'s, each with its own ``.claude``."""
    mine, bobs = tmp_path / "alice", tmp_path / "bob"
    for home in (mine, bobs):
        (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(mine))
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
    real = pwd.getpwnam
    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_dir=str(bobs)) if name == "bob" else real(name),
    )
    return SimpleNamespace(mine=mine / ".claude", bobs=bobs / ".claude")


def _credentials(directory: Path, token: str, subscription: str) -> None:
    (directory / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": token, "subscriptionType": subscription}})
    )


class TestTheOauthTokenFile:
    def test_the_users_own_file(self, homes: SimpleNamespace) -> None:
        (homes.bobs / "oauth-token").write_text("tok-bob\n")
        (homes.mine / "oauth-token").write_text("tok-alice\n")
        assert oauth_token_path("", "bob") == homes.bobs / "oauth-token"
        assert read_long_lived_token("", "bob") == "tok-bob"
        assert read_long_lived_token("", None) == "tok-alice"
        assert read_long_lived_token("", "alice") == "tok-alice"


class TestTheApiSource:
    def test_the_bearer_is_the_users_own(self, homes: SimpleNamespace) -> None:
        _credentials(homes.bobs, "tok-bob", "max")
        _credentials(homes.mine, "tok-alice", "pro")
        assert _read_oauth_token("", "bob") == "tok-bob"
        assert _read_oauth_token("", None) == "tok-alice"

    def test_the_users_long_lived_token_wins_over_its_credentials(
        self, homes: SimpleNamespace
    ) -> None:
        _credentials(homes.bobs, "short-lived", "max")
        (homes.bobs / "oauth-token").write_text("long-lived\n")
        assert _read_oauth_token("", "bob") == "long-lived"

    def test_the_source_asks_for_the_accounts_user(
        self, homes: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, str | None]] = []

        def fake(config_dir: str, linux_user: str | None = None) -> str:
            seen.append((config_dir, linux_user))
            raise api_source.CredentialsNotFound("none")

        monkeypatch.setattr(api_source, "_read_oauth_token", fake)
        from claude_task_runner.clock import RealClock

        with pytest.raises(UsageApiAuthExpired):
            ApiUsageSource(RealClock(), config_dir="", linux_user="bob").read()
        assert seen == [("", "bob")]


class TestWhoami:
    def test_the_credentials_are_the_users_own(self, homes: SimpleNamespace) -> None:
        _credentials(homes.bobs, "t", "max")
        _credentials(homes.mine, "t", "pro")
        assert whoami.credentials_path("", "bob") == homes.bobs / ".credentials.json"
        assert whoami.read_credentials("", "bob")["subscription_type"] == "max"
        assert whoami.read_credentials("")["subscription_type"] == "pro"
        assert whoami.from_credentials_only("", "bob").subscription_type == "max"
        assert whoami.from_capture(b"", "", "bob").subscription_type == "max"


class TestTheTrustPreSeed:
    def test_it_writes_the_users_claude_json(
        self, homes: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Read and replaced as that user (here the same scripts, run in place), not written as
        the supervisor."""
        from ._fake_sudo import install

        fake = install(monkeypatch)
        work = tmp_path / "work"
        work.mkdir()
        (homes.bobs / ".claude.json").write_text("{}")
        (homes.mine / ".claude.json").write_text("{}")
        assert ensure_initialized("", work, "bob") is True
        assert json.loads((homes.bobs / ".claude.json").read_text())["projects"]
        assert json.loads((homes.mine / ".claude.json").read_text()) == {}
        assert {user for user, _argv, _home in fake.calls} == {"bob"}


class TestTheSupervisorsSourceBuilders:
    _bob = AccountSettings(name="a", config_dir="", linux_user="bob")

    def _settings(self, mode: str) -> Any:
        return SimpleNamespace(
            usage=SimpleNamespace(source=mode, api_probe_model="m", api_timeout_s=1.0)
        )

    def test_the_api_source_is_built_for_the_accounts_user(
        self, homes: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built: list[dict[str, Any]] = []
        monkeypatch.setattr(
            claude_backend, "ApiUsageSource", lambda clock, **kw: built.append(kw) or "api"
        )
        got = ClaudeBackend().usage_source(self._settings("api"), tmp_path, self._bob)
        assert got == "api"
        assert (built[0]["config_dir"], built[0]["linux_user"]) == ("", "bob")

    def test_a_long_lived_token_is_found_in_the_users_directory(
        self, homes: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (homes.bobs / "oauth-token").write_text("long-lived\n")
        monkeypatch.setattr(claude_backend, "ApiUsageSource", lambda clock, **kw: "api-only")
        # api_then_tty drops the composite for an account on a long-lived token.
        assert (
            ClaudeBackend().usage_source(self._settings("api_then_tty"), tmp_path, self._bob)
            == "api-only"
        )

    def test_the_doctor_reads_the_accounts_user_too(
        self, homes: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config.loader import load_defaults
        from claude_task_runner.config.schema import Settings
        from claude_task_runner.doctor.checks import check_api_usage_source

        seen: list[dict[str, Any]] = []

        class Fake:
            def __init__(self, clock: object, **kwargs: Any) -> None:
                seen.append(kwargs)

            def read(self) -> Any:
                raise UsageApiAuthExpired("no login")

        monkeypatch.setattr(api_source, "ApiUsageSource", Fake)
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": "", "linux_user": "bob"}]
        data["usage"] = {**data["usage"], "source": "api"}
        check_api_usage_source(Settings.model_validate(data))
        assert (seen[0]["config_dir"], seen[0]["linux_user"]) == ("", "bob")
