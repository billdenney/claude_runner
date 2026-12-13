"""Tests for the ``claude-task-runner account`` CLI subcommands.

Covers:
* ``account list``: reports resolved per-account policy + observed
  state (max_concurrency, bands, 5h util, in-flight count). Defaults
  apply when ``runner-account.toml`` is absent.
* ``account pause`` / ``account resume``: create / remove the account's
  pause marker and never write ``supervisor.json``, which a running
  supervisor rewrites from memory every tick; idempotent when already in
  the requested state; refuses unknown account names.
* ``account list`` reports ``paused`` from the markers, not from the
  snapshot's copy of the flag.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from claude_task_runner.cli import app
from claude_task_runner.supervisor import account_pause
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor.states import (
    AccountState,
    InFlightRecord,
    SupervisorSnapshot,
    SupervisorState,
)

LOGIN_REJECTED = "OAuth bearer rejected by https://api.anthropic.com/v1/messages (HTTP 401)"
"""The API source's message for a rejected login, as a supervisor records it."""


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _write_queue_config(
    dir_: Path,
    *,
    accounts: list[tuple[str, str, str | None]],
) -> Path:
    """Write a claude_runner.toml in ``dir_`` with the given (name, config_dir, linux_user) tuples."""
    # An account that runs as another user is read through the API source (the TTY
    # capture is refused for it).
    lines: list[str] = (
        ["[usage]", 'source = "api"', ""] if any(a[2] is not None for a in accounts) else []
    )
    for name, config_dir, linux_user in accounts:
        lines.append("[[accounts]]")
        lines.append(f'name = "{name}"')
        lines.append(f'config_dir = "{config_dir}"')
        if linux_user is not None:
            lines.append(f'linux_user = "{linux_user}"')
        lines.append("")
    path = dir_ / "claude_runner.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _seed_snapshot(
    queue_dir: Path,
    *,
    accounts: dict[str, AccountState],
    in_flight: list[InFlightRecord] | None = None,
) -> Path:
    """Write a v3 supervisor.json under ``queue_dir/.claude_task_runner``."""
    runtime = queue_dir / ".claude_task_runner"
    runtime.mkdir(parents=True, exist_ok=True)
    snap = SupervisorSnapshot(
        state=SupervisorState.IDLE,
        since=datetime(2026, 5, 21, tzinfo=UTC),
        accounts=accounts,
        in_flight=in_flight or [],
    )
    path = persist_mod.supervisor_state_path(queue_dir)
    persist_mod.write_atomic(snap, path)
    return path


class TestAccountList:
    def test_no_supervisor_snapshot_defaults_only(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", str(cfg_dir), None)])
        result = runner.invoke(
            app,
            [
                "account",
                "list",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        rows = payload["accounts"]
        assert len(rows) == 1
        assert rows[0]["name"] == "personal"
        assert rows[0]["max_concurrency"] == 1  # default
        assert rows[0]["state"] is None  # no snapshot
        assert rows[0]["in_flight_count"] == 0

    def test_auto_discovers_queue_config_when_config_flag_omitted(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """Regression: ``account list --queue <dir>`` without ``--config`` must
        pick up ``<dir>/claude_runner.toml`` instead of silently falling back
        to package defaults.

        Bug history: pre-fix, the operator-friendly invocation
        ``claude-task-runner account list --queue <q> --json`` returned only
        the synthesised ``"default"`` placeholder account, ignoring the real
        ``[[accounts]]`` declarations sitting at ``<q>/claude_runner.toml``.
        Operators (and the runner-status skill) had to know to pass
        ``--config <q>/claude_runner.toml`` explicitly to see real state —
        easy to forget; the supervisor itself always passes ``--config``.
        """
        cfg_dir_personal = tmp_path / "personal"
        cfg_dir_personal.mkdir()
        cfg_dir_work = tmp_path / "work"
        cfg_dir_work.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        # Place the per-queue config AT the conventional path inside queue_dir,
        # not at tmp_path. Auto-discovery should find it from --queue alone.
        _write_queue_config(
            queue_dir,
            accounts=[
                ("personal", str(cfg_dir_personal), None),
                ("work", str(cfg_dir_work), None),
            ],
        )
        result = runner.invoke(
            app,
            [
                "account",
                "list",
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["accounts"]
        names = [r["name"] for r in rows]
        assert names == ["personal", "work"], (
            "auto-discovery of <queue>/claude_runner.toml regressed; "
            f"saw {names!r} instead of ['personal', 'work']"
        )

    def test_explicit_config_overrides_auto_discovery(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """When ``--config`` is passed explicitly, honour it even if
        ``<queue>/claude_runner.toml`` exists. Operators occasionally point
        at a sibling TOML for testing / dry-runs."""
        cfg_dir_inqueue = tmp_path / "inqueue_acct"
        cfg_dir_inqueue.mkdir()
        cfg_dir_explicit = tmp_path / "explicit_acct"
        cfg_dir_explicit.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        explicit_dir = tmp_path / "explicit"
        explicit_dir.mkdir()
        # A different config at the auto-discovery path (would win if we
        # auto-discovered)...
        _write_queue_config(queue_dir, accounts=[("in_queue", str(cfg_dir_inqueue), None)])
        # ...and an explicit one elsewhere — the explicit one should win.
        explicit_cfg = _write_queue_config(
            explicit_dir, accounts=[("explicit", str(cfg_dir_explicit), None)]
        )
        result = runner.invoke(
            app,
            [
                "account",
                "list",
                "--config",
                str(explicit_cfg),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["accounts"]
        names = [r["name"] for r in rows]
        assert names == ["explicit"], (
            f"explicit --config should win over auto-discovery; saw {names!r}"
        )

    def test_per_account_file_overrides_defaults(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        (cfg_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 5\n", encoding="utf-8"
        )
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", str(cfg_dir), None)])
        result = runner.invoke(
            app,
            [
                "account",
                "list",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["accounts"]
        assert rows[0]["max_concurrency"] == 5

    def test_lists_state_and_in_flight_from_snapshot(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path,
            accounts=[("personal", str(cfg_dir), None), ("work", "", "bw")],
        )
        # Seed a snapshot with util for one account; pause the other.
        accounts = {
            "personal": AccountState(
                state=SupervisorState.DISPATCHING,
                since=datetime(2026, 5, 21, tzinfo=UTC),
                last_5h_util_pct=42,
                last_weekly_util_pct=18,
                paused=False,
            ),
            "work": AccountState(
                state=SupervisorState.IDLE,
                since=datetime(2026, 5, 21, tzinfo=UTC),
                paused=True,
            ),
        }
        in_flight = [
            InFlightRecord(
                task_id="t1",
                account="personal",
                started_at=datetime(2026, 5, 21, tzinfo=UTC),
            ),
            InFlightRecord(
                task_id="t2",
                account="personal",
                started_at=datetime(2026, 5, 21, tzinfo=UTC),
            ),
        ]
        _seed_snapshot(queue_dir, accounts=accounts, in_flight=in_flight)
        account_pause.set_paused(queue_dir, "work", paused=True)
        result = runner.invoke(
            app,
            [
                "account",
                "list",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        rows = json.loads(result.stdout)["accounts"]
        by_name = {r["name"]: r for r in rows}
        assert by_name["personal"]["state"] == "dispatching"
        assert by_name["personal"]["last_5h_util_pct"] == 42
        assert by_name["personal"]["in_flight_count"] == 2
        assert by_name["work"]["paused"] is True
        # Paused: dispatch allows it nothing, whatever its state would.
        assert by_name["work"]["dispatch_cap"] == 0
        assert by_name["personal"]["dispatch_cap"] == 1

    def test_weekly_catch_up_and_usage_errors(self, runner: CliRunner, tmp_path: Path) -> None:
        """A weekly-throttled account carries when the weekly curve meets
        its reading (default curve: 60% at the 40h elbow, so 30% observed
        is met 104h before the reset); an ERROR_DRIFT account says whether
        its login or the usage page failed."""
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        names = ["weekly", "fivehr", "login", "page"]
        config = _write_queue_config(tmp_path, accounts=[(n, "", None) for n in names])
        since = datetime(2026, 10, 16, tzinfo=UTC)
        resets = datetime(2026, 10, 21, 11, 0, tzinfo=UTC)
        _seed_snapshot(
            queue_dir,
            accounts={
                "weekly": AccountState(
                    state=SupervisorState.THROTTLED_WEEKLY,
                    since=since,
                    last_weekly_util_pct=30,
                    last_weekly_reset_at=resets,
                    scheduled_wakeup_at=since,
                ),
                "fivehr": AccountState(
                    state=SupervisorState.THROTTLED_5H,
                    since=since,
                    last_weekly_util_pct=30,
                    last_weekly_reset_at=resets,
                ),
                "login": AccountState(
                    state=SupervisorState.ERROR_DRIFT,
                    since=since,
                    last_drift_message=LOGIN_REJECTED,
                ),
                "page": AccountState(
                    state=SupervisorState.ERROR_DRIFT,
                    since=since,
                    last_drift_message="5-hour usage block not found",
                ),
            },
        )
        result = runner.invoke(
            app, ["account", "list", "--config", str(config), "--queue", str(queue_dir), "--json"]
        )
        assert result.exit_code == 0, result.output
        by_name = {r["name"]: r for r in json.loads(result.stdout)["accounts"]}
        assert {n: by_name[n]["weekly_catch_up_at"] for n in names} == {
            "weekly": str(resets - timedelta(hours=104)),
            "fivehr": None,
            "login": None,
            "page": None,
        }
        assert {n: by_name[n]["usage_error"] for n in names} == {
            "weekly": None,
            "fivehr": None,
            "login": {"kind": "auth", "message": LOGIN_REJECTED},
            "page": {"kind": "format", "message": "5-hour usage block not found"},
        }

        text = runner.invoke(
            app,
            ["account", "list", "--config", str(config), "--queue", str(queue_dir)],
            env={"COLUMNS": "1000"},
        )
        assert text.exit_code == 0, text.output
        lines = [line.strip() for line in text.stdout.splitlines()]
        assert [line for line in lines if line.startswith(("resumes about:", "usage error:"))] == [
            f"resumes about:   {resets - timedelta(hours=104)} (when its weekly use is back "
            "under plan; scheduled_wakeup_at is only the next re-check)",
            f"usage error:     {LOGIN_REJECTED} (log it in again)",
            "usage error:     5-hour usage block not found (the usage page changed)",
        ]

    def test_dispatch_cap_is_max_lowered_to_the_throttle_target(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """personal (max 5) is slowing down with a target of 2; work (max 1)
        has no decision yet; ghost has no state at all."""
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        (cfg_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 5\n", encoding="utf-8"
        )
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path,
            accounts=[("personal", str(cfg_dir), None), ("work", "", None), ("ghost", "", None)],
        )
        accounts = {
            "personal": AccountState(
                state=SupervisorState.SLOWING_DOWN,
                since=datetime(2026, 5, 21, tzinfo=UTC),
                last_5h_util_pct=55,
                target_concurrency=2,
            ),
            "work": AccountState(
                state=SupervisorState.IDLE, since=datetime(2026, 5, 21, tzinfo=UTC)
            ),
        }
        in_flight = [
            InFlightRecord(
                task_id=f"t{i}", account="personal", started_at=datetime(2026, 5, 21, tzinfo=UTC)
            )
            for i in range(2)
        ]
        _seed_snapshot(queue_dir, accounts=accounts, in_flight=in_flight)
        args = ["account", "list", "--config", str(config), "--queue", str(queue_dir)]

        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == 0, result.output
        by_name = {r["name"]: r for r in json.loads(result.stdout)["accounts"]}
        assert by_name["personal"]["target_concurrency"] == 2
        assert by_name["personal"]["dispatch_cap"] == 2
        assert by_name["work"]["target_concurrency"] is None
        assert by_name["work"]["dispatch_cap"] == 1
        # No state row: dispatch declines it ("no state"), so its cap is 0.
        assert by_name["ghost"]["target_concurrency"] is None
        assert by_name["ghost"]["dispatch_cap"] == 0
        assert by_name["ghost"]["last_reading_at"] is None

        human = runner.invoke(app, args)
        assert human.exit_code == 0, human.output
        assert "in_flight=2/2" in human.stdout
        assert "in_flight=0/1" in human.stdout

    def test_end_of_week_only_account_reports_its_window_opening(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """An ``early_pct = 0`` account waits for an end-of-week window
        (ADR-0041): at or under eow_pct this week's, 12h before the reset;
        over it next week's, a week later. Its catch-up is that opening, also
        given as ``weekly_window_opens_at``. A sloped-curve account has none."""
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        dirs = {n: tmp_path / n for n in ("kept", "over", "sloped")}
        for name, cfg in dirs.items():
            cfg.mkdir()
            week = (
                ""
                if name == "sloped"
                else '[dispatch_pct.week]\nearly_pct = 0\neow_pct = 97\neow_time_switch = "12h"\n'
            )
            (cfg / "runner-account.toml").write_text(
                "[concurrency]\nmax_concurrency = 5\n\n" + week, encoding="utf-8"
            )
        config = _write_queue_config(
            tmp_path, accounts=[(n, str(d), None) for n, d in dirs.items()]
        )
        since = datetime(2026, 11, 10, tzinfo=UTC)
        resets = datetime(2026, 11, 11, 11, 0, tzinfo=UTC)
        _seed_snapshot(
            queue_dir,
            accounts={
                name: AccountState(
                    state=SupervisorState.THROTTLED_WEEKLY,
                    since=since,
                    last_weekly_util_pct=pct,
                    last_weekly_reset_at=resets,
                )
                for name, pct in (("kept", 97), ("over", 98), ("sloped", 30))
            },
        )
        args = ["account", "list", "--config", str(config), "--queue", str(queue_dir)]
        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == 0, result.output
        by_name = {r["name"]: r for r in json.loads(result.stdout)["accounts"]}
        opens = resets - timedelta(hours=12)
        next_opens = opens + timedelta(days=7)
        assert {n: by_name[n]["weekly_catch_up_at"] for n in dirs} == {
            "kept": str(opens),
            "over": str(next_opens),
            "sloped": str(resets - timedelta(hours=104)),
        }
        assert {n: by_name[n]["weekly_window_opens_at"] for n in dirs} == {
            "kept": str(opens),
            "over": str(next_opens),
            "sloped": None,
        }

        text = runner.invoke(app, args, env={"COLUMNS": "1000"})
        assert text.exit_code == 0, text.output
        lines = [line.strip() for line in text.stdout.splitlines()]
        assert [line for line in lines if line.startswith(("resumes about:", "window opens:"))] == [
            f"window opens:    {opens} (early_pct = 0: it takes tasks only in the end-of-week "
            "window; scheduled_wakeup_at is only the next re-check)",
            f"window opens:    {next_opens} (early_pct = 0: it takes tasks only in the "
            "end-of-week window; scheduled_wakeup_at is only the next re-check)",
            f"resumes about:   {resets - timedelta(hours=104)} (when its weekly use is back "
            "under plan; scheduled_wakeup_at is only the next re-check)",
        ]


class TestAccountPauseResume:
    def test_pause_unknown_account_errors(self, runner: CliRunner, tmp_path: Path) -> None:
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", "", None)])
        result = runner.invoke(
            app,
            [
                "account",
                "pause",
                "ghost",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
            ],
        )
        assert result.exit_code != 0
        assert "ghost" in (result.output + (result.stderr or ""))

    def test_pause_writes_a_marker_and_no_supervisor_json(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """With no supervisor.json yet, pause creates only the marker."""
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", "", None)])
        result = runner.invoke(
            app,
            [
                "account",
                "pause",
                "personal",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        out = json.loads(result.stdout)
        assert out["changed"] is True
        assert account_pause.paused_names(queue_dir) == frozenset({"personal"})
        assert not persist_mod.supervisor_state_path(queue_dir).exists()

    def test_pause_leaves_supervisor_json_unchanged(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """The supervisor owns supervisor.json; pause must not write it,
        or the supervisor's next tick overwrites the flag from memory."""
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path, accounts=[("personal", "", None), ("work", "", None)]
        )
        state_path = _seed_snapshot(
            queue_dir,
            accounts={
                "work": AccountState(
                    state=SupervisorState.DISPATCHING, since=datetime(2026, 5, 21, tzinfo=UTC)
                )
            },
        )
        before = state_path.read_bytes()
        result = runner.invoke(
            app,
            ["account", "pause", "personal", "--config", str(config), "--queue", str(queue_dir)],
        )
        assert result.exit_code == 0, result.output
        assert state_path.read_bytes() == before
        assert account_pause.paused_names(queue_dir) == frozenset({"personal"})

    def test_pause_then_resume_flips_flag(self, runner: CliRunner, tmp_path: Path) -> None:
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", "", None)])
        _seed_snapshot(
            queue_dir,
            accounts={
                "personal": AccountState(
                    state=SupervisorState.IDLE,
                    since=datetime(2026, 5, 21, tzinfo=UTC),
                ),
            },
        )

        r1 = runner.invoke(
            app,
            [
                "account",
                "pause",
                "personal",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert r1.exit_code == 0, r1.output
        assert json.loads(r1.stdout)["changed"] is True
        assert account_pause.paused_names(queue_dir) == frozenset({"personal"})

        r2 = runner.invoke(
            app,
            [
                "account",
                "resume",
                "personal",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert r2.exit_code == 0, r2.output
        assert json.loads(r2.stdout)["changed"] is True
        assert account_pause.paused_names(queue_dir) == frozenset()

    def test_pause_already_paused_is_idempotent(self, runner: CliRunner, tmp_path: Path) -> None:
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", "", None)])
        account_pause.set_paused(queue_dir, "personal", paused=True)
        result = runner.invoke(
            app,
            [
                "account",
                "pause",
                "personal",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        out = json.loads(result.stdout)
        assert out["changed"] is False
        assert "already paused" in out["message"]

    def test_list_reports_paused_from_the_marker_not_the_snapshot(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """Between a pause and the supervisor's next tick, supervisor.json
        still has the old flag; ``account list`` must show the pause."""
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path, accounts=[("personal", "", None), ("work", "", None)]
        )
        since = datetime(2026, 5, 21, tzinfo=UTC)
        _seed_snapshot(
            queue_dir,
            accounts={
                "personal": AccountState(state=SupervisorState.IDLE, since=since, paused=False),
                "work": AccountState(state=SupervisorState.IDLE, since=since, paused=True),
            },
        )
        account_pause.set_paused(queue_dir, "personal", paused=True)
        result = runner.invoke(
            app,
            ["account", "list", "--config", str(config), "--queue", str(queue_dir), "--json"],
        )
        assert result.exit_code == 0, result.output
        rows = {r["name"]: r for r in json.loads(result.stdout)["accounts"]}
        assert rows["personal"]["paused"] is True
        assert rows["work"]["paused"] is False

    def test_resume_removes_the_marker_of_an_account_no_longer_configured(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """A leftover marker would pause the account again if it were re-added."""
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", "", None)])
        account_pause.set_paused(queue_dir, "work", paused=True)
        result = runner.invoke(
            app,
            [
                "account",
                "resume",
                "work",
                "--config",
                str(config),
                "--queue",
                str(queue_dir),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        out = json.loads(result.stdout)
        assert out["changed"] is True
        assert "not in [[accounts]]" in out["message"]
        assert account_pause.paused_names(queue_dir) == frozenset()

    def test_list_reports_an_unreadable_marker_directory_in_one_line(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", "", None)])
        account_pause.pause_dir(queue_dir).parent.mkdir(parents=True)
        account_pause.pause_dir(queue_dir).write_text("not a directory", encoding="utf-8")
        args = ["account", "list", "--config", str(config), "--queue", str(queue_dir)]
        human = runner.invoke(app, args)
        assert human.exit_code == 2
        markers = account_pause.pause_dir(queue_dir)
        message = (
            f"cannot read the account pause markers in {markers}: "
            f"[Errno 20] Not a directory: '{markers}'"
        )
        assert human.stdout == message + "\n"
        assert "Traceback" not in human.output
        as_json = runner.invoke(app, [*args, "--json"])
        assert as_json.exit_code == 2
        # The shape of every error account list prints with --json.
        assert json.loads(as_json.stdout) == {"ok": False, "error": message}


class TestAccountListHumanReadable:
    """Cover the non-JSON render loop in ``account list``."""

    def test_no_snapshot_renders_defaults(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", str(cfg_dir), None)])
        result = runner.invoke(
            app,
            ["account", "list", "--config", str(config), "--queue", str(queue_dir)],
        )
        assert result.exit_code == 0, result.output
        assert "personal" in result.stdout
        assert "max_concurrency:" in result.stdout
        assert "dispatch_pct:" in result.stdout
        # No snapshot ⇒ state should render as "—".
        assert "—" in result.stdout

    def test_zero_override_is_shown_not_read_as_inherited(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """``early_pct = 0`` is a real override (ADR-0041); ``~`` means inherited."""
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        (cfg_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 5\n\n"
            '[dispatch_pct.week]\nearly_pct = 0\neow_pct = 97\neow_time_switch = "12h"\n',
            encoding="utf-8",
        )
        other = tmp_path / "work"
        other.mkdir()
        (other / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 3\n\n[dispatch_pct.day]\nfivehr_slowdown_pct = 0\n",
            encoding="utf-8",
        )
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path, accounts=[("personal", str(cfg_dir), None), ("work", str(other), None)]
        )
        result = runner.invoke(
            app,
            ["account", "list", "--config", str(config), "--queue", str(queue_dir)],
            env={"COLUMNS": "1000"},
        )
        assert result.exit_code == 0, result.output
        lines = [line.strip() for line in result.stdout.splitlines()]
        assert [line for line in lines if line.startswith("dispatch_pct:")] == [
            "dispatch_pct:    day ~/~, night ~/~ [~-~], week early=0/eow=97@12h",
            "dispatch_pct:    day 0/~, night ~/~ [~-~], week early=~/eow=~@~",
        ]

    def test_with_snapshot_renders_state_and_paused_marker(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path,
            accounts=[("personal", str(cfg_dir), None), ("work", "", "bw")],
        )
        accounts = {
            "personal": AccountState(
                state=SupervisorState.DISPATCHING,
                since=datetime(2026, 5, 21, tzinfo=UTC),
                last_5h_util_pct=42,
                last_weekly_util_pct=18,
                paused=False,
            ),
            "work": AccountState(
                state=SupervisorState.IDLE,
                since=datetime(2026, 5, 21, tzinfo=UTC),
                paused=True,
            ),
        }
        _seed_snapshot(queue_dir, accounts=accounts, in_flight=[])
        account_pause.set_paused(queue_dir, "work", paused=True)
        result = runner.invoke(
            app,
            ["account", "list", "--config", str(config), "--queue", str(queue_dir)],
        )
        assert result.exit_code == 0, result.output
        assert "personal" in result.stdout
        assert "dispatching" in result.stdout
        assert "42%" in result.stdout
        assert "work (paused)" in result.stdout
        assert "personal (paused)" not in result.stdout
        # linux_user line printed for the work account.
        assert "bw" in result.stdout


class TestAccountListNoFiveHourWindow:
    """An account whose last reading reported no 5-hour window (ADR-0038):
    ``--json`` gives ``null``, and the text says "not reported", not 0%."""

    def _list(self, runner: CliRunner, tmp_path: Path, *extra: str) -> Result:
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(
            tmp_path, accounts=[("personal", "", None), ("work", "", None)]
        )
        since = datetime(2026, 10, 31, tzinfo=UTC)
        _seed_snapshot(
            queue_dir,
            accounts={
                "personal": AccountState(
                    state=SupervisorState.DISPATCHING,
                    since=since,
                    last_5h_util_pct=None,
                    last_weekly_util_pct=12,
                ),
                "work": AccountState(
                    state=SupervisorState.DISPATCHING,
                    since=since,
                    last_5h_util_pct=11,
                    last_weekly_util_pct=61,
                ),
            },
        )
        return runner.invoke(
            app,
            ["account", "list", "--config", str(config), "--queue", str(queue_dir), *extra],
        )

    def test_json_gives_null(self, runner: CliRunner, tmp_path: Path) -> None:
        result = self._list(runner, tmp_path, "--json")
        assert result.exit_code == 0, result.output
        by_name = {r["name"]: r for r in json.loads(result.stdout)["accounts"]}
        assert by_name["personal"]["state"] == "dispatching"
        assert by_name["personal"]["last_5h_util_pct"] is None
        assert by_name["personal"]["last_weekly_util_pct"] == 12
        assert by_name["work"]["last_5h_util_pct"] == 11

    def test_json_names_each_accounts_backend(self, runner: CliRunner, tmp_path: Path) -> None:
        result = self._list(runner, tmp_path, "--json")
        by_name = {r["name"]: r for r in json.loads(result.stdout)["accounts"]}
        assert {name: row["backend"] for name, row in by_name.items()} == {
            "personal": "claude",
            "work": "claude",
        }

    def test_text_stays_as_it_was_for_a_claude_only_queue(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        # The backend is named only where it is not the default.
        assert "backend:" not in self._list(runner, tmp_path).stdout

    def test_text_says_not_reported(self, runner: CliRunner, tmp_path: Path) -> None:
        result = self._list(runner, tmp_path)
        assert result.exit_code == 0, result.output
        state_lines = [line.strip() for line in result.stdout.splitlines() if "state:" in line]
        assert state_lines == [
            "state:           dispatching   5h=not reported   weekly=12%   in_flight=0/1",
            "state:           dispatching   5h=11%   weekly=61%   in_flight=0/1",
        ]


class TestAccountPauseResumeHumanReadable:
    """Cover the non-JSON output paths of ``account pause`` / ``account resume``."""

    def test_pause_prints_changed(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", str(cfg_dir), None)])
        result = runner.invoke(
            app,
            ["account", "pause", "personal", "--config", str(config), "--queue", str(queue_dir)],
        )
        assert result.exit_code == 0, result.output
        assert "paused=True" in result.stdout

    def test_resume_already_resumed_is_idempotent_dim(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg_dir = tmp_path / "personal"
        cfg_dir.mkdir()
        queue_dir = tmp_path / "q"
        queue_dir.mkdir()
        config = _write_queue_config(tmp_path, accounts=[("personal", str(cfg_dir), None)])
        _seed_snapshot(
            queue_dir,
            accounts={
                "personal": AccountState(
                    state=SupervisorState.IDLE,
                    since=datetime(2026, 5, 21, tzinfo=UTC),
                    paused=False,
                ),
            },
        )
        result = runner.invoke(
            app,
            ["account", "resume", "personal", "--config", str(config), "--queue", str(queue_dir)],
        )
        assert result.exit_code == 0, result.output
        assert "already paused=False" in result.stdout
