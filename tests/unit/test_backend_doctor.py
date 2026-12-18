"""What the doctor says about the backends the accounts use (ADR-0045)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from claude_task_runner.backends import registry
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.doctor.checks import (
    CheckStatus,
    _backend_checks,
    check_backends,
)

from ._fake_backend import RecordingBackend, fake_entry_point


class BrokenNamed(RecordingBackend):
    """A sound backend that calls itself ``broken``, to be registered under that name."""

    name: ClassVar[str] = "broken"


def _install(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> None:
    monkeypatch.setattr(
        registry, "metadata", SimpleNamespace(entry_points=lambda *, group: list(entries))
    )


def _fresh_metadata(*extra: Any) -> tuple[Any, ...]:
    builtins = [
        fake_entry_point(name, ClaudeBackend, dist="claude-task-runner", value=value)
        for name, value in registry.BUILTIN_SPECS.items()
    ]
    return (*builtins, *extra)


def _settings(*backends: str, executable: str = "no-such-claude-zz9") -> Settings:
    data = load_defaults()
    data["accounts"] = [
        {"name": f"acct{i}", "config_dir": "", "backend": name} for i, name in enumerate(backends)
    ]
    data["backends"] = {name: {"enabled": True} for name in backends if name != "claude"}
    # What these tests read is the order of the checks and which of them are run, not their
    # results: a name that resolves to no program keeps every check from starting the host's
    # ``claude`` (each run of the effort check is six spawns).
    data["claude"] = {**data["claude"], "executable": executable}
    return Settings.model_validate(data)


def _names(settings: Settings) -> list[str]:
    return [check().name for check in _backend_checks(settings, Path("/nonexistent-queue"))]


def test_a_claude_only_queue_on_a_fresh_install_gets_the_checks_it_always_had(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, *_fresh_metadata())
    assert _names(_settings("claude")) == ["claude_binary", "effort_levels_cli"]


def test_stale_metadata_warns_and_says_to_reinstall(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)
    names = _names(_settings("claude"))
    assert names[0] == "backends"
    result = check_backends(_settings("claude"))
    assert result.status is CheckStatus.WARN
    assert str(sorted(registry.BUILTIN_SPECS)) in result.detail
    assert "Reinstall the package" in result.remediation


def test_another_backend_in_use_is_listed_with_who_receives_the_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, *_fresh_metadata(fake_entry_point("recording", RecordingBackend)))
    settings = _settings("claude", "recording")
    result = check_backends(settings)
    assert result.status is CheckStatus.PASS
    assert result.detail == "recording (prompts and files go to nobody)"
    # Each backend's own checks follow, claude's first.
    assert _names(settings) == [
        "backends",
        "claude_binary",
        "effort_levels_cli",
        "claude_binary",
        "effort_levels_cli",
    ]


def test_a_backend_that_will_not_load_fails_naming_its_accounts_and_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Build the settings with the plugin sound, then break it, as an upgrade would.
    sound = fake_entry_point("broken", BrokenNamed, dist="bad-plugin")
    _install(monkeypatch, *_fresh_metadata(sound))
    settings = _settings("claude", "broken", "broken")
    monkeypatch.setattr(registry, "_loaded", {})
    gone = fake_entry_point(
        "broken", RecordingBackend, dist="bad-plugin", value="no_such_module_zz:X"
    )
    _install(monkeypatch, *_fresh_metadata(gone))
    result = check_backends(settings)
    assert result.status is CheckStatus.FAIL
    assert result.detail == "1 backend(s) cannot be loaded"
    assert "accounts acct1, acct2" in result.remediation
    assert "bad-plugin" in result.remediation
    # Its own checks are left out; the registry check is what reports it.
    assert _names(settings) == ["backends", "claude_binary", "effort_levels_cli"]


def test_the_settings_load_with_a_backend_that_will_not_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settings do not load backends to judge them: a backend that does not load is
    reported where it is loaded (supervisor start, the doctor, dispatch), naming its
    distribution, and fails only the queue that names it."""
    broken = fake_entry_point(
        "broken", RecordingBackend, dist="bad-plugin", value="no_such_module_zz:X"
    )
    _install(monkeypatch, *_fresh_metadata(broken))
    settings = _settings("claude", "broken")
    assert [a.backend for a in settings.accounts] == ["claude", "broken"]
    result = check_backends(settings)
    assert result.status is CheckStatus.FAIL
    assert "bad-plugin" in result.remediation


class TestNamingTheChecksStartsNoProgram:
    """``_names`` calls every check to read its name. None of those calls may run ``claude``:
    they would depend on the host's PATH and take as long as the binary does."""

    @pytest.fixture
    def spawns(self, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        started: list[list[str]] = []

        def refuse(argv: Any, *args: Any, **kwargs: Any) -> Any:
            started.append(list(argv))
            raise AssertionError(f"a check started {argv}")

        monkeypatch.setattr("subprocess.run", refuse)
        monkeypatch.setattr("subprocess.Popen", refuse)
        return started

    @pytest.mark.parametrize(
        "backends", [("claude",), ("claude", "recording")], ids=["claude-only", "two-backends"]
    )
    def test_no_check_is_run_as_a_program(
        self, monkeypatch: pytest.MonkeyPatch, spawns: list[list[str]], backends: tuple[str, ...]
    ) -> None:
        _install(monkeypatch, *_fresh_metadata(fake_entry_point("recording", RecordingBackend)))
        assert _names(_settings(*backends))
        assert spawns == []

    def test_a_check_that_does_start_claude_is_seen_by_this_test(
        self, monkeypatch: pytest.MonkeyPatch, spawns: list[list[str]]
    ) -> None:
        """The spy sees what it is for: with a program that resolves, the checks do spawn it."""
        _install(monkeypatch, *_fresh_metadata())
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        settings = _settings("claude", executable="claude")
        with pytest.raises(AssertionError, match="a check started"):
            _names(settings)
        assert spawns
