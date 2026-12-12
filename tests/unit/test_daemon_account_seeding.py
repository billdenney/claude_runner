"""Tests for v3 snapshot seeding with per-account state.

The daemon's startup path calls ``persist_mod.initial_snapshot(
since=..., account_names=[a.name for a in settings.accounts])`` so the
first tick's snapshot has one ``AccountState`` per configured account.
Without this seeding the snapshot has a single ``"default"`` entry and
the orchestrator's ``choose_account`` rejects every dispatch with
"no state (cold start)".

These tests pin the snapshot-seeding contract without standing up a
full daemon (which needs the global lock and a real UsageSource).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import AccountSettings
from claude_task_runner.queue.store import queue_runtime_dir, todo_dir
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.supervisor import daemon as daemon_mod
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor.daemon import start_daemon
from claude_task_runner.supervisor.states import SupervisorState
from claude_task_runner.usage.models import UsageReading, WindowReading
from claude_task_runner.usage.source import FakeUsageSource


def test_initial_snapshot_seeds_named_accounts() -> None:
    """``account_names=[...]`` produces one ``AccountState`` entry per name."""
    snap = persist_mod.initial_snapshot(
        since=datetime(2026, 5, 21, tzinfo=UTC),
        account_names=["personal", "work"],
    )
    assert sorted(snap.accounts.keys()) == ["personal", "work"]
    for state in snap.accounts.values():
        assert state.state is SupervisorState.NO_READING
        assert state.paused is False


def test_initial_snapshot_defaults_to_legacy_single_account() -> None:
    """Omitting ``account_names`` keeps the v2 behaviour: one "default"."""
    snap = persist_mod.initial_snapshot(since=datetime(2026, 5, 21, tzinfo=UTC))
    assert list(snap.accounts.keys()) == ["default"]


def test_initial_snapshot_explicit_default_only() -> None:
    """``account_names=["default"]`` produces exactly that single entry,
    matching what the loader synthesises for a legacy
    ``[claude].config_dir`` config."""
    snap = persist_mod.initial_snapshot(
        since=datetime(2026, 5, 21, tzinfo=UTC),
        account_names=["default"],
    )
    assert list(snap.accounts.keys()) == ["default"]


# ---------------------------------------------------------------------------
# A snapshot loaded from supervisor.json lacks accounts added since it was written.
# ---------------------------------------------------------------------------


def test_sync_accounts_adds_the_missing_and_drops_the_unconfigured() -> None:
    since = datetime(2026, 5, 21, tzinfo=UTC)
    earlier = datetime(2026, 5, 1, tzinfo=UTC)
    base = persist_mod.initial_snapshot(since=earlier, account_names=["old", "gone"])
    kept = base.accounts["old"].model_copy(update={"last_5h_util_pct": 42.0})
    base = base.model_copy(update={"accounts": {**base.accounts, "old": kept}})

    synced = persist_mod.sync_accounts(base, since=since, account_names=["old", "new"])

    assert list(synced.accounts) == ["old", "new"]
    assert synced.accounts["old"] == kept
    assert synced.accounts["new"].state is SupervisorState.NO_READING
    assert synced.accounts["new"].since == since
    assert synced.accounts["new"].last_capture_at is None
    assert sorted(base.accounts) == ["gone", "old"], "the loaded snapshot is not changed"


def test_sync_accounts_returns_the_snapshot_itself_when_it_already_matches() -> None:
    base = persist_mod.initial_snapshot(
        since=datetime(2026, 5, 1, tzinfo=UTC), account_names=["a", "b"]
    )
    same = persist_mod.sync_accounts(
        base, since=datetime(2026, 5, 21, tzinfo=UTC), account_names=["b", "a"]
    )
    assert same is base


def test_sync_accounts_seeds_every_name_into_an_empty_snapshot() -> None:
    """A v2 snapshot migrates with no per-account entries at all."""
    base = persist_mod.initial_snapshot(since=datetime(2026, 5, 1, tzinfo=UTC), account_names=[])
    synced = persist_mod.sync_accounts(
        base, since=datetime(2026, 5, 21, tzinfo=UTC), account_names=["x", "y"]
    )
    assert sorted(synced.accounts) == ["x", "y"]


def test_sync_accounts_with_nothing_configured_leaves_the_snapshot_alone() -> None:
    """No account names means no configuration to sync to, not a request to drop every entry."""
    base = persist_mod.initial_snapshot(
        since=datetime(2026, 5, 1, tzinfo=UTC), account_names=["default"]
    )
    assert (
        persist_mod.sync_accounts(base, since=datetime(2026, 5, 21, tzinfo=UTC), account_names=[])
        is base
    )


def _reading(captured_at: datetime) -> UsageReading:
    window = WindowReading(
        utilization_pct=10, resets_at_raw="x", resets_at=captured_at + timedelta(hours=5)
    )
    return UsageReading(captured_at=captured_at, five_hour=window, seven_day=window)


def test_a_restart_with_a_new_account_gives_it_an_entry_and_drops_a_removed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``supervisor.json`` written for ``acct1`` and ``removed``, then ``acct1`` and ``acct2``
    configured: the first tick must find an entry for both configured accounts, or the
    round-robin keeps picking the new one, and none may stay for the removed one."""
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    monkeypatch.setattr(
        "claude_task_runner.supervisor.pidfile.global_lock_path", lambda: tmp_path / "lock"
    )
    monkeypatch.setattr(orch_mod, "tick_dispatch", lambda **kw: kw["snapshot"])
    monkeypatch.setattr(fd_mod, "tick_consume", lambda **kw: None)
    monkeypatch.setattr(daemon_mod, "sleep_for_next_poll", lambda **kw: None)

    base = load_settings(None)
    two = base.model_copy(
        update={
            "accounts": [
                AccountSettings(name="acct1", config_dir=str(tmp_path / "c1")),
                AccountSettings(name="acct2", config_dir=str(tmp_path / "c2")),
            ]
        }
    )
    now = datetime(2026, 6, 12, 12, 0, tzinfo=UTC)
    state_path = persist_mod.supervisor_state_path(qd, base.supervisor.state_file)
    persist_mod.write_atomic(
        persist_mod.initial_snapshot(since=now, account_names=["acct1", "removed"]), state_path
    )
    assert sorted(persist_mod.load(state_path).accounts) == ["acct1", "removed"]

    start_daemon(
        queue_dir=qd,
        settings=two,
        source=FakeUsageSource([_reading(now)]),
        pending_count_fn=lambda: 0,
        in_flight_count_fn=lambda: 0,
        clock=FakeClock(now),
        install_signal_handlers=False,
        max_ticks=1,
    )

    assert sorted(persist_mod.load(state_path).accounts) == ["acct1", "acct2"]
