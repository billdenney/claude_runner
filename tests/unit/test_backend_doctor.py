"""What the doctor says about the backends the accounts use (ADR-0045)."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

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


@pytest.fixture(autouse=True)
def fresh_registry() -> Iterator[None]:
    registry.reset()
    yield
    registry.reset()


def _install(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> None:
    monkeypatch.setattr(
        registry, "metadata", SimpleNamespace(entry_points=lambda *, group: list(entries))
    )


def _fresh_metadata(*extra: Any) -> tuple[Any, ...]:
    return (fake_entry_point("claude", ClaudeBackend, dist="claude-task-runner"), *extra)


def _settings(*backends: str) -> Settings:
    data = load_defaults()
    data["accounts"] = [
        {"name": f"acct{i}", "config_dir": "", "backend": name} for i, name in enumerate(backends)
    ]
    data["backends"] = {name: {"enabled": True} for name in backends if name != "claude"}
    return Settings.model_validate(data)


def _names(settings: Settings) -> list[str]:
    return [check().name for check in _backend_checks(settings)]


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
    assert "['claude']" in result.detail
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
    broken = fake_entry_point(
        "broken", RecordingBackend, dist="bad-plugin", value="no_such_module_zz:X"
    )
    _install(monkeypatch, *_fresh_metadata(broken))
    settings = _settings("claude", "broken", "broken")
    result = check_backends(settings)
    assert result.status is CheckStatus.FAIL
    assert result.detail == "1 backend(s) cannot be loaded"
    assert "accounts acct1, acct2" in result.remediation
    assert "bad-plugin" in result.remediation
    # Its own checks are left out; the registry check is what reports it.
    assert _names(settings) == ["backends", "claude_binary", "effort_levels_cli"]
