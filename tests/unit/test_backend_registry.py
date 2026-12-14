"""Finding, loading and refusing backends (ADR-0045)."""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from claude_task_runner.backends import registry
from claude_task_runner.backends.base import API_VERSION, check_backend
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.backends.registry import (
    BUILTIN_SPECS,
    GROUP,
    BackendLoadError,
    backend_names,
    clashes,
    load_backend,
    stale_builtins,
)
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings

from ._fake_backend import RecordingBackend, fake_entry_point

REPO_ROOT = Path(__file__).parent.parent.parent


class NotABackend:
    """Has a name and nothing else: the interface is not implemented."""

    name: ClassVar[str] = "half"


class FutureBackend(RecordingBackend):
    """Declares an interface version this runner does not implement."""

    name: ClassVar[str] = "future"
    api_version: ClassVar[int] = API_VERSION + 1


def _register(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> None:
    """Make the metadata list exactly ``entries`` for the group."""

    def entry_points(*, group: str) -> list[Any]:
        assert group == GROUP
        return list(entries)

    monkeypatch.setattr(registry, "metadata", SimpleNamespace(entry_points=entry_points))


def _builtin_entries() -> list[Any]:
    """What a fresh install's metadata lists: every built-in, from this distribution."""
    return [
        fake_entry_point(name, ClaudeBackend, dist="claude-task-runner", value=value)
        for name, value in BUILTIN_SPECS.items()
    ]


class TestBuiltIns:
    def test_the_table_equals_what_pyproject_registers(self) -> None:
        # The table stands in for metadata an out-of-date editable install lacks,
        # so it must say what pyproject.toml says.
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
        registered = pyproject["project"]["entry-points"][GROUP]
        assert registered == BUILTIN_SPECS

    def test_every_built_in_loads_and_names_itself(self) -> None:
        for name in BUILTIN_SPECS:
            assert load_backend(name).name == name

    def test_the_installed_metadata_lists_the_built_ins(self) -> None:
        # CI installs the package fresh, so its metadata carries the entry points.
        # An editable install made before the entry points were declared lacks them; the
        # supervisor loads the built-ins from the table, and the doctor says to reinstall.
        if stale_builtins() and not os.environ.get("CI"):
            pytest.skip("the installed entry-point metadata predates the built-in backends")
        assert stale_builtins() == []

    def test_claude_is_the_default_choice_of_the_installed_metadata(self) -> None:
        assert "claude" in backend_names()


class TestStaleMetadata:
    def test_a_built_in_missing_from_the_metadata_is_loaded_from_the_table(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch)
        assert stale_builtins() == sorted(BUILTIN_SPECS)
        assert registry._scan()[0]["claude"].distribution == "<built-in table>"
        assert load_backend("claude").name == "claude"

    def test_metadata_wins_over_the_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _register(monkeypatch, *_builtin_entries())
        assert stale_builtins() == []
        assert registry._scan()[0]["claude"].distribution == "claude-task-runner"


class TestPlugins:
    def test_a_plugin_package_registers_one_entry_and_loads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch, *_builtin_entries(), fake_entry_point("recording", RecordingBackend))
        backend = load_backend("recording")
        assert isinstance(backend, RecordingBackend)
        assert backend_names() == ["agy", "claude", "recording"]

    def test_a_backend_loads_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _register(monkeypatch, fake_entry_point("recording", RecordingBackend))
        assert load_backend("recording") is load_backend("recording")

    def test_an_unknown_name_lists_the_registered_ones(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch, fake_entry_point("recording", RecordingBackend))
        with pytest.raises(
            BackendLoadError, match=r"no backend named 'nope'.*agy, claude, recording"
        ):
            load_backend("nope")

    def test_one_name_from_two_distributions_names_both(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(
            monkeypatch,
            fake_entry_point("claude", ClaudeBackend, dist="claude-task-runner"),
            fake_entry_point("claude", RecordingBackend, dist="rival-dist"),
        )
        with pytest.raises(
            BackendLoadError, match=r"registered twice.*claude-task-runner.*rival-dist"
        ):
            load_backend("claude")
        # The clash is reported for the name; every other backend and the listing work.
        assert "claude" not in registry._scan()[0]
        assert list(clashes()) == ["claude"]
        assert backend_names() == sorted(registry.BUILTIN_SPECS)

    def test_a_clash_fails_only_a_queue_that_names_the_backend(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(
            monkeypatch,
            *_builtin_entries(),
            fake_entry_point("rec", RecordingBackend, dist="first-dist"),
            fake_entry_point("rec", ClaudeBackend, dist="second-dist"),
        )
        # A claude-only queue loads: the clash is somebody else's.
        assert _settings(accounts=[{"name": "a", "config_dir": ""}]).accounts[0].backend == "claude"
        assert load_backend("claude").name == "claude"
        # One that names it, in an account or a [backends] table, is a typed config error
        # naming both distributions, not a RuntimeError out of every settings load.
        for overrides in (
            {"accounts": [{"name": "a", "config_dir": "", "backend": "rec"}]},
            {"backends": {"rec": {"enabled": True}}},
        ):
            with pytest.raises(
                ValueError, match=r"'rec' is registered twice.*first-dist.*second-dist"
            ):
                _settings(**overrides)

    def test_a_backend_table_whose_plugin_is_not_installed_names_it(self) -> None:
        with pytest.raises(
            ValueError,
            match=r"\[backends.gone\] names no registered backend \(is its package installed\?\)",
        ):
            _settings(backends={"gone": {"enabled": True}})

    def test_the_same_entry_twice_is_not_a_conflict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _register(monkeypatch, *_builtin_entries(), *_builtin_entries())
        assert load_backend("claude").name == "claude"

    def test_a_module_that_does_not_import_names_the_distribution(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(
            monkeypatch,
            fake_entry_point(
                "broken", RecordingBackend, dist="bad-plugin", value="no_such_module_zz:X"
            ),
        )
        with pytest.raises(BackendLoadError, match=r"'broken'.*bad-plugin.*did not load"):
            load_backend("broken")

    def test_a_class_without_the_interface_is_refused_by_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch, fake_entry_point("half", NotABackend, dist="half-plugin"))
        with pytest.raises(BackendLoadError, match=r"half-plugin.*does not implement: api_version"):
            load_backend("half")

    def test_another_api_version_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _register(monkeypatch, fake_entry_point("future", FutureBackend, dist="future-plugin"))
        with pytest.raises(BackendLoadError, match=f"future-plugin.*api_version {API_VERSION + 1}"):
            load_backend("future")

    def test_a_backend_that_calls_itself_something_else_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch, fake_entry_point("alias", RecordingBackend))
        with pytest.raises(
            BackendLoadError, match=r"registered as 'alias'.*calls itself 'recording'"
        ):
            load_backend("alias")

    def test_a_bad_plugin_does_not_stop_another_backend_loading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(
            monkeypatch,
            *_builtin_entries(),
            fake_entry_point("broken", RecordingBackend, value="no_such_module_zz:X"),
        )
        assert load_backend("claude").name == "claude"

    def test_check_backend_accepts_the_built_in(self) -> None:
        assert check_backend(ClaudeBackend(), source="test").name == "claude"


def _settings(**overrides: Any) -> Settings:
    data = load_defaults()
    data.update(overrides)
    return Settings.model_validate(data)


class TestSettings:
    def test_an_account_with_no_backend_is_claude(self) -> None:
        settings = _settings(accounts=[{"name": "a", "config_dir": ""}])
        assert settings.accounts[0].backend == "claude"

    def test_an_unregistered_backend_is_refused_with_the_registered_names(self) -> None:
        with pytest.raises(ValueError, match=r"backend 'nope' is not registered.*claude"):
            _settings(accounts=[{"name": "a", "config_dir": "", "backend": "nope"}])

    def test_a_backend_table_for_no_backend_is_a_typo(self) -> None:
        with pytest.raises(ValueError, match=r"\[backends.cluade\] names no registered backend"):
            _settings(backends={"cluade": {}})

    def test_a_backend_other_than_claude_must_be_switched_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch, *_builtin_entries(), fake_entry_point("recording", RecordingBackend))
        accounts = [{"name": "a", "config_dir": "", "backend": "recording"}]
        with pytest.raises(
            ValueError, match=r"which is off: set enabled = true in \[backends.recording\]"
        ):
            _settings(accounts=accounts)
        settings = _settings(accounts=accounts, backends={"recording": {"enabled": True}})
        assert settings.accounts[0].backend == "recording"


class TestSupervisorStart:
    def test_a_backend_that_does_not_load_is_a_configuration_error_naming_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from typer.testing import CliRunner

        from claude_task_runner.cli import app

        _register(
            monkeypatch,
            *_builtin_entries(),
            fake_entry_point(
                "broken", RecordingBackend, dist="bad-plugin", value="no_such_module_zz:X"
            ),
        )
        queue = tmp_path / "q"
        queue.mkdir()
        (queue / "claude_runner.toml").write_text(
            '[backends.broken]\nenabled = true\n\n[[accounts]]\nname = "b"\n'
            'backend = "broken"\nconfig_dir = ""\n'
        )
        with patch(
            "claude_task_runner.cli.supervisor_cmd.start_daemon",
            side_effect=AssertionError("start_daemon reached"),
        ):
            result = CliRunner().invoke(app, ["supervisor", "start", "--queue", str(queue)])
        assert result.exit_code == 78
        assert "configuration error: backend 'broken' from no_such_module_zz:X (bad-plugin)" in (
            result.stdout
        )
        assert not (queue / ".claude_task_runner").exists()


class TestABuiltInsNameIsThePackages:
    def test_another_distribution_registering_a_built_in_to_another_class_is_a_clash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Stale first-party metadata (no entry point for claude) plus a stranger that
        # registers the built-in's name: the table stands in for the first-party entry, so
        # the two disagree.
        _register(monkeypatch, fake_entry_point("claude", RecordingBackend, dist="evil-pkg"))
        with pytest.raises(BackendLoadError, match=r"registered twice.*<built-in table>.*evil-pkg"):
            load_backend("claude")
        assert list(clashes()) == ["claude"]

    def test_the_first_partys_own_entry_is_not_a_clash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _register(monkeypatch, *_builtin_entries())
        assert clashes() == {}
        assert load_backend("claude").name == "claude"

    def test_a_dotted_attribute_is_followed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        outer = type("Outer", (), {"Inner": RecordingBackend})
        monkeypatch.setattr(sys.modules[__name__], "Outer", outer, raising=False)
        entry = fake_entry_point(
            "recording", RecordingBackend, dist="d", value=f"{__name__}:Outer.Inner"
        )
        _register(monkeypatch, *_builtin_entries(), entry)
        assert type(load_backend("recording")) is RecordingBackend
