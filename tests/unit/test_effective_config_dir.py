"""``effective_config_dir``: the one place that says what an empty ``config_dir`` means."""

from __future__ import annotations

import pwd
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.config.paths import ConfigDirError, effective_config_dir


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def supervisor_is_alice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")


@pytest.fixture
def bob_lives_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The home directory the host gives user ``bob``; nobody else exists."""
    bobs = tmp_path / "bobs-home"
    real = pwd.getpwnam

    def getpwnam(name: str) -> object:
        if name == "bob":
            return SimpleNamespace(pw_dir=str(bobs))
        return real(name)

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    return bobs


class TestTheDefault:
    @pytest.mark.parametrize("empty", ["", None])
    def test_empty_is_claudes_default_under_home(
        self, home: Path, empty: str | Path | None
    ) -> None:
        assert effective_config_dir(empty) == home / ".claude"

    def test_a_set_directory_is_expanded_with_the_supervisors_home(self, home: Path) -> None:
        assert effective_config_dir("~/.claude_personal") == home / ".claude_personal"
        assert effective_config_dir(Path("/srv/claude")) == Path("/srv/claude")

    def test_a_set_directory_that_cannot_be_expanded_is_a_typed_error(self, home: Path) -> None:
        with pytest.raises(ConfigDirError, match="cannot be expanded"):
            effective_config_dir("~no-such-user-zz9/.claude")

    def test_a_nul_byte_is_a_typed_error(self, home: Path) -> None:
        with pytest.raises(ConfigDirError, match="NUL byte"):
            effective_config_dir("/srv/\0claude")


@pytest.mark.usefixtures("supervisor_is_alice")
class TestAnAccountThatRunsAsAnotherUser:
    """Dispatch runs it through ``sudo -n -u <user>`` and exports nothing for an
    empty ``config_dir``, so claude uses that user's ``~/.claude``."""

    def test_empty_is_the_other_users_home(self, home: Path, bob_lives_in: Path) -> None:
        assert effective_config_dir("", "bob") == bob_lives_in / ".claude"
        assert effective_config_dir(None, "bob") == bob_lives_in / ".claude"

    def test_a_set_directory_is_still_expanded_as_dispatch_does(
        self, home: Path, bob_lives_in: Path
    ) -> None:
        # Dispatch exports the supervisor's expansion of the directory.
        assert effective_config_dir("~/.claude_bob", "bob") == home / ".claude_bob"

    def test_the_supervisors_own_user_is_not_another_user(
        self, home: Path, bob_lives_in: Path
    ) -> None:
        assert effective_config_dir("", "alice") == home / ".claude"

    def test_no_linux_user_is_the_supervisors_home(self, home: Path, bob_lives_in: Path) -> None:
        assert effective_config_dir("", None) == home / ".claude"
        assert effective_config_dir("", "") == home / ".claude"

    def test_a_user_the_host_does_not_have_is_a_typed_error(self, home: Path) -> None:
        with pytest.raises(ConfigDirError, match="no-such-user-zz9"):
            effective_config_dir("", "no-such-user-zz9")

    @pytest.mark.parametrize("name", ["bob/../root", "../etc", "a/b"])
    def test_a_name_with_a_slash_is_not_a_user(self, home: Path, name: str) -> None:
        with pytest.raises(ConfigDirError, match="is not a user name"):
            effective_config_dir("", name)
