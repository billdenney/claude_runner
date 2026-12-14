"""Quota readings from ``agy usage --json`` (ADR-0045), with the captured answer."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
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


class TestAUsedWindowWithNoResetTime:
    """The reader reports what ``agy`` says, and the throttle holds a used weekly window with
    no reset time to the hard weekly cap, so an exhausted pool is not read as available."""

    def _exhausted(self, payload: dict[str, Any], window: str) -> dict[str, Any]:
        for group in payload["command"]["data"]["groups"]:
            for bucket in group["buckets"]:
                if bucket["id"] == f"gemini-{window}":
                    bucket["remaining_fraction"] = 0.0
                    bucket.pop("reset_time", None)
        return payload

    @pytest.mark.parametrize("window", ["weekly", "5h"])
    def test_it_is_read_as_used_with_no_reset_time(
        self, payload: dict[str, Any], window: str
    ) -> None:
        got = reading_for_pool(self._exhausted(payload, window), "gemini", NOW)
        used = got.seven_day if window == "weekly" else got.five_hour
        assert used is not None
        assert (used.utilization_pct, used.resets_at, used.resets_at_raw) == (
            100,
            None,
            NOT_REPORTED,
        )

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

    @pytest.mark.parametrize("window", ["weekly", "5h"])
    def test_the_throttle_stops_dispatch_through_the_account(
        self, payload: dict[str, Any], window: str
    ) -> None:
        """Through the real source and the real decision: the pool does not read as
        available."""
        from claude_task_runner.supervisor.states import SupervisorState
        from claude_task_runner.throttle.decision import decide

        from .test_state_machine import _policy

        document = self._exhausted(payload, window)
        if window == "5h":  # nothing used this week, so only the 5-hour window can stop it
            for group in document["command"]["data"]["groups"]:
                for bucket in group["buckets"]:
                    if bucket["id"] == "gemini-weekly":
                        bucket["remaining_fraction"] = 1.0
                        bucket.pop("reset_time", None)
        run = _fake_run(stdout=json.dumps(document))
        source = AgyUsageSource(FakeClock(NOW), executable="agy", pool="gemini", run=run)
        decision = decide(_policy(), source.read(), FakeClock(NOW), poll_interval_s=60.0)
        assert decision.target_concurrency == 0
        assert decision.state is (
            SupervisorState.THROTTLED_WEEKLY if window == "weekly" else SupervisorState.THROTTLED_5H
        )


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


class TestWhatAgyFailedWith:
    def _source(self, run: Any) -> AgyUsageSource:
        return AgyUsageSource(FakeClock(NOW), executable="agy", pool="3p", run=run)

    @pytest.mark.parametrize("stderr", ["", "\n", "warning: slow network\n"])
    def test_a_sign_in_message_on_stdout_is_found_whatever_stderr_holds(self, stderr: str) -> None:
        run = _fake_run(
            stdout="Error: Please sign in to view account usage.", stderr=stderr, code=1
        )
        with pytest.raises(UsageApiAuthExpired, match=r"not signed in"):
            self._source(run).read()

    def test_a_sign_in_message_on_stderr_alone_is_found_as_before(self) -> None:
        run = _fake_run(stderr="Please sign in", code=1)
        with pytest.raises(UsageApiAuthExpired):
            self._source(run).read()

    def test_another_failure_names_both_streams(self) -> None:
        run = _fake_run(stdout="out text", stderr="err text", code=3)
        with pytest.raises(UsageCaptureSpawnError, match=r"err text\nout text"):
            self._source(run).read()


class TestTheExecutableIsResolvedOnce:
    def test_a_bare_name_on_the_supervisors_path_is_the_absolute_path_everywhere(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy import AgyBackend
        from claude_task_runner.backends.agy.settings import AgySettings

        monkeypatch.setattr(
            "shutil.which", lambda name, *a, **k: f"/opt/agy/bin/{name}" if name == "agy" else None
        )
        cfg = AgySettings()
        assert cfg.resolved_executable() == "/opt/agy/bin/agy"
        assert AgyBackend._cfg(_settings_with(cfg)).resolved_executable() == "/opt/agy/bin/agy"

    def test_a_name_that_is_not_found_is_returned_as_written(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy.settings import AgySettings

        monkeypatch.setattr("shutil.which", lambda *a, **k: None)
        assert AgySettings(executable="no-such-agy").resolved_executable() == "no-such-agy"

    def test_the_usage_source_the_backend_builds_runs_the_resolved_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy import AgyBackend
        from claude_task_runner.config.schema import AccountSettings

        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/opt/agy/bin/{name}")
        account = AccountSettings(
            name="a.3p", backend="agy", pool="3p", config_dir=str(tmp_path), linux_user="x"
        )
        source = AgyBackend().usage_source(_settings_with(None), tmp_path, account)
        assert source._executable == "/opt/agy/bin/agy"  # type: ignore[attr-defined]

    def test_the_dispatch_default_is_the_resolved_path_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy import AgyBackend

        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/opt/agy/bin/{name}")
        assert AgyBackend().default_executable(_settings_with(None)) == "/opt/agy/bin/agy"


def _settings_with(cfg: Any) -> Any:
    """What the agy backend reads of the settings: ``backends`` (the defaults when empty)."""
    from types import SimpleNamespace

    return SimpleNamespace(backends={} if cfg is None else {"agy": cfg.model_dump()})


class TestTheEmptyDirectoryIsReachable:
    def test_a_tmpdir_under_a_directory_others_cannot_search_is_not_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy.workdir import empty_workdir

        sealed = tmp_path / "private"
        (sealed / "tmp").mkdir(parents=True)
        sealed.chmod(0o700)
        monkeypatch.setattr(tempfile, "tempdir", str(sealed / "tmp"))
        with empty_workdir("agy-test-") as made:
            assert not made.startswith(str(sealed))
            assert made.startswith("/tmp/agy-test-")
            assert Path(made).stat().st_mode & 0o777 == 0o755
        assert not Path(made).exists()

    def test_a_tmpdir_everyone_can_search_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy.workdir import empty_workdir

        open_dir = tmp_path / "open"
        open_dir.mkdir()
        # The test's own ancestors may be private on a shared host: judge only that this one is.
        monkeypatch.setattr(
            "claude_task_runner.backends.agy.workdir._enterable", lambda directory: True
        )
        monkeypatch.setattr(tempfile, "tempdir", str(open_dir))
        with empty_workdir("agy-test-") as made:
            assert made.startswith(str(open_dir / "agy-test-"))
