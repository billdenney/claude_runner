"""Which account takes a task when more than one backend could (ADR-0045 §7).

A queue with a native claude account and an agy login (two pool accounts). The
accounts' states are the supervisor's; these tests drive the real routing code
with them: eligibility (may this account take the task at all) and availability
(can it now), and the configured preference order.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.routing import account_filters
from claude_task_runner.config.loader import load_defaults, resolve_accounts
from claude_task_runner.config.schema import ResolvedAccount, Settings
from claude_task_runner.queue.schema import Task
from claude_task_runner.runner.account_dispatch import DispatchChoice, choose_account
from claude_task_runner.supervisor.states import AccountState, SupervisorState

from ._open_data_rules import open_data_rules
from .test_agy_guard import STUB_GUARD

SINCE = datetime(2026, 12, 12, tzinfo=UTC)
DISPATCHING = SupervisorState.DISPATCHING


def _settings(tmp_path: Path, *, order: list[str] | None = None, **agy: Any) -> Settings:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    skills = tmp_path / "skills"
    for name in ("agent-stop-and-ask", "agent-bash-patterns"):
        (skills / name).mkdir(parents=True, exist_ok=True)
        (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
    for name in ("claude-home", "agy-home"):
        (tmp_path / name).mkdir(exist_ok=True)
    data = load_defaults()
    data["accounts"] = [
        {"name": "native", "config_dir": str(tmp_path / "claude-home")},
        {
            "name": "ag",
            "config_dir": str(tmp_path / "agy-home"),
            "backend": "agy",
            "linux_user": "agyuser",
        },
    ]
    data["backends"] = {
        "agy": {
            "enabled": True,
            "git_guard": str(guard),
            "skills_source": str(skills),
            "state_dir": str(tmp_path / "state"),
            **agy,
        }
    }
    open_data_rules(data)
    if order is not None:
        data["dispatch"] = {**data.get("dispatch", {}), "backend_order": order}
    return Settings.model_validate(data)


def _state(
    *, state: SupervisorState = DISPATCHING, util_5h: int = 0, util_weekly: int = 0
) -> AccountState:
    return AccountState(
        state=state, since=SINCE, last_5h_util_pct=util_5h, last_weekly_util_pct=util_weekly
    )


def _route(
    settings: Settings,
    task: Task,
    states: dict[str, AccountState],
    **kwargs: Any,
) -> DispatchChoice:
    accounts = {a.name: a for a in resolve_accounts(settings).accounts}
    serves, rank = account_filters(task, settings)
    return choose_account(
        task=task,
        accounts=accounts,
        account_states=states,
        in_flight=[],
        serves=serves,
        rank=rank,
        **kwargs,
    )


def _task(**fields: Any) -> Task:
    return Task(id="t", title="t", prompt="p", needs_capabilities=[], **fields)


ALL_OPEN = {
    "native": _state(util_5h=40),
    "ag.3p": _state(util_5h=10),
    "ag.gemini": _state(util_5h=5),
}


def test_the_login_is_two_accounts_one_per_quota_pool(tmp_path: Path) -> None:
    accounts = resolve_accounts(_settings(tmp_path)).accounts
    assert [(a.name, a.backend, a.pool) for a in accounts] == [
        ("native", "claude", None),
        ("ag.3p", "agy", "3p"),
        ("ag.gemini", "agy", "gemini"),
    ]


class TestAClaudeModelOnEitherBackend:
    def test_it_goes_to_the_agy_account_of_the_claude_pool_when_the_native_one_is_throttled(
        self, tmp_path: Path
    ) -> None:
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H, util_5h=95)}
        choice = _route(_settings(tmp_path), _task(model="claude-opus-5-5"), states)
        assert choice.account == "ag.3p"

    def test_never_to_the_gemini_pool_whatever_its_headroom(self, tmp_path: Path) -> None:
        states = {
            "native": _state(state=SupervisorState.THROTTLED_5H, util_5h=95),
            "ag.3p": _state(state=SupervisorState.THROTTLED_5H, util_5h=95),
            "ag.gemini": _state(util_5h=0),
        }
        choice = _route(_settings(tmp_path), _task(model="claude-opus-5-5"), states)
        assert choice.account is None
        assert "ag.gemini: cannot take this task: " in choice.reason
        assert "draws on quota pool '3p', this account's pool is 'gemini'" in choice.reason

    def test_with_no_preference_the_least_utilised_account_wins(self, tmp_path: Path) -> None:
        choice = _route(_settings(tmp_path), _task(model="claude-opus-5-5"), ALL_OPEN)
        assert choice.account == "ag.3p"

    def test_native_first_keeps_it_on_the_native_account_while_it_can_take_it(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(tmp_path, order=["claude", "agy"])
        choice = _route(settings, _task(model="claude-opus-5-5"), ALL_OPEN)
        assert choice.account == "native"

    def test_native_first_falls_back_to_agy_when_the_native_account_cannot_take_it(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(tmp_path, order=["claude", "agy"])
        for gone in (
            _state(state=SupervisorState.THROTTLED_WEEKLY),
            _state(state=SupervisorState.NO_READING),
        ):
            choice = _route(settings, _task(model="claude-opus-5-5"), {**ALL_OPEN, "native": gone})
            assert choice.account == "ag.3p", gone.state

    def test_agy_first_prefers_agy(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, order=["agy", "claude"])
        choice = _route(settings, _task(model="claude-opus-5-5"), ALL_OPEN)
        assert choice.account == "ag.3p"

    def test_a_backend_not_listed_ranks_after_the_listed_ones(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, order=["claude"])
        assert _route(settings, _task(model="claude-opus-5-5"), ALL_OPEN).account == "native"
        throttled = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        assert _route(settings, _task(model="claude-opus-5-5"), throttled).account == "ag.3p"


class TestEffortIsNeverDowngraded:
    def test_an_xhigh_task_is_refused_on_agy_and_the_reason_is_recorded(
        self, tmp_path: Path
    ) -> None:
        # The native account cannot take it now; the agy account cannot ever, at xhigh.
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        task = _task(model="claude-opus-5-5", effort="xhigh")
        choice = _route(_settings(tmp_path), task, states)
        assert choice.account is None
        assert (
            "ag.3p: cannot take this task: effort_unsupported: agy serves 'claude-opus-5-5' at low, medium, high, not 'xhigh'"
            in choice.reason
        )
        assert "[backends.agy.models.claude-opus-5-5.effort_map]" in choice.reason

    def test_it_still_goes_to_the_native_account_that_has_the_effort(self, tmp_path: Path) -> None:
        task = _task(model="claude-opus-5-5", effort="xhigh")
        assert _route(_settings(tmp_path), task, ALL_OPEN).account == "native"

    def test_an_operator_mapping_makes_it_eligible(self, tmp_path: Path) -> None:
        rows = {
            "claude-opus-5-5": {
                "agy_model": "claude-opus-5-5",
                "pool": "3p",
                "efforts": ["low", "medium", "high"],
                "effort_map": {"xhigh": "high"},
            }
        }
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        task = _task(model="claude-opus-5-5", effort="xhigh")
        assert _route(_settings(tmp_path, models=rows), task, states).account == "ag.3p"


class TestOtherModels:
    def test_a_gemini_model_goes_only_to_the_gemini_pool(self, tmp_path: Path) -> None:
        choice = _route(
            _settings(tmp_path), _task(model="gemini-4-hydrogen", effort="high"), ALL_OPEN
        )
        assert choice.account == "ag.gemini"

    def test_the_native_account_is_declined_for_a_model_it_does_not_serve(
        self, tmp_path: Path
    ) -> None:
        states = {
            "native": _state(util_5h=0),
            "ag.3p": _state(util_5h=0),
            "ag.gemini": _state(state=SupervisorState.THROTTLED_5H),
        }
        task = _task(model="gemini-4-hydrogen", effort="high")
        choice = _route(_settings(tmp_path), task, states)
        assert choice.account is None
        assert "native: cannot take this task: model_unsupported" in choice.reason


class TestWhatATaskNeeds:
    def test_a_task_that_needs_the_git_guard_is_refused_where_none_is_configured(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(tmp_path, git_guard="")
        task = Task(id="t", title="t", prompt="p", model="claude-opus-5-5")  # needs both
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        choice = _route(settings, task, states)
        assert choice.account is None
        assert "capability_missing" in choice.reason
        assert "git_guard: no [backends.agy].git_guard is set" in choice.reason

    def test_a_task_that_does_not_need_it_runs_there(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, git_guard="")
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        assert _route(settings, _task(model="claude-opus-5-5"), states).account == "ag.3p"

    def test_a_task_with_mapped_allowed_tools_is_routed_to_agy(self, tmp_path: Path) -> None:
        task = _task(
            model="claude-opus-5-5",
            allowed_tools=[
                *("Read", "Edit", "Write", "Bash", "Grep", "Glob", "WebFetch", "AskUserQuestion")
            ],
        )
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        assert _route(_settings(tmp_path), task, states).account == "ag.3p"

    def test_a_task_with_an_unmapped_tool_is_never_routed_to_agy(self, tmp_path: Path) -> None:
        task = _task(model="claude-opus-5-5", allowed_tools=["Read", "NotebookEdit"])
        states = {**ALL_OPEN, "native": _state(state=SupervisorState.THROTTLED_5H)}
        choice = _route(_settings(tmp_path), task, states)
        assert choice.account is None
        assert "unsupported_task_field" in choice.reason
        assert "NotebookEdit" in choice.reason
        assert _route(_settings(tmp_path), task, ALL_OPEN).account == "native"


class TestPinsAndAffinity:
    def test_a_pin_to_an_account_that_cannot_take_the_task_is_declined_with_why(
        self, tmp_path: Path
    ) -> None:
        task = _task(model="claude-opus-5-5", effort="xhigh", account="ag.3p")
        choice = _route(_settings(tmp_path), task, ALL_OPEN)
        assert choice.account is None
        assert choice.reason.startswith(
            "pinned account 'ag.3p' cannot take this task: effort_unsupported"
        )

    def test_an_affinity_to_an_account_that_cannot_take_the_task_is_declined_with_why(
        self, tmp_path: Path
    ) -> None:
        task = _task(model="gemini-4-hydrogen", effort="high")
        choice = _route(_settings(tmp_path), task, ALL_OPEN, affined_account="ag.3p")
        assert choice.account is None
        assert "host account 'ag.3p' cannot take this task" in choice.reason

    def test_an_affinity_to_an_account_that_can_wins_over_the_order(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, order=["claude", "agy"])
        choice = _route(settings, _task(model="claude-opus-5-5"), ALL_OPEN, affined_account="ag.3p")
        assert choice.account == "ag.3p"


class TestAClaudeOnlyQueueRoutesAsItAlwaysDid:
    def test_no_filters_are_built(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}, {"name": "b", "config_dir": ""}]
        settings = Settings.model_validate(data)
        assert account_filters(Task(id="t", title="t", prompt="p"), settings) == (None, None)


def test_the_decline_names_every_account_that_could_not(tmp_path: Path) -> None:
    states = {name: _state(state=SupervisorState.THROTTLED_5H) for name in ALL_OPEN}
    choice = _route(_settings(tmp_path), _task(model="claude-opus-5-5"), states)
    assert choice.account is None
    assert choice.reason.startswith("no eligible account: ")
    for name in ("native: ", "ag.3p: ", "ag.gemini: "):
        assert name in choice.reason


@pytest.mark.parametrize("name", ["ag.3p", "ag.gemini"])
def test_the_resolved_pool_accounts_carry_their_backend_and_pool(tmp_path: Path, name: str) -> None:
    by_name: dict[str, ResolvedAccount] = {
        a.name: a for a in resolve_accounts(_settings(tmp_path)).accounts
    }
    assert (by_name[name].backend, by_name[name].pool) == ("agy", name.split(".")[1])


class TestTheEarlyQuestionAsksThePoolToo:
    """``model_refusal`` (``queue add``, force dispatch, the doctor) and the selector agree."""

    @staticmethod
    def _only_gemini(tmp_path: Path) -> Settings:
        settings = _settings(tmp_path)
        gemini = next(a for a in settings.accounts if a.name == "ag.gemini")
        return settings.model_copy(update={"accounts": [gemini]})

    def test_a_pair_the_backend_serves_on_a_pool_no_account_draws_on_is_refused_early(
        self, tmp_path: Path
    ) -> None:
        from claude_task_runner.backends.base import RefusalCode
        from claude_task_runner.backends.routing import hold_reason, model_refusal

        settings = self._only_gemini(tmp_path)
        got = model_refusal("claude-opus-5-5", "high", settings)
        assert got is not None
        assert got.code is RefusalCode.NO_ACCOUNT_SERVES
        assert "draws on quota pool '3p', which no agy account draws on" in got.detail
        assert "'gemini'" in got.detail
        # The selector parks it for the same reason, with the hold it always used.
        held = hold_reason(_task(model="claude-opus-5-5"), settings)
        assert held is not None and "no backend can serve this task" in held

    def test_a_pair_on_a_pool_an_account_draws_on_is_served(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.routing import model_refusal

        assert model_refusal("gemini-4-neon", "high", self._only_gemini(tmp_path)) is None
        assert model_refusal("claude-opus-5-5", "high", _settings(tmp_path)) is None

    def test_no_account_at_all_says_so_instead_of_an_empty_reason(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.base import RefusalCode
        from claude_task_runner.backends.routing import hold_reason, model_refusal

        settings = _settings(tmp_path).model_copy(update={"accounts": []})
        got = model_refusal("claude-opus-5-5", "high", settings)
        assert got is not None
        assert (got.code, got.detail) == (RefusalCode.NO_ACCOUNT_SERVES, "no account is configured")
        assert hold_reason(_task(model="claude-opus-5-5"), settings) is None

    def test_combining_nothing_is_an_error(self) -> None:
        from claude_task_runner.backends.routing import combine

        with pytest.raises(ValueError, match=r"at least one refusal"):
            combine([])
