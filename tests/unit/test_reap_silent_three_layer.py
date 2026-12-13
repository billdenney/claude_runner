"""Tests for the three-layer silent-orphan reaper classification.

Layer 1 (in PR #57, here for context) — the dispatcher persists
``last_heartbeat_at`` per stream-json event, rate-limited.

Layer 2 — the dispatcher's monitor thread persists
``dispatcher_alive_at`` on a fixed cadence regardless of events. The
reaper consults BOTH fields: a fresh ``dispatcher_alive_at`` is
sufficient evidence that the dispatcher is alive, so the task is
HEALTHY even when ``last_heartbeat_at`` is stale (the "agent quiet
during a long Bash subprocess" case).

Layer 3 — when both fields are stale, the reaper performs a one-shot
bounded filesystem walk of the task's ``working_dir``. Recent
``st_mtime`` activity within ``zombie_verify_fs_activity_window_s``
proves the subprocess is doing useful work; the reaper refreshes
``last_heartbeat_at`` from the mtime and treats the task as HEALTHY.
The walk runs ONLY when the cheap signals already suggest a hang —
zero filesystem overhead when everything is healthy.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.config.schema import TaskCapsSettings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner.heartbeat import HeartbeatVerdict
from claude_task_runner.supervisor.reconcile_silent import (
    _FUTURE_MTIME_SLACK,
    KILL_STOP_REASON,
    STEADY_SILENT_STOP_REASON,
    ReapResult,
    _latest_mtime_in_tree,
    _mtime_problem,
    liveness_verdict,
    reap_silent_orphans_tick,
    reconcile_silent_orphans,
)

from ._worker_probe_stubs import worker_alive, worker_gone


def _queue(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _settings(
    *,
    alert: float = 300.0,
    kill: float = 0.0,
    fs_window: float = 600.0,
) -> TaskCapsSettings:
    return TaskCapsSettings(
        max_tokens_per_task=0,
        max_duration_s_per_task=0,
        heartbeat_silence_alert_s=alert,
        heartbeat_silence_kill_s=kill,
        zombie_verify_fs_activity_window_s=fs_window,
        # These tests seed pids they did not start (2, 5, 1234, ...) and grade
        # the silence layers; a stuck-sleep-loop scan from such a pid walks some
        # other process's tree. test_reap_stuck_sleep_loop.py covers that path.
        bash_poll_antipattern_kill=False,
    )


def _now() -> datetime:
    return datetime(2026, 6, 13, 12, 0, tzinfo=UTC)


def _seed_task_and_state(
    qd: Path,
    task_id: str,
    *,
    started_at: datetime,
    last_heartbeat_at: datetime | None = None,
    dispatcher_alive_at: datetime | None = None,
    pid: int | None = None,
    working_dir: Path | None = None,
    log_written_at: datetime | None = None,
) -> None:
    """Seed both the Task YAML (with working_dir) AND the state YAML
    so the FS verification step can find the worktree. ``log_written_at``
    gives the task a worker log last written then."""
    task = Task(
        id=task_id,
        title=task_id,
        prompt="p",
        working_dir=working_dir,
    )
    write_task_atomic(task, task_path_for(qd, task_id))
    state = TaskState(
        task_id=task_id,
        status="running",
        last_started_at=started_at,
        last_heartbeat_at=last_heartbeat_at,
        dispatcher_alive_at=dispatcher_alive_at,
        pid=pid,
        log_path=str(_worker_log(qd, task_id, log_written_at)) if log_written_at else None,
    )
    write_state_atomic(state, state_path_for(qd, task_id))


def _worker_log(qd: Path, task_id: str, written_at: datetime) -> Path:
    """A worker stream log whose last write (mtime) is ``written_at``."""
    log = qd / ".claude_task_runner" / "logs" / task_id / "attempt-1.stream.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"type":"tool_progress","tool_name":"Bash","elapsed_time_seconds":360}\n')
    os.utime(log, (written_at.timestamp(), written_at.timestamp()))
    return log


# ---------------------------------------------------------------------------
# Layer 2: dispatcher_alive_at short-circuits SILENT/KILL on a stale last_hb
# ---------------------------------------------------------------------------


def test_dispatcher_alive_fresh_makes_silent_hb_healthy(tmp_path: Path) -> None:
    """Agent emitted nothing for a long time (last_heartbeat_at stale)
    but the dispatcher monitor thread is alive and writing
    ``dispatcher_alive_at`` regularly. The reaper must NOT classify
    this as SILENT — it's a healthy run that happens to be in a long
    Bash subprocess or OAuth refresh, not a zombie."""
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=3600)
    # 1000s since the last stream-json event — would be KILL alone.
    stale_hb = _now() - timedelta(seconds=1000)
    # Dispatcher monitor wrote 10s ago — task is clearly alive.
    fresh_alive = _now() - timedelta(seconds=10)
    _seed_task_and_state(
        qd,
        "t-quiet-agent",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=fresh_alive,
        pid=1234,
    )

    results = reap_silent_orphans_tick(
        qd,
        {"t-quiet-agent"},
        settings=_settings(alert=300, kill=900),
        clock=FakeClock(_now()),
    )

    assert results == []
    assert load_state(state_path_for(qd, "t-quiet-agent")).status == "running"


def test_dispatcher_alive_stale_falls_through_to_hb(tmp_path: Path) -> None:
    """When dispatcher_alive_at is older than the alert threshold, the
    Layer-2 short-circuit doesn't fire — the reaper falls through to
    the normal last_heartbeat_at evaluation (and Layer 3 verification
    when both are stale)."""
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=1000)
    stale_alive = _now() - timedelta(seconds=900)
    _seed_task_and_state(
        qd,
        "t-both-stale",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=stale_alive,
        pid=5,
        working_dir=None,  # forces Layer 3 to skip
    )

    results = reap_silent_orphans_tick(
        qd,
        {"t-both-stale"},
        settings=_settings(alert=300, kill=900),
        clock=FakeClock(_now()),
        terminate_fn=lambda _pid: True,
        worker_probe_fn=worker_alive,
    )

    # Both stale + no working_dir = no FS check = act on KILL verdict.
    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.KILL


def test_dispatcher_alive_exactly_alert_old_still_short_circuits(tmp_path: Path) -> None:
    """The Layer-2 gate is inclusive: a dispatcher_alive_at exactly
    ``heartbeat_silence_alert_s`` old still proves a live monitor, so a
    task whose last_heartbeat_at alone would be SILENT is left untouched."""
    qd = _queue(tmp_path)
    _seed_task_and_state(
        qd,
        "t-alive-at-alert",
        started_at=_now() - timedelta(seconds=3600),
        # Past the 300s alert but short of the 600s stuck-sleep-loop bar,
        # so the /proc detector never runs.
        last_heartbeat_at=_now() - timedelta(seconds=500),
        dispatcher_alive_at=_now() - timedelta(seconds=300),
        pid=7,
        working_dir=None,
    )
    before = load_state(state_path_for(qd, "t-alive-at-alert"))

    results = reap_silent_orphans_tick(
        qd,
        {"t-alive-at-alert"},
        settings=_settings(alert=300, kill=0),
        clock=FakeClock(_now()),
    )

    assert results == []
    assert load_state(state_path_for(qd, "t-alive-at-alert")) == before


def test_dispatcher_alive_one_second_past_alert_falls_through(tmp_path: Path) -> None:
    """One second older than ``heartbeat_silence_alert_s``,
    dispatcher_alive_at no longer proves a live monitor, so the
    last_heartbeat_at verdict (SILENT) applies."""
    qd = _queue(tmp_path)
    _seed_task_and_state(
        qd,
        "t-alive-past-alert",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=500),
        dispatcher_alive_at=_now() - timedelta(seconds=301),
        pid=7,
        working_dir=None,
    )
    before = load_state(state_path_for(qd, "t-alive-past-alert"))

    results = reap_silent_orphans_tick(
        qd,
        {"t-alive-past-alert"},
        settings=_settings(alert=300, kill=0),
        clock=FakeClock(_now()),
        worker_probe_fn=worker_gone,
    )

    assert results == [
        ReapResult(
            task_id="t-alive-past-alert",
            verdict=HeartbeatVerdict.SILENT,
            silence_s=500.0,
            pid=7,
            sigtermed=False,
        )
    ]
    assert load_state(state_path_for(qd, "t-alive-past-alert")) == before.model_copy(
        update={
            "status": "possibly_hung",
            "stop_reason": STEADY_SILENT_STOP_REASON,
            "pid": None,
            "error": (
                "silent_steady_state: no sign of life within heartbeat_silence_alert_s=300 "
                "(agent heartbeat 500s ago, monitor tick 301s ago, worker log write none "
                "this attempt); its worker pid=7 is gone"
            ),
        }
    )


def test_dispatcher_alive_predates_started_treated_as_none(tmp_path: Path) -> None:
    """A dispatcher_alive_at older than the current attempt's
    last_started_at belongs to a previous (finished) run. The same
    baseline-correction trick used for last_heartbeat_at must apply to
    dispatcher_alive_at, otherwise the Layer-2 short-circuit would
    erroneously fire on a prior-run stale value."""
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=1000)
    # dispatcher_alive_at from a previous attempt — older than started_at.
    prior_run_alive = _now() - timedelta(days=2)
    _seed_task_and_state(
        qd,
        "t-stale-alive",
        started_at=started,
        last_heartbeat_at=None,
        dispatcher_alive_at=prior_run_alive,
        pid=8,
        working_dir=None,
    )

    results = reap_silent_orphans_tick(
        qd,
        {"t-stale-alive"},
        settings=_settings(alert=300, kill=900),
        clock=FakeClock(_now()),
        terminate_fn=lambda _pid: True,
        worker_probe_fn=worker_alive,
    )

    # Silence = now - started_at = 1000s > kill=900 → KILL.
    # If the prior-run dispatcher_alive_at had been honoured we would
    # have falsely treated this as HEALTHY.
    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.KILL
    assert results[0].silence_s == 1000.0


def test_legacy_state_yaml_without_dispatcher_alive_at(
    tmp_path: Path, live_worker_pid: int
) -> None:
    """Pre-Layer-2 state YAMLs don't carry dispatcher_alive_at. The
    reaper falls back to the last_heartbeat_at-only path so an upgrade
    doesn't reap every running task."""
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=3600)
    fresh_hb = _now() - timedelta(seconds=10)
    _seed_task_and_state(
        qd,
        "t-legacy",
        started_at=started,
        last_heartbeat_at=fresh_hb,
        dispatcher_alive_at=None,  # legacy
        pid=live_worker_pid,
        working_dir=None,
    )

    results = reap_silent_orphans_tick(
        qd,
        {"t-legacy"},
        settings=_settings(alert=300, kill=900),
        clock=FakeClock(_now()),
    )

    assert results == []
    assert load_state(state_path_for(qd, "t-legacy")).status == "running"


# ---------------------------------------------------------------------------
# Layer 3: filesystem activity verification
# ---------------------------------------------------------------------------


def test_fs_recent_mtime_makes_silent_healthy(tmp_path: Path) -> None:
    """Both heartbeat fields are stale, but the working_dir has fresh
    file modifications — a long-running Bash subprocess writing files
    without emitting stream-json events. The reaper must treat as
    HEALTHY and refresh ``last_heartbeat_at`` from the mtime so the
    next pass starts from a fresh baseline."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=2000)

    _seed_task_and_state(
        qd,
        "t-busy-fs",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )

    # Synthetic recent file modification (60s ago — well inside the
    # default 600s FS window).
    fresh_mtime_unix = (_now() - timedelta(seconds=60)).timestamp()

    def stub_mtime(_path: Path, _now: datetime) -> float | None:
        return fresh_mtime_unix

    results = reap_silent_orphans_tick(
        qd,
        {"t-busy-fs"},
        settings=_settings(alert=300, kill=900, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=stub_mtime,
    )

    assert results == []
    reloaded = load_state(state_path_for(qd, "t-busy-fs"))
    assert reloaded.status == "running"
    # last_heartbeat_at refreshed from the mtime.
    assert reloaded.last_heartbeat_at is not None
    assert reloaded.last_heartbeat_at == datetime.fromtimestamp(fresh_mtime_unix, tz=UTC)


def test_fs_stale_mtime_still_kills(tmp_path: Path) -> None:
    """Both heartbeat fields stale, and the working_dir's latest mtime
    is also outside the FS window — that's a real zombie. The reaper
    proceeds with the SILENT/KILL action."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=2000)
    _seed_task_and_state(
        qd,
        "t-zombie",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=None,
        pid=99,
        working_dir=work,
    )

    # Latest mtime is 1h ago — well past the default 600s window.
    stale_mtime_unix = (_now() - timedelta(seconds=3600)).timestamp()

    def stub_mtime(_path: Path, _now: datetime) -> float | None:
        return stale_mtime_unix

    calls: list[int] = []

    def recorder(pid: int) -> bool:
        calls.append(pid)
        return True

    results = reap_silent_orphans_tick(
        qd,
        {"t-zombie"},
        settings=_settings(alert=300, kill=900, fs_window=600),
        clock=FakeClock(_now()),
        terminate_fn=recorder,
        worker_probe_fn=worker_alive,
        fs_mtime_fn=stub_mtime,
    )

    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.KILL
    assert calls == [99]
    reloaded = load_state(state_path_for(qd, "t-zombie"))
    assert reloaded.status == "failed"
    assert reloaded.stop_reason == KILL_STOP_REASON


def test_fs_mtime_exactly_window_old_counts_as_activity(tmp_path: Path) -> None:
    """The Layer-3 window is inclusive: an mtime exactly
    ``zombie_verify_fs_activity_window_s`` old still proves activity, so
    the task stays running with last_heartbeat_at refreshed to the mtime."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    _seed_task_and_state(
        qd,
        "t-fs-at-window",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    before = load_state(state_path_for(qd, "t-fs-at-window"))
    mtime = _now() - timedelta(seconds=600)

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-at-window"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=lambda _path, _now: mtime.timestamp(),
    )

    assert results == []
    assert load_state(state_path_for(qd, "t-fs-at-window")) == before.model_copy(
        update={"last_heartbeat_at": mtime}
    )


def _seed_fs_attempt(tmp_path: Path, task_id: str, started: datetime) -> Path:
    """A running task started at ``started`` with no heartbeat of its own, and its queue."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    _seed_task_and_state(
        qd,
        task_id,
        started_at=started,
        last_heartbeat_at=None,
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    return qd


def test_fs_mtime_from_before_this_attempt_is_not_activity(tmp_path: Path) -> None:
    """A file last written more than the clock-skew slack before the attempt started, though
    within the 600 s window, is an earlier attempt's: it must neither hide the silent worker
    nor become its heartbeat."""
    started = _now() - timedelta(seconds=400)
    qd = _seed_fs_attempt(tmp_path, "t-fs-before-start", started)
    mtime = started - _FUTURE_MTIME_SLACK - timedelta(seconds=1)

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-before-start"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=lambda _path, _now: mtime.timestamp(),
        worker_probe_fn=worker_gone,
    )

    assert [(r.task_id, r.verdict, r.silence_s) for r in results] == [
        ("t-fs-before-start", HeartbeatVerdict.SILENT, 400.0)
    ]
    after = load_state(state_path_for(qd, "t-fs-before-start"))
    assert after.status == "possibly_hung"
    assert after.last_heartbeat_at is None


@pytest.mark.parametrize(
    ("offset", "id_"),
    [
        (timedelta(0), "at-start"),
        (-timedelta(seconds=1), "one-second-before"),
        (-_FUTURE_MTIME_SLACK, "exactly-the-slack-before"),
    ],
)
def test_fs_mtime_up_to_the_slack_before_the_start_is_activity_dated_at_the_start(
    tmp_path: Path, offset: timedelta, id_: str
) -> None:
    """The slack that lets an mtime run ahead of now lets one trail the start: a shared file
    system's clock may be that far behind. The heartbeat is the start, never earlier, since an
    earlier one would be read as an earlier attempt's."""
    started = _now() - timedelta(seconds=400)
    qd = _seed_fs_attempt(tmp_path, f"t-fs-{id_}", started)
    mtime = started + offset

    results = reap_silent_orphans_tick(
        qd,
        {f"t-fs-{id_}"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=lambda _path, _now: mtime.timestamp(),
    )

    assert results == []
    assert load_state(state_path_for(qd, f"t-fs-{id_}")).last_heartbeat_at == started


def test_fs_mtime_a_little_ahead_of_now_is_a_heartbeat_of_now(tmp_path: Path) -> None:
    """A heartbeat dated after now makes the liveness verdict raise until now catches up."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    _seed_task_and_state(
        qd,
        "t-fs-ahead",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    ahead = _now() + timedelta(seconds=5)

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-ahead"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=lambda _path, _now: ahead.timestamp(),
    )

    assert results == []
    assert load_state(state_path_for(qd, "t-fs-ahead")).last_heartbeat_at == _now()


def test_fs_mtime_one_second_past_window_is_not_activity(tmp_path: Path) -> None:
    """One second older than ``zombie_verify_fs_activity_window_s``, the
    mtime proves nothing: the heartbeat verdict (SILENT) applies and
    last_heartbeat_at is not refreshed."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    _seed_task_and_state(
        qd,
        "t-fs-past-window",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    before = load_state(state_path_for(qd, "t-fs-past-window"))
    mtime = _now() - timedelta(seconds=601)

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-past-window"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=lambda _path, _now: mtime.timestamp(),
        worker_probe_fn=worker_gone,
    )

    assert results == [
        ReapResult(
            task_id="t-fs-past-window",
            verdict=HeartbeatVerdict.SILENT,
            silence_s=2000.0,
            pid=42,
            sigtermed=False,
        )
    ]
    assert load_state(state_path_for(qd, "t-fs-past-window")) == before.model_copy(
        update={
            "status": "possibly_hung",
            "stop_reason": STEADY_SILENT_STOP_REASON,
            "pid": None,
            "error": (
                "silent_steady_state: no sign of life within heartbeat_silence_alert_s=300 "
                "(agent heartbeat 2000s ago, monitor tick none this attempt, worker log "
                "write none this attempt); its worker pid=42 is gone"
            ),
        }
    )


@pytest.mark.parametrize(
    "mtime",
    [
        pytest.param(253402300800.0, id="year-10000"),
        pytest.param(1e20, id="past-time_t"),
    ],
)
def test_fs_mtime_no_datetime_can_hold_is_not_activity(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, mtime: float
) -> None:
    """A file mtime past year 9999 passes the window check (it lies in the
    future), but no datetime can hold it. It proves nothing: the FS check
    is skipped with a WARNING and the heartbeat verdict applies, exactly as
    for an mtime past the window. An injected ``fs_mtime_fn`` is held to
    the rule the default walk applies."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    _seed_task_and_state(
        qd,
        "t-fs-far-future",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    before = load_state(state_path_for(qd, "t-fs-far-future"))

    with caplog.at_level("WARNING", logger="claude_task_runner.supervisor.reconcile_silent"):
        results = reap_silent_orphans_tick(
            qd,
            {"t-fs-far-future"},
            settings=_settings(alert=300, kill=0, fs_window=600),
            clock=FakeClock(_now()),
            fs_mtime_fn=lambda _path, _now: mtime,
            worker_probe_fn=worker_gone,
        )

    assert [r.verdict for r in results] == [HeartbeatVerdict.SILENT]
    after = load_state(state_path_for(qd, "t-fs-far-future"))
    assert (after.status, after.last_heartbeat_at) == ("possibly_hung", before.last_heartbeat_at)
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "the newest file" in r.getMessage()
    ] == [
        f"silent-orphan reaper: t-fs-far-future: the newest file under {work} is one "
        "whose mtime no datetime can hold; skipping FS check"
    ]


def test_fs_mtime_dated_after_now_is_not_activity(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A file dated after now (a bogus touch, a clock step) proves nothing
    either. Counted, it would move the heartbeat into the future, and the
    task would never be reaped."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    _seed_task_and_state(
        qd,
        "t-fs-future",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    before = load_state(state_path_for(qd, "t-fs-future"))
    in_2100 = datetime(2100, 1, 1, tzinfo=UTC).timestamp()

    with caplog.at_level("WARNING", logger="claude_task_runner.supervisor.reconcile_silent"):
        results = reap_silent_orphans_tick(
            qd,
            {"t-fs-future"},
            settings=_settings(alert=300, kill=0, fs_window=600),
            clock=FakeClock(_now()),
            fs_mtime_fn=lambda _path, _now: in_2100,
            worker_probe_fn=worker_gone,
        )

    assert [r.verdict for r in results] == [HeartbeatVerdict.SILENT]
    after = load_state(state_path_for(qd, "t-fs-future"))
    assert (after.status, after.last_heartbeat_at) == ("possibly_hung", before.last_heartbeat_at)
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "the newest file" in r.getMessage()
    ] == [
        f"silent-orphan reaper: t-fs-future: the newest file under {work} is one "
        "dated after now; skipping FS check"
    ]


def test_the_walk_leaves_out_an_mtime_dated_after_now(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A stray file dated 2100 is the maximum; left out, the file written a
    minute ago wins. One WARNING names it; the next walk adds none."""
    work = tmp_path / "work"
    work.mkdir()
    now = datetime.now(UTC)
    recent = work / "recent_output.txt"
    recent.write_text("x")
    recent_at = now - timedelta(seconds=60)
    os.utime(recent, (recent_at.timestamp(), recent_at.timestamp()))
    stray = work / "stray.bin"
    stray.write_text("x")
    in_2100 = datetime(2100, 1, 1, tzinfo=UTC).timestamp()
    os.utime(stray, (in_2100, in_2100))

    with caplog.at_level("WARNING", logger="claude_task_runner.supervisor.reconcile_silent"):
        walks = [_latest_mtime_in_tree(work, now), _latest_mtime_in_tree(work, now)]

    assert walks == [recent_at.timestamp(), recent_at.timestamp()]
    assert _walk_warnings(caplog) == [
        f"silent-orphan reaper: leaving out 1 file(s) under {work} dated after now, "
        f"e.g. {stray}; each such file is reported once"
    ]


def _mixed_tree(root: Path, recent_at: datetime) -> tuple[Path, Path]:
    """``root/work`` holding a file written at ``recent_at`` and a stray file
    whose mtime is past year 9999 (``root`` is on tmpfs, which keeps it)."""
    work = root / "work"
    work.mkdir()
    recent = work / "recent_output.txt"
    recent.write_text("x")
    os.utime(recent, (recent_at.timestamp(), recent_at.timestamp()))
    stray = work / "stray.bin"
    stray.write_text("x")
    os.utime(stray, (253402300800, 253402300800))
    return work, stray


def test_the_walk_leaves_out_an_mtime_no_datetime_can_hold(
    far_future_mtime_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The newest usable mtime wins, not the stray's: as the maximum it
    would hide every other file. One WARNING names the count and a path;
    the reaper walks the tree on every pass, and the next walk adds none."""
    recent_at = _now() - timedelta(seconds=60)
    work, stray = _mixed_tree(far_future_mtime_dir, recent_at)

    with caplog.at_level("WARNING", logger="claude_task_runner.supervisor.reconcile_silent"):
        walks = [
            _latest_mtime_in_tree(work, datetime.now(UTC)),
            _latest_mtime_in_tree(work, datetime.now(UTC)),
        ]

    assert walks == [recent_at.timestamp(), recent_at.timestamp()]
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"silent-orphan reaper: leaving out 1 file(s) under {work} whose mtime no "
        f"datetime can hold, e.g. {stray}; each such file is reported once"
    ]


def _walk_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and r.name == "claude_task_runner.supervisor.reconcile_silent"
    ]


def test_one_warning_counts_the_strays_a_walk_has_not_reported(
    far_future_mtime_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Two strays make one WARNING with a count of two, naming either one
    (the walk's order is the directory's). A third, added before the next
    walk, is the only one that walk reports."""
    recent_at = _now() - timedelta(seconds=60)
    work, stray = _mixed_tree(far_future_mtime_dir, recent_at)
    second = work / "second.bin"
    second.write_text("x")
    os.utime(second, (253402300801, 253402300801))

    with caplog.at_level("WARNING", logger="claude_task_runner.supervisor.reconcile_silent"):
        first_walk = _latest_mtime_in_tree(work, datetime.now(UTC))
        third = work / "third.bin"
        third.write_text("x")
        os.utime(third, (253402300802, 253402300802))
        second_walk = _latest_mtime_in_tree(work, datetime.now(UTC))

    assert (first_walk, second_walk) == (recent_at.timestamp(), recent_at.timestamp())
    warnings = _walk_warnings(caplog)
    assert len(warnings) == 2, warnings
    assert warnings[0] in [
        f"silent-orphan reaper: leaving out 2 file(s) under {work} whose mtime no "
        f"datetime can hold, e.g. {example}; each such file is reported once"
        for example in (stray, second)
    ]
    assert warnings[1] == (
        f"silent-orphan reaper: leaving out 1 file(s) under {work} whose mtime no "
        f"datetime can hold, e.g. {third}; each such file is reported once"
    )


def test_the_walk_searches_a_directory_whose_own_mtime_is_left_out(
    far_future_mtime_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory's own mtime is left out like a file's, but what it
    holds is still walked: the file written inside it is the newest."""
    work = far_future_mtime_dir / "work"
    sub = work / "sub"
    sub.mkdir(parents=True)
    recent_at = _now() - timedelta(seconds=60)
    inside = sub / "output.txt"
    inside.write_text("x")
    os.utime(inside, (recent_at.timestamp(), recent_at.timestamp()))
    os.utime(sub, (253402300800, 253402300800))

    with caplog.at_level("WARNING", logger="claude_task_runner.supervisor.reconcile_silent"):
        assert _latest_mtime_in_tree(work, datetime.now(UTC)) == recent_at.timestamp()

    assert _walk_warnings(caplog) == [
        f"silent-orphan reaper: leaving out 1 file(s) under {work} whose mtime no "
        f"datetime can hold, e.g. {sub}; each such file is reported once"
    ]


_OUT_OF_RANGE = "whose mtime no datetime can hold"
_END_OF_TIME = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
"""A ``now`` no mtime a datetime can hold lies after, for the range checks."""


@pytest.mark.parametrize(
    ("mtime", "problem"),
    [
        pytest.param(0.0, None, id="epoch"),
        pytest.param(-1.0, None, id="before-epoch"),
        pytest.param(-62135596800.0, None, id="first-second-of-year-1"),
        pytest.param(-62135596801.0, _OUT_OF_RANGE, id="year-0"),
        pytest.param(-1e20, _OUT_OF_RANGE, id="before-time_t"),
        pytest.param(253402300799.0, None, id="last-second-of-9999"),
        pytest.param(253402300800.0, _OUT_OF_RANGE, id="year-10000"),
        pytest.param(1e20, _OUT_OF_RANGE, id="past-time_t"),
        pytest.param(float("nan"), _OUT_OF_RANGE, id="nan"),
        pytest.param(float("inf"), _OUT_OF_RANGE, id="inf"),
        pytest.param(float("-inf"), _OUT_OF_RANGE, id="-inf"),
    ],
)
def test_mtime_problem_range_known_answers(mtime: float, problem: str | None) -> None:
    """A datetime can hold an mtime from the first second of year 1 to the
    last second of 9999."""
    assert _mtime_problem(mtime, _END_OF_TIME) == problem


@pytest.mark.parametrize(
    ("offset_s", "problem"),
    [
        pytest.param(-3600.0, None, id="an-hour-ago"),
        pytest.param(0.0, None, id="now"),
        pytest.param(60.0, None, id="a-minute-ahead"),
        pytest.param(61.0, "dated after now", id="past-the-slack"),
        pytest.param(86400.0 * 365 * 74, "dated after now", id="year-2100"),
    ],
)
def test_mtime_problem_after_now_known_answers(offset_s: float, problem: str | None) -> None:
    """An mtime up to a minute after ``now`` still counts: a file written
    while a reaper pass runs is dated after the ``now`` the pass took when
    it started. Later than that, it is no sign of life."""
    assert _mtime_problem(_now().timestamp() + offset_s, _now()) == problem


def test_a_stray_far_future_file_does_not_hide_recent_activity(far_future_mtime_dir: Path) -> None:
    """End to end with the real walk: a file written a minute ago keeps the
    silent task HEALTHY, with its heartbeat refreshed to that write, even
    beside a file whose mtime is past year 9999."""
    qd = _queue(far_future_mtime_dir)
    recent_at = _now() - timedelta(seconds=60)
    work, _stray = _mixed_tree(far_future_mtime_dir, recent_at)
    _seed_task_and_state(
        qd,
        "t-fs-mixed",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        dispatcher_alive_at=None,
        pid=42,
        working_dir=work,
    )
    before = load_state(state_path_for(qd, "t-fs-mixed"))

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-mixed"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
    )

    assert results == []
    assert load_state(state_path_for(qd, "t-fs-mixed")) == before.model_copy(
        update={"last_heartbeat_at": recent_at}
    )


def test_fs_check_skipped_when_no_working_dir(tmp_path: Path) -> None:
    """Tasks without a working_dir (research/analysis) skip the FS
    check entirely and proceed with the heartbeat verdict."""
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=500)
    _seed_task_and_state(
        qd,
        "t-no-workdir",
        started_at=started,
        last_heartbeat_at=stale_hb,
        pid=7,
        working_dir=None,
    )

    fs_calls = {"n": 0}

    def stub_mtime(_path: Path, _now: datetime) -> float | None:
        fs_calls["n"] += 1
        return None

    results = reap_silent_orphans_tick(
        qd,
        {"t-no-workdir"},
        settings=_settings(alert=300, kill=0),
        clock=FakeClock(_now()),
        fs_mtime_fn=stub_mtime,
    )

    # Verdict is SILENT (alert=300 < silence=500, kill=0 disabled).
    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.SILENT
    assert results[0].silence_s == 500.0
    # FS check was NOT invoked — no working_dir to walk.
    assert fs_calls["n"] == 0


def test_fs_check_skipped_when_task_yaml_missing(tmp_path: Path) -> None:
    """If the Task YAML is missing (the supervisor's state map outran
    the on-disk todo dir, or the operator deleted it), the FS check
    silently skips and the reaper proceeds with the heartbeat verdict.
    Don't crash on a stale state YAML pointing at no task."""
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=500)
    # Seed the STATE only; no Task YAML.
    state = TaskState(
        task_id="t-orphan",
        status="running",
        last_started_at=started,
        last_heartbeat_at=stale_hb,
        pid=3,
    )
    write_state_atomic(state, state_path_for(qd, "t-orphan"))

    fs_calls = {"n": 0}

    def stub_mtime(_path: Path, _now: datetime) -> float | None:
        fs_calls["n"] += 1
        return None

    results = reap_silent_orphans_tick(
        qd,
        {"t-orphan"},
        settings=_settings(alert=300, kill=0),
        clock=FakeClock(_now()),
        fs_mtime_fn=stub_mtime,
    )

    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.SILENT
    assert fs_calls["n"] == 0


def test_fs_check_skipped_when_function_raises(tmp_path: Path) -> None:
    """An exception from the FS walk (permission error walking a
    foreign worktree, etc.) is swallowed — proceed with the
    heartbeat verdict rather than crashing the whole reaper pass."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=500)
    _seed_task_and_state(
        qd,
        "t-fs-error",
        started_at=started,
        last_heartbeat_at=stale_hb,
        pid=4,
        working_dir=work,
    )

    def boom(_path: Path, _now: datetime) -> float | None:
        raise OSError("permission denied")

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-error"},
        settings=_settings(alert=300, kill=0),
        clock=FakeClock(_now()),
        fs_mtime_fn=boom,
    )

    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.SILENT


def test_fs_check_not_invoked_when_dispatcher_alive_fresh(
    tmp_path: Path, live_worker_pid: int
) -> None:
    """Layer 3 must be gated on the Layer-2 short-circuit failing.
    When ``dispatcher_alive_at`` is fresh, the reaper returns HEALTHY
    without ever running the filesystem walk — zero FS overhead in
    the common case."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=500)
    fresh_alive = _now() - timedelta(seconds=15)
    _seed_task_and_state(
        qd,
        "t-cheap-healthy",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=fresh_alive,
        pid=live_worker_pid,
        working_dir=work,
    )

    fs_calls = {"n": 0}

    def stub_mtime(_path: Path, _now: datetime) -> float | None:
        fs_calls["n"] += 1
        return None

    results = reap_silent_orphans_tick(
        qd,
        {"t-cheap-healthy"},
        settings=_settings(alert=300, kill=0, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=stub_mtime,
    )

    assert results == []
    assert fs_calls["n"] == 0  # FS check never invoked.


# ---------------------------------------------------------------------------
# Helper: _latest_mtime_in_tree on a real filesystem
# ---------------------------------------------------------------------------


def test_latest_mtime_finds_recent_file(tmp_path: Path) -> None:
    """The bounded walk returns the most recent mtime in the tree."""
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.txt").write_text("hello")
    sub = root / "subdir"
    sub.mkdir()
    (sub / "b.txt").write_text("world")

    latest = _latest_mtime_in_tree(root, datetime.now(UTC))
    assert latest is not None
    # Both files were just written; the latest mtime should be at least
    # as recent as the last write.
    assert latest > 0


def test_latest_mtime_skips_noisy_dirs(tmp_path: Path) -> None:
    """``.git`` (and friends) must be skipped — their mtimes don't
    correlate with the agent's activity."""
    import os as _os
    import time as _time

    root = tmp_path / "tree"
    root.mkdir()
    real_file = root / "report.md"
    real_file.write_text("real work")
    real_mtime = real_file.stat().st_mtime

    # Simulate a much-newer .git mtime (a VCS-internal write the agent
    # didn't do).
    git = root / ".git"
    git.mkdir()
    noisy = git / "HEAD"
    noisy.write_text("ref: refs/heads/main")
    newer = real_mtime + 1000
    _os.utime(noisy, (newer, newer))
    _ = _time  # quiet pyflakes when run on an older test selector

    latest = _latest_mtime_in_tree(root, datetime.now(UTC))
    assert latest is not None
    # The .git mtime is bigger but was skipped; the latest visible
    # mtime is the report's.
    assert latest < newer


def test_latest_mtime_handles_missing_root() -> None:
    """A nonexistent root returns None rather than raising."""
    assert _latest_mtime_in_tree(Path("/no/such/path/exists/here"), datetime.now(UTC)) is None


def test_latest_mtime_handles_max_depth(tmp_path: Path) -> None:
    """Files beyond ``max_depth`` levels are invisible to the walk."""
    import os as _os

    root = tmp_path / "tree"
    deep = root / "a" / "b" / "c" / "d" / "e" / "f"
    deep.mkdir(parents=True)
    too_deep = deep / "buried.txt"
    too_deep.write_text("very deep")

    shallow = root / "top.txt"
    shallow.write_text("on top")
    shallow_mtime = shallow.stat().st_mtime

    # Set the deep file's mtime far in the future so we can prove it
    # was ignored.
    far_future = shallow_mtime + 1_000_000
    _os.utime(too_deep, (far_future, far_future))

    # With max_depth=2 the deeply-buried file is invisible.
    latest = _latest_mtime_in_tree(root, datetime.now(UTC), max_depth=2)
    assert latest is not None
    assert latest < far_future


# ---------------------------------------------------------------------------
# Composition: Layer 2 dispatcher_alive_fresh wins over an old mtime
# ---------------------------------------------------------------------------


def test_dispatcher_alive_wins_even_when_fs_is_stale(tmp_path: Path, live_worker_pid: int) -> None:
    """If the cheap signal (dispatcher_alive_at fresh) says HEALTHY,
    no FS walk happens — even when the worktree mtime would have been
    stale. Proves the layered order: cheap signals first."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=2000)
    fresh_alive = _now() - timedelta(seconds=15)
    _seed_task_and_state(
        qd,
        "t-cheap-wins",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=fresh_alive,
        pid=live_worker_pid,
        working_dir=work,
    )

    def fail_if_called(_path: Path, _now: datetime) -> float | None:
        raise AssertionError("FS check must not run when dispatcher_alive_at is fresh")

    results = reap_silent_orphans_tick(
        qd,
        {"t-cheap-wins"},
        settings=_settings(alert=300, kill=900),
        clock=FakeClock(_now()),
        fs_mtime_fn=fail_if_called,
    )

    assert results == []


def test_steady_silent_stop_reason_used_when_no_fs_evidence(tmp_path: Path) -> None:
    """Sanity-check that when the FS check finds no evidence, the
    per-tick pass writes ``STEADY_SILENT_STOP_REASON`` (not the startup
    pass's reason)."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=500)
    _seed_task_and_state(
        qd,
        "t-stale-fs",
        started_at=started,
        last_heartbeat_at=stale_hb,
        pid=2,
        working_dir=work,
    )

    def no_activity(_path: Path, _now: datetime) -> float | None:
        return None

    results = reap_silent_orphans_tick(
        qd,
        {"t-stale-fs"},
        settings=_settings(alert=300, kill=0),
        clock=FakeClock(_now()),
        fs_mtime_fn=no_activity,
        worker_probe_fn=worker_gone,
    )

    assert len(results) == 1
    assert results[0].verdict is HeartbeatVerdict.SILENT
    reloaded = load_state(state_path_for(qd, "t-stale-fs"))
    assert reloaded.status == "possibly_hung"
    assert reloaded.stop_reason == STEADY_SILENT_STOP_REASON


def test_fs_refresh_recheck_failure_treated_as_healthy_not_demoted(tmp_path: Path) -> None:
    """When the Layer-3 FS check confirms recent activity but the
    pre-write recheck-load then fails (the state file got corrupted /
    partially written between the FS walk and the refresh write), the
    reaper must NOT demote — the task was just proven HEALTHY by the
    filesystem, so it's left untouched with no reap result.

    Exercises the ``recheck_failed`` branch of ``DemoteOutcome`` on the
    FS-refresh path: a recheck fault is distinct from a benign
    dispatcher finalize, but both correctly yield "HEALTHY this pass".
    Determinism: the state YAML is corrupted from inside ``fs_mtime_fn``,
    which the reaper calls immediately before the refresh write's
    recheck-load — so the recheck-load is guaranteed to hit invalid
    YAML."""
    qd = _queue(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    started = _now() - timedelta(seconds=3600)
    stale_hb = _now() - timedelta(seconds=2000)  # KILL band absent kill cap
    sp = state_path_for(qd, "t-fs-recheck-fail")
    _seed_task_and_state(
        qd,
        "t-fs-recheck-fail",
        started_at=started,
        last_heartbeat_at=stale_hb,
        dispatcher_alive_at=None,
        pid=55,
        working_dir=work,
    )

    fresh_mtime_unix = (_now() - timedelta(seconds=60)).timestamp()

    def stub_mtime_then_corrupt(_path: Path, _now: datetime) -> float | None:
        # Report fresh activity (forces the refresh path), then corrupt
        # the state file so the refresh write's recheck-load raises.
        sp.write_text("not: valid: yaml: ][", encoding="utf-8")
        return fresh_mtime_unix

    calls: list[int] = []

    def recorder(pid: int) -> bool:
        calls.append(pid)
        return True

    results = reap_silent_orphans_tick(
        qd,
        {"t-fs-recheck-fail"},
        settings=_settings(alert=300, kill=900, fs_window=600),
        clock=FakeClock(_now()),
        terminate_fn=recorder,
        worker_probe_fn=worker_alive,
        fs_mtime_fn=stub_mtime_then_corrupt,
    )

    # FS proved activity → HEALTHY this pass → no reap result, no SIGTERM.
    assert results == []
    assert calls == []
    # The corrupt file was NOT overwritten with a demotion; the reaper
    # stood down and left it for a later pass / operator inspection.
    assert sp.read_text(encoding="utf-8") == "not: valid: yaml: ]["


# ---------------------------------------------------------------------------
# Layer 2: the worker's own log writes are a sign of life
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pass_name", ["startup", "tick"])
def test_fresh_worker_log_keeps_a_kill_level_silence_alive(tmp_path: Path, pass_name: str) -> None:
    """A long Bash call: 1000 s without an event the agent heartbeat counts,
    no monitor tick (none ran, or it died), past ``heartbeat_silence_kill_s``.
    The worker wrote its log 30 s ago, so neither pass kills or parks it."""
    qd = _queue(tmp_path)
    _seed_task_and_state(
        qd,
        "t-tool-call",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=1000),
        pid=1234,
        log_written_at=_now() - timedelta(seconds=30),
    )
    before = load_state(state_path_for(qd, "t-tool-call"))
    terminated: list[int] = []

    settings = _settings(alert=300, kill=900)
    clock = FakeClock(_now())

    def terminate(pid: int) -> bool:
        terminated.append(pid)
        return True

    if pass_name == "startup":
        results = reconcile_silent_orphans(
            qd, settings=settings, clock=clock, terminate_fn=terminate, worker_probe_fn=worker_alive
        )
    else:
        results = reap_silent_orphans_tick(
            qd,
            {"t-tool-call"},
            settings=settings,
            clock=clock,
            terminate_fn=terminate,
            worker_probe_fn=worker_alive,
        )

    assert results == []
    assert terminated == []
    assert load_state(state_path_for(qd, "t-tool-call")) == before


def test_worker_log_one_second_past_alert_is_no_sign_of_life(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    _seed_task_and_state(
        qd,
        "t-log",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=None,
        pid=1234,
        log_written_at=_now() - timedelta(seconds=301),
    )
    state = load_state(state_path_for(qd, "t-log"))
    assert liveness_verdict(state, settings=_settings(alert=300, kill=900), now=_now()) is (
        HeartbeatVerdict.KILL
    )


@pytest.mark.parametrize(
    ("heartbeat_age_s", "alive_age_s", "log_age_s", "verdict"),
    [
        (10, None, None, HeartbeatVerdict.HEALTHY),
        (400, None, None, HeartbeatVerdict.SILENT),
        (1000, None, None, HeartbeatVerdict.KILL),
        (1000, 20, None, HeartbeatVerdict.HEALTHY),
        (1000, 301, None, HeartbeatVerdict.KILL),
        (1000, None, 20, HeartbeatVerdict.HEALTHY),
        (1000, 400, 300, HeartbeatVerdict.HEALTHY),
        (400, 400, 400, HeartbeatVerdict.SILENT),
    ],
)
def test_liveness_verdict_known_answers(
    tmp_path: Path,
    heartbeat_age_s: int,
    alive_age_s: int | None,
    log_age_s: int | None,
    verdict: HeartbeatVerdict,
) -> None:
    """The verdict adoption reads: HEALTHY when the monitor tick or the
    worker log is within the 300 s alert window, else the heartbeat's
    verdict (SILENT past 300 s, KILL past 900 s)."""
    qd = _queue(tmp_path)
    _seed_task_and_state(
        qd,
        "t-v",
        started_at=_now() - timedelta(seconds=3600),
        last_heartbeat_at=_now() - timedelta(seconds=heartbeat_age_s),
        dispatcher_alive_at=(
            _now() - timedelta(seconds=alive_age_s) if alive_age_s is not None else None
        ),
        pid=1234,
        log_written_at=_now() - timedelta(seconds=log_age_s) if log_age_s is not None else None,
    )
    state = load_state(state_path_for(qd, "t-v"))
    assert liveness_verdict(state, settings=_settings(alert=300, kill=900), now=_now()) is verdict


def test_liveness_verdict_cannot_grade_without_a_start(tmp_path: Path) -> None:
    state = TaskState(task_id="t-x", status="running", last_started_at=None, pid=1234)
    assert liveness_verdict(state, settings=_settings(), now=_now()) is None
