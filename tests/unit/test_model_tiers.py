"""A task asks for a model tier; the queue maps each tier to rows (ADR-0046), and data
rules say which providers may see a task's prompt (ADR-0047 section 4).

The queue has a native claude account and an agy login (two pool accounts), as in
``test_agy_routing``. These tests drive the real resolution, eligibility and routing
code with the supervisor's account states.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from claude_task_runner.backends.base import RefusalCode
from claude_task_runner.backends.routing import (
    Serving,
    SessionRun,
    account_filters,
    account_serving,
    data_rule_notices,
    describe_request_refusal,
    hold_reason,
    is_plain,
    request_refusal,
)
from claude_task_runner.backends.tiers import (
    Ask,
    Request,
    data_rule_refusal,
    resolve_request,
)
from claude_task_runner.clock import FakeClock, RealClock
from claude_task_runner.config.loader import load_defaults, resolve_accounts
from claude_task_runner.config.schema import Settings
from claude_task_runner.doctor.checks import CheckStatus, check_data_rules
from claude_task_runner.queue.schema import DEFAULT_MODEL, Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner.account_dispatch import DispatchChoice, choose_account
from claude_task_runner.supervisor.daemon import start_daemon
from claude_task_runner.supervisor.states import AccountState, SupervisorState
from claude_task_runner.usage.source import FakeUsageSource

from .test_account_pause import T0, _reading
from .test_agy_routing import _settings as _agy_settings
from .test_agy_routing import _state

STRONG = [
    {"backend": "claude", "model": "claude-opus-5-5"},
    {"backend": "agy", "model": "claude-opus-5-5"},
    {"backend": "agy", "model": "gemini-4-neon"},
    {"backend": "agy", "model": "gemini-4-carbon"},
]
STANDARD = [
    {"backend": "claude", "model": "claude-sonnet-5-5"},
    {"backend": "agy", "model": "claude-sonnet-5-5"},
    {"backend": "agy", "model": "gemini-4-hydrogen", "effort": {"high": "xhigh"}},
]
TIERS = {"strong": {"rows": STRONG}, "standard": {"rows": STANDARD}}
EVERYWHERE = {"everywhere": {"providers": ["anthropic", "google", "on-premises"]}}

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
THROTTLED = _state(state=SupervisorState.THROTTLED_5H, util_5h=95)
ALL_OPEN = {"native": _state(util_5h=40), "ag.3p": _state(util_5h=10), "ag.gemini": _state()}


def _tiered(
    tmp_path: Path,
    *,
    tiers: dict[str, Any] | None = None,
    queue: dict[str, Any] | None = None,
    rules: dict[str, Any] | None = None,
    order: list[str] | None = None,
) -> Settings:
    """The two-backend queue with tiers and data rules; by default every provider is
    allowed, so the tests of tiers are not also tests of the default data rule."""
    data = _agy_settings(tmp_path, order=order).model_dump()
    data["model_tiers"] = TIERS if tiers is None else tiers
    data["data_rules"] = EVERYWHERE if rules is None else rules
    data["queue"] = {**data["queue"], "default_data_rule": "everywhere", **(queue or {})}
    if data["queue"]["default_data_rule"] is None:
        del data["queue"]["default_data_rule"]
    return Settings.model_validate(data)


def _task(**fields: Any) -> Task:
    return Task(id="t", title="t", prompt="p", needs_capabilities=[], **fields)


def _route(
    settings: Settings,
    task: Task,
    states: dict[str, AccountState],
    *,
    session: SessionRun | None = None,
) -> DispatchChoice:
    accounts = {a.name: a for a in resolve_accounts(settings).accounts}
    serves, rank = account_filters(task, settings, session=session)
    return choose_account(
        task=task,
        accounts=accounts,
        account_states=states,
        in_flight=[],
        affined_account=session.account if session is not None else None,
        serves=serves,
        rank=rank,
    )


def _serving(settings: Settings, task: Task, account: str, **kwargs: Any) -> Serving:
    served = account_serving(task, account, settings, **kwargs)
    assert isinstance(served, Serving), served
    return served


class TestWhatATaskAsksFor:
    """ADR-0046 section 2: the first of these that applies wins."""

    def _request(self, settings: Settings, **fields: Any) -> Request:
        got = resolve_request(_task(**fields), settings)
        assert isinstance(got, Request), got
        return got

    def test_a_pinned_model_wins_over_its_tier_and_its_mapping(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {"claude-opus-5-5": "strong"}})
        got = self._request(settings, model="claude-opus-5-5", pin_model=True, tier="standard")
        assert got == Request(tier=None, asks=(Ask("claude-opus-5-5", "medium"),))

    def test_the_tier_wins_over_the_model(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {"claude-opus-5-5": "strong"}})
        got = self._request(settings, model="claude-opus-5-5", tier="standard")
        assert got.tier == "standard"

    def test_a_mapped_model_stands_for_its_tier(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {"claude-opus-5-5": "strong"}})
        got = self._request(settings, model="claude-opus-5-5", effort="high")
        assert got == Request(
            tier="strong",
            asks=(
                Ask("claude-opus-5-5", "high", "claude", 0),
                Ask("claude-opus-5-5", "high", "agy", 1),
                Ask("gemini-4-neon", "high", "agy", 2),
                Ask("gemini-4-carbon", "high", "agy", 3),
            ),
        )

    def test_a_model_the_map_does_not_name_runs_as_written(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {"claude-opus-5-5": "strong"}})
        got = self._request(settings, model="claude-sonnet-5-5", effort="low")
        assert got == Request(tier=None, asks=(Ask("claude-sonnet-5-5", "low"),))

    def test_no_model_and_no_tier_is_the_default_tier(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"default_tier": "standard"})
        assert self._request(settings).tier == "standard"

    def test_with_no_default_tier_it_is_the_default_model(self, tmp_path: Path) -> None:
        got = self._request(_tiered(tmp_path))
        assert got == Request(tier=None, asks=(Ask(DEFAULT_MODEL, "medium"),))

    def test_with_no_default_tier_the_default_model_is_mapped_like_a_named_one(
        self, tmp_path: Path
    ) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {DEFAULT_MODEL: "strong"}})
        assert self._request(settings).tier == "strong"
        assert self._request(settings, model=DEFAULT_MODEL).tier == "strong"

    def test_the_default_tier_wins_over_the_default_model_s_mapping(self, tmp_path: Path) -> None:
        settings = _tiered(
            tmp_path,
            queue={"model_as_tier": {DEFAULT_MODEL: "strong"}, "default_tier": "standard"},
        )
        assert self._request(settings).tier == "standard"

    @pytest.mark.parametrize(
        ("fields", "match"),
        [
            ({"model": ""}, "model"),
            ({"tier": ""}, "tier"),
            ({"data_rules": [""]}, "data_rules"),
        ],
    )
    def test_an_empty_name_is_refused(self, fields: dict[str, Any], match: str) -> None:
        with pytest.raises(ValidationError, match=match):
            _task(**fields)

    def test_a_row_maps_the_effort_it_names_and_passes_the_rest(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path)
        high = self._request(settings, tier="standard", effort="high")
        low = self._request(settings, tier="standard", effort="low")
        assert [a.effort for a in high.asks] == ["high", "high", "xhigh"]
        assert [a.effort for a in low.asks] == ["low", "low", "low"]

    def test_a_tier_nothing_defines_is_refused_with_its_name_and_where_it_came_from(
        self, tmp_path: Path
    ) -> None:
        got = resolve_request(_task(tier="strng"), _tiered(tmp_path))
        assert not isinstance(got, Request)
        assert got.code is RefusalCode.TIER_UNDEFINED
        assert got.detail == (
            "task t asks for tier 'strng' (the task's tier), which no [model_tiers.<name>] "
            "defines (the tiers: standard, strong)"
        )

    def test_a_pin_needs_a_model(self) -> None:
        with pytest.raises(ValidationError, match="pin_model: true needs a model to pin"):
            _task(pin_model=True)

    def test_the_new_fields_are_left_out_of_the_yaml_while_unset(self) -> None:
        from claude_task_runner.queue.store import _model_to_yaml_dict

        written = _model_to_yaml_dict(_task())
        assert {"model", "tier", "pin_model", "data_rules"}.isdisjoint(written)
        assert _model_to_yaml_dict(_task(tier="strong"))["tier"] == "strong"


class TestDataRules:
    """ADR-0047 section 4: an account may take a task only when every rule allows its
    provider; with no rule anywhere, anthropic only."""

    def test_with_no_rule_only_anthropic_may_see_the_prompt(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, rules={}, queue={"default_data_rule": None})
        assert data_rule_refusal(_task(), "anthropic", settings) is None
        refused = data_rule_refusal(_task(), "google", settings)
        assert refused is not None and refused.code is RefusalCode.DATA_RULE_REFUSED
        assert refused.detail == (
            "the prompt of task t has no data rule and [queue].default_data_rule is unset, "
            "so it may go to anthropic only, not google"
        )

    def test_the_default_rule_applies_to_a_task_that_names_none(self, tmp_path: Path) -> None:
        settings = _tiered(
            tmp_path,
            rules={"cloud": {"providers": ["anthropic", "google"]}},
            queue={"default_data_rule": "cloud"},
        )
        assert data_rule_refusal(_task(), "google", settings) is None
        assert data_rule_refusal(_task(), "on-premises", settings) is not None

    def test_every_rule_the_task_names_must_allow_the_provider(self, tmp_path: Path) -> None:
        settings = _tiered(
            tmp_path,
            rules={
                **EVERYWHERE,
                "confidential": {"providers": ["on-premises"]},
            },
        )
        task = _task(data_rules=["everywhere", "confidential"])
        refused = data_rule_refusal(task, "anthropic", settings)
        assert refused is not None
        assert refused.detail == (
            "data rule 'confidential' on the prompt of task t does not allow provider "
            "'anthropic' (it allows: on-premises)"
        )
        assert data_rule_refusal(task, "on-premises", settings) is None

    def test_a_rule_nothing_defines_allows_no_provider(self, tmp_path: Path) -> None:
        refused = data_rule_refusal(_task(data_rules=["nope"]), "anthropic", _tiered(tmp_path))
        assert refused is not None and refused.code is RefusalCode.DATA_RULE_REFUSED
        assert "data rule 'nope' on the prompt of task t is not defined" in refused.detail

    def test_routing_keeps_a_task_off_a_provider_its_rule_refuses(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, rules={}, queue={"default_data_rule": None})
        states = {**ALL_OPEN, "native": THROTTLED}
        choice = _route(settings, _task(tier="strong"), states)
        assert choice.account is None
        assert "ag.3p: cannot take this task: data_rule_refused: " in choice.reason


class TestTheSettings:
    def _data(self, tmp_path: Path, **top: Any) -> dict[str, Any]:
        data = _agy_settings(tmp_path).model_dump()
        data.update(top)
        return data

    def test_a_queue_without_tiers_or_rules_loads_as_before(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}]
        settings = Settings.model_validate(data)
        assert (settings.model_tiers, settings.data_rules) == ({}, {})
        queue = settings.queue
        assert (queue.model_as_tier, queue.default_tier, queue.default_data_rule) == (
            {},
            None,
            None,
        )

    @pytest.mark.parametrize(
        ("queue", "message"),
        [
            (
                {"model_as_tier": {"claude-opus-5-5": "strng"}},
                "[queue].model_as_tier maps 'claude-opus-5-5' to tier 'strng', which no "
                "[model_tiers.<name>] defines (the tiers: standard, strong)",
            ),
            (
                {"default_tier": "strng"},
                "[queue].default_tier = 'strng' names no [model_tiers.<name>] "
                "(the tiers: standard, strong)",
            ),
            (
                {"default_data_rule": "nope"},
                "[queue].default_data_rule = 'nope' names no [data_rules.<name>] "
                "(the rules: everywhere)",
            ),
        ],
    )
    def test_the_queue_table_names_only_what_is_defined(
        self, tmp_path: Path, queue: dict[str, Any], message: str
    ) -> None:
        data = self._data(tmp_path, model_tiers=TIERS, data_rules=EVERYWHERE)
        data["queue"] = {**data["queue"], **queue}
        with pytest.raises(ValidationError) as exc_info:
            Settings.model_validate(data)
        assert message in str(exc_info.value)

    def test_a_row_names_a_registered_backend(self, tmp_path: Path) -> None:
        tiers = {"local": {"rows": [{"backend": "agyy", "model": "m"}]}}
        with pytest.raises(ValidationError, match=r"\[model_tiers.local\] row 1: backend 'agyy'"):
            Settings.model_validate(self._data(tmp_path, model_tiers=tiers))

    def test_a_tier_has_at_least_one_row(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="rows"):
            Settings.model_validate(self._data(tmp_path, model_tiers={"empty": {"rows": []}}))


class TestWhichRowServes:
    """ADR-0046 section 3: backend_order group, then row order, then utilisation."""

    def test_the_first_row_wins_while_its_account_can_take_the_task(self, tmp_path: Path) -> None:
        assert _route(_tiered(tmp_path), _task(tier="strong"), ALL_OPEN).account == "native"

    def test_the_next_row_before_a_less_utilised_later_one(self, tmp_path: Path) -> None:
        states = {**ALL_OPEN, "native": THROTTLED}
        choice = _route(_tiered(tmp_path), _task(tier="strong"), states)
        assert choice.account == "ag.3p"  # Opus through agy, not Neon on the idler pool

    def test_a_gemini_row_once_the_claude_pools_cannot(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path)
        states = {**ALL_OPEN, "native": THROTTLED, "ag.3p": THROTTLED}
        assert _route(settings, _task(tier="strong"), states).account == "ag.gemini"
        served = _serving(settings, _task(tier="strong", effort="high"), "ag.gemini")
        assert (served.tier, served.ask, served.resolution.pool) == (
            "strong",
            Ask("gemini-4-neon", "high", "agy", 2),
            "gemini",
        )

    def test_the_backend_order_groups_before_rows(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, order=["agy", "claude"])
        assert _route(settings, _task(tier="strong"), ALL_OPEN).account == "ag.3p"

    def test_a_tier_ordered_by_utilisation_takes_the_least_used_account(
        self, tmp_path: Path
    ) -> None:
        # native (row 1) is at 40%, ag.3p (row 2) at 10%, ag.gemini (rows 3-4) at 0%.
        tiers = {"strong": {"rows": STRONG, "order": "utilisation"}}
        settings = _tiered(tmp_path, tiers=tiers)
        assert _route(settings, _task(tier="strong"), ALL_OPEN).account == "ag.gemini"
        served = _serving(settings, _task(tier="strong"), "ag.gemini")
        assert served.ask == Ask("gemini-4-neon", "medium", "agy", 2)

    def test_a_tier_ordered_by_utilisation_keeps_the_backend_order_groups(
        self, tmp_path: Path
    ) -> None:
        tiers = {"strong": {"rows": STRONG, "order": "utilisation"}}
        settings = _tiered(tmp_path, tiers=tiers, order=["claude", "agy"])
        assert _route(settings, _task(tier="strong"), ALL_OPEN).account == "native"

    def test_a_tier_order_other_than_rows_or_utilisation_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="order"):
            _tiered(tmp_path, tiers={"strong": {"rows": STRONG, "order": "random"}})

    def test_a_row_the_backend_cannot_run_at_the_mapped_effort_is_passed_over(
        self, tmp_path: Path
    ) -> None:
        # Carbon has no xhigh; Neon does, so the gemini account serves Neon.
        tiers = {
            "strong": {
                "rows": [
                    {"backend": "agy", "model": "gemini-4-carbon", "effort": {"high": "xhigh"}},
                    {"backend": "agy", "model": "gemini-4-neon", "effort": {"high": "xhigh"}},
                ]
            }
        }
        served = _serving(
            _tiered(tmp_path, tiers=tiers), _task(tier="strong", effort="high"), "ag.gemini"
        )
        assert (served.ask.model, served.ask.effort) == ("gemini-4-neon", "xhigh")

    def test_the_effort_map_of_a_row_reaches_the_backend(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path)
        served = _serving(settings, _task(tier="standard", effort="high"), "ag.gemini")
        assert (served.ask.model, served.resolution.effort) == ("gemini-4-hydrogen", "xhigh")

    def test_an_account_with_no_row_for_its_backend_is_refused(self, tmp_path: Path) -> None:
        tiers = {"top": {"rows": [{"backend": "claude", "model": "claude-opus-5-5"}]}}
        refused = account_serving(_task(tier="top"), "ag.3p", _tiered(tmp_path, tiers=tiers))
        assert not isinstance(refused, Serving)
        assert refused.detail == "tier 'top' has no row for the agy backend"


class TestExistingTasks:
    """Every task in the nlmixr2lib queue names claude-opus-5-5 or claude-sonnet-5-5."""

    def test_an_opus_task_reaches_the_gemini_pool_through_the_map(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {"claude-opus-5-5": "strong"}})
        states = {**ALL_OPEN, "native": THROTTLED, "ag.3p": THROTTLED}
        assert _route(settings, _task(model="claude-opus-5-5"), states).account == "ag.gemini"

    def test_without_the_map_it_never_does(self, tmp_path: Path) -> None:
        states = {**ALL_OPEN, "native": THROTTLED, "ag.3p": THROTTLED}
        choice = _route(_tiered(tmp_path), _task(model="claude-opus-5-5"), states)
        assert choice.account is None
        assert "draws on quota pool '3p', this account's pool is 'gemini'" in choice.reason

    def test_a_pinned_one_never_does_whatever_the_map(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"model_as_tier": {"claude-opus-5-5": "strong"}})
        states = {**ALL_OPEN, "native": THROTTLED, "ag.3p": THROTTLED}
        task = _task(model="claude-opus-5-5", pin_model=True)
        assert _route(settings, task, states).account is None

    def test_on_a_queue_of_claude_accounts_it_is_routed_as_before(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}]
        settings = Settings.model_validate(data)
        task = _task(model="claude-opus-5-5")
        assert is_plain(task, settings)
        assert account_filters(task, settings) == (None, None)

    def test_a_tier_on_a_queue_of_claude_accounts_gets_a_filter(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}]
        data["model_tiers"] = TIERS
        settings = Settings.model_validate(data)
        assert not is_plain(_task(tier="strong"), settings)
        serves, rank = account_filters(_task(tier="strong"), settings)
        assert serves is not None and rank is not None


class TestASessionStaysOnItsModel:
    """ADR-0046 section 4."""

    def test_it_resumes_with_the_row_that_made_it(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path)
        session = SessionRun("ag.gemini", "gemini-4-carbon", "medium")
        served = _serving(settings, _task(tier="strong"), "ag.gemini", session=session)
        assert served.ask.model == "gemini-4-carbon"  # not Neon, the gemini pool's first row

    def test_it_waits_for_its_account_rather_than_moving(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path)
        session = SessionRun("ag.gemini", "gemini-4-carbon", "medium")
        states = {**ALL_OPEN, "ag.gemini": THROTTLED}
        choice = _route(settings, _task(tier="strong"), states, session=session)
        assert choice.account is None
        assert "session affinity blocks dispatch" in choice.reason

    def test_a_model_the_tier_no_longer_has_is_refused(self, tmp_path: Path) -> None:
        tiers = {"strong": {"rows": [{"backend": "agy", "model": "gemini-4-neon"}]}}
        session = SessionRun("ag.gemini", "gemini-4-carbon", "medium")
        refused = account_serving(
            _task(tier="strong"), "ag.gemini", _tiered(tmp_path, tiers=tiers), session=session
        )
        assert not isinstance(refused, Serving)
        assert refused.detail == (
            "the task's session ran model 'gemini-4-carbon' at effort 'medium', which tier "
            "'strong' no longer offers on the agy backend; it resumes only with that model "
            "and effort, or starts fresh once its affinity expires"
        )

    def test_a_session_from_before_the_model_was_recorded_takes_the_first_row(
        self, tmp_path: Path
    ) -> None:
        session = SessionRun("ag.gemini", None, None)
        served = _serving(_tiered(tmp_path), _task(tier="strong"), "ag.gemini", session=session)
        assert served.ask.model == "gemini-4-neon"

    def test_a_task_that_asks_for_one_model_resumes_with_its_effort_now(
        self, tmp_path: Path
    ) -> None:
        session = SessionRun("native", "claude-opus-5-5", "medium")
        task = _task(model="claude-opus-5-5", effort="high")
        served = _serving(_tiered(tmp_path), task, "native", session=session)
        assert (served.ask.model, served.ask.effort) == ("claude-opus-5-5", "high")

    def test_the_state_says_which_run_made_the_session(self) -> None:
        state = TaskState(
            task_id="t",
            session_id="s",
            session_account="ag.gemini",
            session_backend="agy",
            session_model="gemini-4-neon",
            session_effort="high",
        )
        assert SessionRun.of(state) == SessionRun("ag.gemini", "gemini-4-neon", "high")
        assert SessionRun.of(TaskState(task_id="t")) is None


class TestHoldsAndChecks:
    """The selector parks, ``queue add`` refuses (ADR-0046 section 2)."""

    def test_an_undefined_tier_is_held_by_its_code(self, tmp_path: Path) -> None:
        assert hold_reason(_task(tier="strng"), _tiered(tmp_path)) == (
            "no backend can serve this task: tier_undefined: task t asks for tier 'strng' "
            "(the task's tier), which no [model_tiers.<name>] defines "
            "(the tiers: standard, strong)"
        )

    def test_a_tier_no_row_of_which_is_served_is_held_naming_each_row(self, tmp_path: Path) -> None:
        tiers = {
            "rare": {
                "rows": [
                    {"backend": "claude", "model": "claude-unknown-1"},
                    {"backend": "agy", "model": "claude-unknown-1"},
                ]
            }
        }
        reason = hold_reason(_task(tier="rare"), _tiered(tmp_path, tiers=tiers))
        assert reason is not None
        assert reason.startswith(
            "no backend can serve this task: tier_unserved: no row of tier 'rare' is served: "
            "row 1 ('claude-unknown-1' at effort 'medium' on claude): "
        )
        assert "row 2 ('claude-unknown-1' at effort 'medium' on agy): " in reason

    def test_a_row_of_a_backend_no_account_uses_is_unserved(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "a", "config_dir": ""}]
        data["model_tiers"] = {"g": {"rows": [{"backend": "agy", "model": "gemini-4-neon"}]}}
        refused = request_refusal(_task(tier="g"), Settings.model_validate(data))
        assert refused is not None and refused.code is RefusalCode.TIER_UNSERVED
        assert refused.detail == (
            "no row of tier 'g' is served: row 1 ('gemini-4-neon' at effort 'medium' on agy): "
            "no_account_serves: no account uses the agy backend"
        )

    def test_a_row_served_on_a_pool_no_account_draws_on_is_unserved(self, tmp_path: Path) -> None:
        settings = _tiered(
            tmp_path, tiers={"g": {"rows": [{"backend": "agy", "model": "gemini-4-neon"}]}}
        )
        only_3p = [a for a in settings.accounts if a.name != "ag.gemini"]
        settings = settings.model_copy(update={"accounts": only_3p})
        refused = request_refusal(_task(tier="g"), settings)
        assert refused is not None and refused.code is RefusalCode.TIER_UNSERVED
        assert refused.detail.startswith(
            "no row of tier 'g' is served: row 1 ('gemini-4-neon' at effort 'medium' on agy): "
            "no_account_serves: model 'gemini-4-neon' draws on quota pool 'gemini', which no "
            "agy account draws on"
        )

    def test_a_served_tier_is_admitted(self, tmp_path: Path) -> None:
        assert hold_reason(_task(tier="strong"), _tiered(tmp_path)) is None
        assert request_refusal(_task(tier="strong"), _tiered(tmp_path)) is None

    def test_a_model_no_backend_serves_keeps_the_effort_text(self, tmp_path: Path) -> None:
        refused = request_refusal(_task(model="claude-opus-5-5", effort="nope"), _tiered(tmp_path))
        assert refused is not None
        assert describe_request_refusal(refused).startswith("invalid effort: ")

    def test_an_undefined_data_rule_is_refused_before_dispatch(self, tmp_path: Path) -> None:
        refused = request_refusal(_task(data_rules=["nope"]), _tiered(tmp_path))
        assert refused is not None
        assert describe_request_refusal(refused).startswith("data_rule_refused: data rule 'nope'")


CLAUDE_TIERS = {"standard": {"rows": [{"backend": "claude", "model": "claude-sonnet-5"}]}}
"""A tier a queue of claude accounts serves with the package's ``[effort_levels]``."""


def _claude_queue(**top: Any) -> Settings:
    data = load_defaults()
    data["accounts"] = [{"name": "a", "config_dir": ""}]
    data.update(top)
    return Settings.model_validate(data)


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _queued(queue_dir: Path, **fields: Any) -> Task:
    task = Task(id="t1", title="t", prompt="p", **fields)
    write_task_atomic(task, task_path_for(queue_dir, task.id))
    return task


def _tick(queue_dir: Path, settings: Settings) -> list[str]:
    admitted = orch_mod._eligible_candidates(
        queue_dir,
        [],
        set(),
        effort_levels=settings.effort_levels,
        servable=orch_mod._servable_by(settings, queue_dir=queue_dir, now=NOW),
        now=NOW,
    )
    return [t.id for t in admitted]


class TestTheSelector:
    def test_an_undefined_tier_parks_until_the_settings_define_it(self, queue_dir: Path) -> None:
        _queued(queue_dir, tier="standard")
        assert _tick(queue_dir, _claude_queue()) == []
        parked = load_state(state_path_for(queue_dir, "t1"))
        assert parked.status == "deferred"
        assert parked.deferred_reason is not None
        assert parked.deferred_reason.startswith(
            "no backend can serve this task: tier_undefined: task t1 asks for tier 'standard'"
        )

        assert _tick(queue_dir, _claude_queue(model_tiers=CLAUDE_TIERS)) == ["t1"]
        released = load_state(state_path_for(queue_dir, "t1"))
        assert (released.status, released.deferred_reason) == ("pending", None)

    def test_a_tier_of_rows_no_account_serves_parks_as_unserved(self, queue_dir: Path) -> None:
        _queued(queue_dir, tier="g")
        tiers = {"g": {"rows": [{"backend": "agy", "model": "gemini-4-neon"}]}}
        assert _tick(queue_dir, _claude_queue(model_tiers=tiers)) == []
        reason = load_state(state_path_for(queue_dir, "t1")).deferred_reason
        assert reason is not None
        assert reason.startswith("no backend can serve this task: tier_unserved: ")

    def test_an_unserved_tier_is_released_once_a_row_is_served(self, queue_dir: Path) -> None:
        _queued(queue_dir, tier="standard")
        unserved = {"standard": {"rows": [{"backend": "agy", "model": "gemini-4-neon"}]}}
        assert _tick(queue_dir, _claude_queue(model_tiers=unserved)) == []
        assert load_state(state_path_for(queue_dir, "t1")).status == "deferred"

        assert _tick(queue_dir, _claude_queue(model_tiers=CLAUDE_TIERS)) == ["t1"]
        released = load_state(state_path_for(queue_dir, "t1"))
        assert (released.status, released.deferred_reason) == ("pending", None)

    def test_a_rule_that_refuses_anthropic_parks_on_a_claude_queue(self, queue_dir: Path) -> None:
        _queued(queue_dir, data_rules=["confidential"])
        settings = _claude_queue(data_rules={"confidential": {"providers": ["on-premises"]}})
        assert _tick(queue_dir, settings) == []
        assert load_state(state_path_for(queue_dir, "t1")).deferred_reason == (
            "no backend can serve this task: a: data rule 'confidential' on the prompt of task t1 "
            "does not allow provider 'anthropic' (it allows: on-premises)"
        )


class TestTheSpawnUsesTheRow:
    """The dispatch backstop passes the row the account serves to the dispatcher."""

    def _asked(
        self,
        queue_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        task: Task,
    ) -> Serving:
        settings = _claude_queue(model_tiers=CLAUDE_TIERS)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(dispatcher_mod, "dispatch", lambda **kw: calls.append(kw))
        orch_mod._dispatch_one_safely(
            task, queue_dir, settings, RealClock(), "claude", str(queue_dir), None, "a"
        )
        [call] = calls
        asked = call["asked"]
        assert isinstance(asked, Serving)
        assert call["resolution"] == asked.resolution
        return asked

    def test_the_first_row_of_the_account_s_backend(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = self._asked(queue_dir, monkeypatch, _queued(queue_dir, tier="standard"))
        assert (asked.tier, asked.ask.model, asked.ask.effort) == (
            "standard",
            "claude-sonnet-5",
            "medium",
        )

    def test_the_row_of_the_session_on_this_account(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tiers = {
            "two": {
                "rows": [
                    {"backend": "claude", "model": "claude-opus-5-5"},
                    {"backend": "claude", "model": "claude-sonnet-5"},
                ]
            }
        }
        settings = _claude_queue(model_tiers=tiers)
        task = _queued(queue_dir, tier="two")
        write_state_atomic(
            TaskState(
                task_id="t1",
                status="failed",
                session_id="s",
                session_account="a",
                session_model="claude-sonnet-5",
                session_effort="medium",
            ),
            state_path_for(queue_dir, "t1"),
        )
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(dispatcher_mod, "dispatch", lambda **kw: calls.append(kw))
        orch_mod._dispatch_one_safely(
            task, queue_dir, settings, RealClock(), "claude", str(queue_dir), None, "a"
        )
        [call] = calls
        assert call["asked"].ask.model == "claude-sonnet-5"

    def test_a_task_that_asks_for_one_model_is_asked_for_it(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = self._asked(queue_dir, monkeypatch, _queued(queue_dir))
        assert (asked.tier, asked.ask.model, asked.backend) == (None, DEFAULT_MODEL, "claude")


class TestTheDefaultRuleIsNeverSilent:
    """An account its provider's default keeps from tasks is reported by the doctor,
    at supervisor start, and in the hold that names it."""

    def test_with_no_default_every_agy_account_is_named_with_the_keys(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, rules={}, queue={"default_data_rule": None})
        assert data_rule_notices(settings) == [
            "account(s) ag.3p, ag.gemini (provider google) get no task at all, since no "
            "[data_rules.<name>] allows it: [queue].default_data_rule is unset, so a task "
            "with no data rule may go to anthropic only. To let them take tasks, add a "
            "[data_rules.<name>] whose providers include 'google' and set "
            '[queue].default_data_rule = "<name>"'
        ]

    def test_a_rule_that_allows_the_provider_is_named(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, queue={"default_data_rule": None})
        [notice] = data_rule_notices(settings)
        assert notice.startswith(
            "account(s) ag.3p, ag.gemini (provider google) get only a task that names a data "
            "rule allowing it (everywhere): [queue].default_data_rule is unset"
        )

    def test_a_default_that_allows_every_provider_has_nothing_to_say(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path)
        assert data_rule_notices(settings) == []
        assert check_data_rules(settings).status is CheckStatus.PASS

    def test_a_default_rule_that_leaves_a_provider_out_is_named(self, tmp_path: Path) -> None:
        settings = _tiered(
            tmp_path,
            rules={"anthropic_only": {"providers": ["anthropic"]}},
            queue={"default_data_rule": "anthropic_only"},
        )
        [notice] = data_rule_notices(settings)
        assert "[queue].default_data_rule = 'anthropic_only' does not allow it" in notice

    def test_the_doctor_warns_with_the_notice(self, tmp_path: Path) -> None:
        settings = _tiered(tmp_path, rules={}, queue={"default_data_rule": None})
        got = check_data_rules(settings)
        assert (got.name, got.status) == ("data_rules", CheckStatus.WARN)
        assert got.remediation == data_rule_notices(settings)[0]

    def test_the_supervisor_logs_it_at_start(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        private_global_lock: Path,
    ) -> None:
        settings = _tiered(tmp_path, rules={}, queue={"default_data_rule": None})
        qd = tmp_path / "q"
        qd.mkdir()
        queue_runtime_dir(qd)
        todo_dir(qd)
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.supervisor.daemon"):
            start_daemon(
                queue_dir=qd,
                settings=settings,
                source=FakeUsageSource([_reading(T0)]),
                pending_count_fn=lambda: 0,
                in_flight_count_fn=lambda: 0,
                clock=FakeClock(NOW),
                install_signal_handlers=False,
                max_ticks=0,
            )
        assert f"data rules: {data_rule_notices(settings)[0]}" in caplog.messages

    def test_a_lone_account_a_rule_refuses_is_named_in_the_hold(self) -> None:
        settings = _claude_queue(data_rules={"confidential": {"providers": ["on-premises"]}})
        assert hold_reason(_task(data_rules=["confidential"]), settings) == (
            "no backend can serve this task: a: data rule 'confidential' on the prompt of "
            "task t does not allow provider 'anthropic' (it allows: on-premises)"
        )


class TestStateFilesAcrossTheUpgrade:
    """State and run records gained fields with ADR-0046; a file from before reads as
    before, and one written now carries a version an older runner refuses by name."""

    _V2 = (
        "schema_version: 2\n"
        "task_id: t\n"
        "status: failed\n"
        "session_id: s\n"
        "session_account: a\n"
        "attempts: 1\n"
        "runs:\n"
        "- schema_version: 2\n"
        "  attempt: 1\n"
        "  started_at: '2026-12-01T00:00:00Z'\n"
        "  finished_at: '2026-12-01T00:01:00Z'\n"
        "  stop_reason: error\n"
        "  duration_s: 60.0\n"
        "  account: a\n"
    )

    def test_a_file_without_the_new_keys_reads_with_none_set(self, tmp_path: Path) -> None:
        path = tmp_path / "t.yaml"
        path.write_text(self._V2)
        state = load_state(path)
        assert (state.tier, state.model, state.effort) == (None, None, None)
        assert (state.session_backend, state.session_model, state.session_effort) == (
            None,
            None,
            None,
        )
        (run,) = state.runs
        assert (run.tier, run.backend, run.model, run.effort) == (None, None, None, None)

    def test_it_is_written_back_as_version_3_without_the_unset_keys(self, tmp_path: Path) -> None:
        import yaml

        path = tmp_path / "t.yaml"
        path.write_text(self._V2)
        write_state_atomic(load_state(path), path)
        written = yaml.safe_load(path.read_text())
        assert written["schema_version"] == 3
        assert written["runs"][0]["schema_version"] == 3
        new_keys = {"tier", "model", "effort", "session_backend", "session_model"}
        assert new_keys.isdisjoint(written)
        assert {"tier", "backend", "model", "effort"}.isdisjoint(written["runs"][0])

    def test_a_file_from_a_newer_runner_is_refused_by_its_version(self, tmp_path: Path) -> None:
        from claude_task_runner.queue.store import QueueSchemaError

        path = tmp_path / "t.yaml"
        path.write_text("schema_version: 4\ntask_id: t\n")
        with pytest.raises(
            QueueSchemaError, match="schema_version=4 was written by a newer runner"
        ):
            load_state(path)

    def test_without_session_clears_every_session_field(self) -> None:
        state = TaskState(
            task_id="t",
            session_id="s",
            session_account="a",
            session_backend="claude",
            session_model="m",
            session_effort="high",
            resume_attempts=2,
            model="m",
        )
        cleared = state.without_session()
        assert [getattr(cleared, f) for f in TaskState.SESSION_FIELDS] == [None] * 5
        assert cleared.resume_attempts == 0
        assert cleared.model == "m"


class TestASessionFromBeforeTheUpgrade:
    """A session made before the runner recorded its model learns it on its first
    resume, so a tiered task then stays on that model (ADR-0046 section 4)."""

    def _finalize(self, prior: TaskState, session_id: str | None) -> TaskState:
        from claude_task_runner.queue.schema import RunRecord
        from claude_task_runner.runner.dispatcher import _finalize_state
        from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
        from claude_task_runner.runner.stream import StreamSummary

        run = RunRecord(
            attempt=2,
            started_at=NOW,
            finished_at=NOW,
            stop_reason="end_turn",
            duration_s=1.0,
            account="a",
            pid=4242,
        )
        plan = SpawnPlan(
            strategy=ResumeStrategy.RESUME, session_id="s", prompt="go on", extra_args=[]
        )
        state, _ = _finalize_state(
            prior=prior,
            plan=plan,
            run=run,
            summary=StreamSummary(session_id=session_id),
            cap_violation=None,
        )
        return state

    def _prior(self) -> TaskState:
        return TaskState(
            task_id="t",
            status="running",
            session_id="s",
            session_account="a",
            backend="claude",
            tier="standard",
            model="claude-sonnet-5",
            effort="high",
        )

    def test_its_first_resume_records_the_model_that_resumed_it(self) -> None:
        state = self._finalize(self._prior(), "s")
        assert (state.session_backend, state.session_model, state.session_effort) == (
            "claude",
            "claude-sonnet-5",
            "high",
        )

    def test_a_run_that_did_not_resume_it_records_nothing(self) -> None:
        state = self._finalize(self._prior(), None)
        assert (state.session_backend, state.session_model, state.session_effort) == (
            None,
            None,
            None,
        )
