"""The selector's and the force path's checks across backends (ADR-0045 §7)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.config.loader import load_defaults, resolve_accounts
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.schema import Task
from claude_task_runner.runner.force_dispatch import _pick_account
from claude_task_runner.runner.orchestrator import _servable_by

from .test_agy_routing import _settings


def _agy_only(tmp_path: Path) -> Settings:
    settings = _settings(tmp_path)
    return settings.model_copy(
        update={"accounts": [a for a in settings.accounts if a.backend == "agy"]}
    )


NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _task(**fields: Any) -> Task:
    return Task(id="t", title="t", prompt="p", needs_capabilities=[], **fields)


class TestSelectorCheck:
    def test_a_claude_only_queue_keeps_its_effort_table_as_the_whole_check(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}]
        settings = Settings.model_validate(data)
        reason = _servable_by(settings, queue_dir=Path(), now=NOW)
        assert reason is not None
        assert reason(_task(model="claude-opus-5-5", effort="high")) is None
        assert reason(_task(model="claude-opus-5-5", effort="nope")) == (
            "invalid effort: effort 'nope' not in accepted set for model 'claude-opus-5-5': "
            f"{sorted(settings.effort_levels['claude-opus-5-5'])}"
        )

    def test_a_task_some_backend_serves_is_admitted(self, tmp_path: Path) -> None:
        reason = _servable_by(_settings(tmp_path), queue_dir=tmp_path, now=NOW)
        assert reason is not None
        assert reason(_task(model="claude-opus-5-5", effort="xhigh")) is None  # claude has it
        assert reason(_task(model="gemini-4-hydrogen", effort="high")) is None  # agy has it
        assert reason(_task(model="claude-opus-5-5", effort="low")) is None

    def test_a_task_no_backend_serves_is_parked_with_every_backends_reason(
        self, tmp_path: Path
    ) -> None:
        reason = _servable_by(_settings(tmp_path), queue_dir=tmp_path, now=NOW)
        assert reason is not None
        text = reason(_task(model="no-such-model-zz", effort="high"))
        assert text is not None
        assert text.startswith("invalid effort: ")
        assert "agy: agy does not serve model 'no-such-model-zz'" in text
        assert "claude: model 'no-such-model-zz' has no effort levels configured" in text

    def test_a_queue_with_only_agy_parks_an_xhigh_claude_task(self, tmp_path: Path) -> None:
        reason = _servable_by(_agy_only(tmp_path), queue_dir=tmp_path, now=NOW)
        assert reason is not None
        text = reason(_task(model="claude-opus-5-5", effort="xhigh"))
        assert text is not None and "not 'xhigh'" in text
        assert reason(_task(model="claude-opus-5-5", effort="high")) is None


class TestForceDispatchPick:
    def _pick(self, tmp_path: Path, task: Task, affined: str | None = None) -> Any:
        settings = _settings(tmp_path)
        return _pick_account(task, affined, resolve_accounts(settings), settings=settings)

    def test_an_unbound_request_goes_to_the_first_account_that_may_take_it(
        self, tmp_path: Path
    ) -> None:
        pick = self._pick(tmp_path, _task(model="gemini-4-hydrogen", effort="high"))
        assert pick.account is not None and pick.account.name == "ag.gemini"

    def test_the_order_in_settings_is_followed(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, order=["agy", "claude"])
        pick = _pick_account(
            _task(model="claude-opus-5-5"), None, resolve_accounts(settings), settings=settings
        )
        assert pick.account is not None and pick.account.name == "ag.3p"
        first = _pick_account(
            _task(model="claude-opus-5-5"),
            None,
            resolve_accounts(_settings(tmp_path, order=["claude", "agy"])),
            settings=_settings(tmp_path, order=["claude", "agy"]),
        )
        assert first.account is not None and first.account.name == "native"

    def test_no_account_that_may_is_a_decline_naming_each(self, tmp_path: Path) -> None:
        pick = self._pick(tmp_path, _task(model="no-such-model-zz", effort="high"))
        assert pick.account is None
        assert pick.reason is not None and pick.reason.startswith("no account can take this task: ")
        assert "native: model_unsupported" in pick.reason

    @pytest.mark.parametrize("name", ["native", "ag.gemini"])
    def test_an_affinity_to_an_account_that_may_not_is_declined(
        self, tmp_path: Path, name: str
    ) -> None:
        task = _task(model="claude-opus-5-5", effort="high")
        pick = self._pick(tmp_path, task, affined=name)
        if name == "native":
            assert pick.account is not None and pick.account.name == "native"
        else:
            assert pick.account is None
            assert pick.reason is not None
            assert f"account {name!r} cannot take this task" in pick.reason

    def test_a_claude_only_queue_picks_as_it_always_did(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}, {"name": "b", "config_dir": ""}]
        settings = Settings.model_validate(data)
        pick = _pick_account(_task(), None, resolve_accounts(settings), settings=settings)
        assert pick.account is not None and pick.account.name == "a"
