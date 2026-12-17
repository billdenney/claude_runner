"""``[agent_api]`` and ``[[agents]]`` (ADR-0048 section 4): off by default, timings that
keep a worker's deadline ahead of the supervisor's expiry, and each account served by
one agent at most."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import AgentApiSettings, Settings

from .test_agy_guard import STUB_GUARD

DIGEST = "ab" * 32


def _data(tmp_path: Path, **top: Any) -> dict[str, Any]:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    skills = tmp_path / "skills"
    for name in ("agent-stop-and-ask", "agent-bash-patterns"):
        (skills / name).mkdir(parents=True, exist_ok=True)
        (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
    for name in ("claude-home", "agy-home", "agy2-home"):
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
        {
            "name": "ag2",
            "config_dir": str(tmp_path / "agy2-home"),
            "backend": "agy",
            "linux_user": "agyuser2",
        },
    ]
    data["backends"] = {
        "agy": {
            "enabled": True,
            "git_guard": str(guard),
            "skills_source": str(skills),
            "state_dir": str(tmp_path / "state"),
        }
    }
    data["agent_api"] = {"enabled": True, "cert_file": "/c.pem", "key_file": "/k.pem"}
    data.update(top)
    return data


def _agent(name: str = "picasso", *accounts: str) -> dict[str, Any]:
    return {"name": name, "key_sha256": [DIGEST], "accounts": list(accounts) or ["ag"]}


def test_the_lease_api_is_off_by_default() -> None:
    defaults = AgentApiSettings()
    assert defaults.enabled is False
    assert (defaults.lease_ttl_s, defaults.kill_margin_s, defaults.regrant_grace_s) == (900, 60, 60)
    assert (defaults.renew_interval_s, defaults.max_restarts) == (30, 3)


def test_enabling_it_needs_a_certificate_and_its_key() -> None:
    with pytest.raises(ValidationError, match="needs cert_file and key_file"):
        AgentApiSettings(enabled=True, cert_file="/c.pem")


def test_the_kill_margin_must_be_inside_the_ttl() -> None:
    with pytest.raises(ValidationError, match=r"kill_margin_s .* must be less than lease_ttl_s"):
        AgentApiSettings(lease_ttl_s=60, kill_margin_s=60)


def test_renewals_must_come_before_the_deadline() -> None:
    with pytest.raises(ValidationError, match=r"renew_interval_s .* must be less than"):
        AgentApiSettings(lease_ttl_s=120, kill_margin_s=60, renew_interval_s=60)
    with pytest.raises(ValidationError, match=r"lease_poll_s .* must be less than"):
        AgentApiSettings(lease_ttl_s=120, kill_margin_s=60, renew_interval_s=30, lease_poll_s=60)
    AgentApiSettings(lease_ttl_s=120, kill_margin_s=60, renew_interval_s=30, lease_poll_s=59)


def test_a_pooled_block_name_stands_for_its_pools(tmp_path: Path) -> None:
    settings = Settings.model_validate(_data(tmp_path, agents=[_agent()]))
    pooled = [a.name for a in settings.accounts if a.name.startswith("ag.")]
    assert pooled, "the agy block expands into one account per pool"
    for name in pooled:
        agent = settings.agent_of(name)
        assert agent is not None and agent.name == "picasso"
    assert settings.agent_of("native") is None
    assert settings.agent_of("ag2." + pooled[0].split(".", 1)[1]) is None
    assert settings.agent_of("nobody") is None


def test_agents_need_the_lease_api_on(tmp_path: Path) -> None:
    data = _data(tmp_path, agents=[_agent()])
    data["agent_api"] = {}
    with pytest.raises(ValidationError, match=r"\[\[agents\]\] needs \[agent_api\] enabled"):
        Settings.model_validate(data)


def test_an_account_belongs_to_one_agent(tmp_path: Path) -> None:
    data = _data(tmp_path, agents=[_agent("one", "ag"), _agent("two", "ag")])
    with pytest.raises(ValidationError, match="served by agents 'one' and 'two'"):
        Settings.model_validate(data)


def test_an_agent_must_serve_accounts_that_exist(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="serves 'nope', which is no account"):
        Settings.model_validate(_data(tmp_path, agents=[_agent("one", "nope")]))


def test_claude_accounts_are_not_served_by_agents_yet(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="a claude account"):
        Settings.model_validate(_data(tmp_path, agents=[_agent("one", "native")]))


def test_agent_names_are_unique(tmp_path: Path) -> None:
    data = _data(tmp_path, agents=[_agent("one", "ag"), _agent("one", "ag2")])
    with pytest.raises(ValidationError, match="duplicate agent names"):
        Settings.model_validate(data)


@pytest.mark.parametrize(
    ("digests", "message"),
    [
        ([], "at least 1 item"),
        (["AB" * 32], "64 lowercase hex digits"),
        (["ab" * 31], "64 lowercase hex digits"),
        ([DIGEST, DIGEST], "lists one digest twice"),
        ([DIGEST, "cd" * 32, "ef" * 32], "at most 2 items"),
    ],
)
def test_key_digests_are_checked(tmp_path: Path, digests: list[str], message: str) -> None:
    agent = {"name": "one", "key_sha256": digests, "accounts": ["ag"]}
    with pytest.raises(ValidationError, match=message):
        Settings.model_validate(_data(tmp_path, agents=[agent]))


@pytest.mark.parametrize("name", ["-x", ".x", "a b", "x" * 65, ""])
def test_agent_names_are_shell_safe(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValidationError, match="agent name"):
        Settings.model_validate(_data(tmp_path, agents=[_agent(name, "ag")]))
