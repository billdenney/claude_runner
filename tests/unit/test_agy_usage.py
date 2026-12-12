"""Quota readings from ``agy usage --json`` (ADR-0045), with the captured answer."""

from __future__ import annotations

import copy
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy.usage import (
    NOT_REPORTED,
    AgyUsageSource,
    pools_in,
    reading_for_pool,
)
from claude_task_runner.clock import FakeClock
from claude_task_runner.usage.drift import (
    UsageApiAuthExpired,
    UsageCaptureSpawnError,
    UsageCaptureTimeout,
    UsageFormatDrift,
)
from claude_task_runner.usage.models import WindowReading

FIXTURE = Path(__file__).parent.parent / "fixtures" / "agy" / "usage.json"
NOW = datetime(2026, 12, 12, 4, 0, tzinfo=UTC)


@pytest.fixture
def payload() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(FIXTURE.read_text())
    return loaded


def _fake_run(stdout: str = "", stderr: str = "", code: int = 0) -> Any:
    calls: list[dict[str, Any]] = []

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"cmd": cmd, **kwargs})
        return subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr=stderr)

    run.calls = calls  # type: ignore[attr-defined]
    return run


class TestTheCapturedAnswer:
    def test_it_has_the_two_pools_the_ids_name(self, payload: dict[str, Any]) -> None:
        pools = pools_in(payload)
        assert sorted(pools) == ["3p", "gemini"]
        assert {p: sorted(w) for p, w in pools.items()} == {
            "3p": ["5h", "weekly"],
            "gemini": ["5h", "weekly"],
        }

    def test_the_gemini_pool(self, payload: dict[str, Any]) -> None:
        got = reading_for_pool(payload, "gemini", NOW)
        assert got.captured_at == NOW
        assert got.seven_day == WindowReading(
            utilization_pct=27,
            resets_at_raw="2026-12-18T19:27:38Z",
            resets_at=datetime(2026, 12, 18, 19, 27, 38, tzinfo=UTC),
        )
        assert got.five_hour == WindowReading(
            utilization_pct=4,
            resets_at_raw="2026-12-12T05:27:38Z",
            resets_at=datetime(2026, 12, 12, 5, 27, 38, tzinfo=UTC),
        )

    def test_a_full_bucket_has_no_reset_time_and_is_zero_percent_not_missing(
        self, payload: dict[str, Any]
    ) -> None:
        got = reading_for_pool(payload, "3p", NOW)
        assert got.five_hour == WindowReading(
            utilization_pct=0, resets_at_raw=NOT_REPORTED, resets_at=None
        )
        assert got.seven_day.utilization_pct == 50

    def test_a_pool_with_no_five_hour_bucket_reports_no_five_hour_window(
        self, payload: dict[str, Any]
    ) -> None:
        group = payload["command"]["data"]["groups"][0]
        group["buckets"] = [b for b in group["buckets"] if b["window"] == "weekly"]
        got = reading_for_pool(payload, "gemini", NOW)
        assert got.five_hour is None
        assert got.five_hour_util_pct is None


class TestDrift:
    def _group(self, payload: dict[str, Any]) -> dict[str, Any]:
        group: dict[str, Any] = payload["command"]["data"]["groups"][0]
        return group

    def test_a_pool_it_does_not_report(self, payload: dict[str, Any]) -> None:
        with pytest.raises(UsageFormatDrift, match=r"no pool 'other'; it reports: 3p, gemini"):
            reading_for_pool(payload, "other", NOW)

    def test_a_pool_with_no_weekly_window(self, payload: dict[str, Any]) -> None:
        group = self._group(payload)
        group["buckets"] = [b for b in group["buckets"] if b["window"] != "weekly"]
        with pytest.raises(UsageFormatDrift, match=r"pool 'gemini' reports no weekly window"):
            reading_for_pool(payload, "gemini", NOW)

    def test_buckets_that_name_two_pools(self, payload: dict[str, Any]) -> None:
        self._group(payload)["buckets"][0]["id"] = "other-weekly"
        with pytest.raises(UsageFormatDrift, match=r"different pools"):
            pools_in(payload)

    @pytest.mark.parametrize("bad_id", ["weekly", "gemini-monthly", "", 7, None])
    def test_a_bucket_id_it_cannot_read(self, payload: dict[str, Any], bad_id: object) -> None:
        self._group(payload)["buckets"][0]["id"] = bad_id
        with pytest.raises(UsageFormatDrift, match=r"unreadable bucket"):
            pools_in(payload)

    @pytest.mark.parametrize("bad", [1.5, -0.1, "0.5", None, True])
    def test_a_remaining_fraction_that_is_not_a_fraction(
        self, payload: dict[str, Any], bad: object
    ) -> None:
        self._group(payload)["buckets"][0]["remaining_fraction"] = bad
        with pytest.raises(UsageFormatDrift, match=r"not a number from 0 to 1"):
            reading_for_pool(payload, "gemini", NOW)

    @pytest.mark.parametrize("bad", ["tomorrow", 5])
    def test_a_reset_time_that_is_not_a_time(self, payload: dict[str, Any], bad: object) -> None:
        self._group(payload)["buckets"][0]["reset_time"] = bad
        with pytest.raises(UsageFormatDrift, match=r"reset_time"):
            reading_for_pool(payload, "gemini", NOW)

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda p: p.pop("command"),
            lambda p: p["command"]["data"].pop("groups"),
            lambda p: p["command"]["data"].__setitem__("groups", "x"),
            lambda p: p["command"]["data"]["groups"][0].__setitem__("buckets", []),
            lambda p: p["command"]["data"]["groups"].append(3),
        ],
    )
    def test_a_document_of_another_shape(self, payload: dict[str, Any], mutate: Any) -> None:
        broken = copy.deepcopy(payload)
        mutate(broken)
        with pytest.raises(UsageFormatDrift):
            pools_in(broken)


class TestTheSource:
    def _source(self, run: Any, *, home: str = "", pool: str = "3p") -> AgyUsageSource:
        return AgyUsageSource(FakeClock(NOW), executable="agy", pool=pool, home=home, run=run)

    def test_it_reads_the_pool_and_stamps_the_clock(self) -> None:
        run = _fake_run(stdout=FIXTURE.read_text())
        got = self._source(run).read()
        assert got.captured_at == NOW
        assert got.seven_day.utilization_pct == 50
        (call,) = run.calls
        assert call["cmd"] == ["agy", "usage", "--json"]
        assert call["check"] is False
        assert call["env"] is None

    def test_it_runs_as_the_account_from_an_empty_directory(self, tmp_path: Path) -> None:
        run = _fake_run(stdout=FIXTURE.read_text())
        (tmp_path / "acct").mkdir()
        self._source(run, home=str(tmp_path / "acct")).read()
        (call,) = run.calls
        assert call["env"]["HOME"] == str(tmp_path / "acct")
        # Not the repository the supervisor runs in: agy reads its cwd as a workspace.
        assert Path(call["cwd"]).name.startswith("agy-usage-")
        assert not Path(call["cwd"]).exists()

    def test_not_signed_in_is_a_login_failure_the_supervisor_routes_to_drift(self) -> None:
        run = _fake_run(
            stderr="Error: Please sign in to view account usage. Launch the CLI without arguments.",
            code=1,
        )
        with pytest.raises(UsageApiAuthExpired, match=r"OAuth login"):
            self._source(run).read()

    def test_another_failure_is_a_spawn_error_with_its_message(self) -> None:
        with pytest.raises(UsageCaptureSpawnError, match=r"agy usage failed: boom"):
            self._source(_fake_run(stderr="boom", code=2)).read()
        with pytest.raises(UsageCaptureSpawnError, match=r"exit status 3"):
            self._source(_fake_run(code=3)).read()

    def test_a_binary_that_will_not_start(self) -> None:
        def run(*args: Any, **kwargs: Any) -> Any:
            raise FileNotFoundError("agy")

        with pytest.raises(UsageCaptureSpawnError, match=r"could not be started"):
            self._source(run).read()

    def test_a_slow_run_is_a_timeout(self) -> None:
        def run(*args: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired("agy", 60)

        with pytest.raises(UsageCaptureTimeout, match=r"did not finish"):
            self._source(run).read()

    def test_an_answer_that_is_not_json_is_drift(self) -> None:
        with pytest.raises(UsageFormatDrift, match=r"not JSON"):
            self._source(_fake_run(stdout="Gemini Models\t73%")).read()

    def test_a_home_that_cannot_be_expanded_is_a_spawn_error(self) -> None:
        with pytest.raises(UsageCaptureSpawnError, match=r"cannot be expanded"):
            self._source(_fake_run(stdout="{}"), home="~no-such-user-zz9/x").read()


class TestDuplicatesAreDrift:
    """Two buckets that claim the same slot cannot both be right, and the last one
    silently winning would pick a number by the order of a list."""

    def test_the_same_window_twice_in_a_group(self, payload: dict[str, Any]) -> None:
        group = payload["command"]["data"]["groups"][0]
        group["buckets"].append(copy.deepcopy(group["buckets"][0]))
        with pytest.raises(
            UsageFormatDrift, match=r"lists the (weekly|5h) bucket of pool .* twice"
        ):
            pools_in(payload)

    def test_the_same_pool_in_two_groups(self, payload: dict[str, Any]) -> None:
        groups = payload["command"]["data"]["groups"]
        groups.append(copy.deepcopy(groups[0]))
        with pytest.raises(
            UsageFormatDrift, match=r"pool 'gemini' is reported by more than one group"
        ):
            pools_in(payload)


class TestAnExhaustedPoolIsNeverAvailable:
    """A used window must say when it frees up. The throttle skips the weekly check of a
    reading with no reset time, so an exhausted pool without one would read as available."""

    def _exhausted(self, payload: dict[str, Any], window: str) -> dict[str, Any]:
        for group in payload["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                if bucket["id"] == f"gemini-{window}":
                    bucket["remaining_fraction"] = 0.0
                    bucket.pop("reset_time", None)
        return payload

    @pytest.mark.parametrize("window", ["weekly", "5h"])
    def test_a_used_bucket_with_no_reset_time_is_drift(
        self, payload: dict[str, Any], window: str
    ) -> None:
        with pytest.raises(UsageFormatDrift, match=r"is used .* but reports no reset_time"):
            reading_for_pool(self._exhausted(payload, window), "gemini", NOW)

    def test_an_exhausted_bucket_that_says_when_it_frees_up_is_a_full_window(
        self, payload: dict[str, Any]
    ) -> None:
        for group in payload["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                if bucket["id"] == "gemini-weekly":
                    bucket["remaining_fraction"] = 0.0
        got = reading_for_pool(payload, "gemini", NOW)
        assert got.seven_day.utilization_pct == 100
        assert got.seven_day.resets_at is not None

    def test_the_supervisor_stops_dispatching_through_the_account(
        self, payload: dict[str, Any]
    ) -> None:
        """Through the real source and the real state machine: the account goes to
        ERROR_DRIFT and dispatch stops, rather than the pool reading as available."""
        from claude_task_runner.config.loader import load_settings
        from claude_task_runner.supervisor.actions import StopDispatch
        from claude_task_runner.supervisor.state_machine import StepInput, step
        from claude_task_runner.supervisor.states import SupervisorSnapshot, SupervisorState

        from .test_state_machine import _policy

        run = _fake_run(stdout=json.dumps(self._exhausted(payload, "weekly")))
        source = AgyUsageSource(FakeClock(NOW), executable="agy", pool="gemini", run=run)
        with pytest.raises(UsageFormatDrift) as raised:
            source.read()
        settings = load_settings(None)
        snapshot = SupervisorSnapshot(state=SupervisorState.DISPATCHING, since=NOW)
        new, actions = step(
            StepInput(
                snapshot=snapshot,
                reading=raised.value,
                policy=_policy(),
                settings_supervisor=settings.supervisor,
                settings_usage=settings.usage,
                pending_count=3,
                in_flight_count=0,
            ),
            FakeClock(NOW),
        )
        assert new.state is SupervisorState.ERROR_DRIFT
        assert any(isinstance(a, StopDispatch) for a in actions)


class TestRunningAsTheAccountsUser:
    """An account's login is in its own user's home, which the supervisor cannot read:
    the quota query runs as that user, with only ``HOME`` of the supervisor's choosing."""

    def test_it_goes_through_sudo_with_nothing_but_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config import linux_user as linux_user_mod

        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setenv("GITLAB_PAT", "glpat-secret")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
        run = _fake_run(stdout=FIXTURE.read_text())
        (tmp_path / "agyhome").mkdir()
        source = AgyUsageSource(
            FakeClock(NOW),
            executable="/usr/local/bin/agy",
            pool="3p",
            home=str(tmp_path / "agyhome"),
            linux_user="agyuser",
            run=run,
        )
        source.read()
        (call,) = run.calls
        assert call["cmd"] == [
            "/usr/bin/sudo",
            "-n",
            "-u",
            "agyuser",
            "env",
            f"HOME={tmp_path / 'agyhome'}",
            "/usr/local/bin/agy",
            "usage",
            "--json",
        ]
        assert call["env"] is None  # sudo's own environment does not carry the supervisor's
        assert "secret" not in " ".join(call["cmd"])

    def test_no_sudo_is_a_spawn_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config import linux_user as linux_user_mod

        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: None)
        (tmp_path / "h").mkdir()
        source = AgyUsageSource(
            FakeClock(NOW),
            executable="agy",
            pool="3p",
            home=str(tmp_path / "h"),
            linux_user="agyuser",
            run=_fake_run(),
        )
        with pytest.raises(UsageCaptureSpawnError, match=r"sudo not on PATH"):
            source.read()

    def test_the_empty_directory_is_one_the_users_can_enter(self, tmp_path: Path) -> None:
        run = _fake_run(stdout=FIXTURE.read_text())
        seen: list[int] = []

        def spy(cmd: list[str], **kwargs: Any) -> Any:
            seen.append(Path(kwargs["cwd"]).stat().st_mode & 0o777)
            return run(cmd, **kwargs)

        AgyUsageSource(FakeClock(NOW), executable="agy", pool="3p", run=spy).read()
        assert seen == [0o755]
