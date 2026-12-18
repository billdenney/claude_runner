"""How the supervisor around the lease path treats a leased task (ADR-0048): which
dispatch it gets, the restart admission, the followers a restart starts, the silent
reaper's skip, the record write and the pushed-commit check."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.agent.protocol import (
    HelloRequest,
    PushRequest,
    RenewStatus,
    ResultRequest,
)
from claude_task_runner.clock import FakeClock, RealClock
from claude_task_runner.config.loader import load_settings
from claude_task_runner.config.schema import (
    AccountSettings,
    AgentApiSettings,
    AgentEntry,
    Settings,
    TaskCapsSettings,
)
from claude_task_runner.filelock import LockTimeout
from claude_task_runner.queue import store as store_mod
from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import (
    load_state,
    load_task,
    queue_runtime_dir,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import lease_dispatch as lease_dispatch_mod
from claude_task_runner.runner import orchestrator as orchestrator_mod
from claude_task_runner.runner.dispatcher import (
    WorkerProbe,
    _unpushed_commits,
    _write_unless_finalized,
)
from claude_task_runner.runner.in_flight import DispatchSlot
from claude_task_runner.supervisor import account_pause
from claude_task_runner.supervisor import adoption as adoption_mod
from claude_task_runner.supervisor import agent_api as agent_api_mod
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor.agent_api import admission
from claude_task_runner.supervisor.leases import LeaseTable, Offer, lease_is_live, lease_path
from claude_task_runner.supervisor.reconcile_silent import reconcile_silent_orphans
from claude_task_runner.supervisor.states import SupervisorState

from ._worker_probe_stubs import probes

ACCOUNT = "agy1"


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _lease_file(queue_dir: Path, task_id: str, phase: str, attempt: int = 1) -> None:
    path = lease_path(queue_dir, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"phase": phase, "attempt": attempt}))


# -- the silent reaper ---------------------------------------------------------------


def _caps() -> TaskCapsSettings:
    return TaskCapsSettings(
        max_tokens_per_task=0,
        max_duration_s_per_task=0,
        heartbeat_silence_alert_s=300,
        heartbeat_silence_kill_s=0,
    )


@pytest.mark.parametrize(
    ("phase", "attempt", "reaped"),
    [
        ("held", 1, False),
        ("expired", 1, False),
        ("done", 1, False),
        ("released", 1, True),
        pytest.param("expired", 0, True, id="expired-of-an-earlier-attempt"),
    ],
)
def test_the_silent_reaper_leaves_a_task_with_a_live_lease_alone(
    queue_dir: Path, phase: str, attempt: int, reaped: bool
) -> None:
    now = datetime(2026, 6, 9, 12, 0, tzinfo=UTC)
    state = TaskState(
        task_id="t1",
        status="running",
        attempts=1,
        last_started_at=now - timedelta(seconds=600),
    )
    write_state_atomic(state, state_path_for(queue_dir, "t1"))
    _lease_file(queue_dir, "t1", phase, attempt)

    results = reconcile_silent_orphans(
        queue_dir, settings=_caps(), clock=FakeClock(now), worker_probe_fn=probes(WorkerProbe.DEAD)
    )

    assert [r.task_id for r in results] == (["t1"] if reaped else [])
    status = load_state(state_path_for(queue_dir, "t1")).status
    assert status == ("possibly_hung" if reaped else "running")


# -- the restart admission -----------------------------------------------------------


def _snapshot(state: SupervisorState) -> Any:
    snap = persist_mod.initial_snapshot(since=datetime.now(UTC), account_names=[ACCOUNT])
    accounts = {ACCOUNT: snap.accounts[ACCOUNT].model_copy(update={"state": state})}
    return snap.model_copy(update={"accounts": accounts})


def test_admission_lets_a_dispatching_account_restart(queue_dir: Path) -> None:
    admit = admission(queue_dir, lambda: _snapshot(SupervisorState.DISPATCHING))
    assert admit(ACCOUNT) is None


def test_admission_refuses_a_paused_account(queue_dir: Path) -> None:
    account_pause.set_paused(queue_dir, ACCOUNT, paused=True)
    admit = admission(queue_dir, lambda: _snapshot(SupervisorState.DISPATCHING))
    assert admit(ACCOUNT) == "account agy1 is paused"


def test_admission_refuses_a_throttled_account(queue_dir: Path) -> None:
    admit = admission(queue_dir, lambda: _snapshot(SupervisorState.THROTTLED_5H))
    assert admit(ACCOUNT) == "account agy1 is throttled_5h"


def test_admission_refuses_an_account_with_no_state(queue_dir: Path) -> None:
    admit = admission(queue_dir, lambda: _snapshot(SupervisorState.DISPATCHING))
    assert admit("other") == "account other has no state yet"


def test_admission_reads_the_latest_snapshot(queue_dir: Path) -> None:
    current = {"snap": _snapshot(SupervisorState.THROTTLED_5H)}
    admit = admission(queue_dir, lambda: current["snap"])
    assert admit(ACCOUNT) is not None
    current["snap"] = _snapshot(SupervisorState.IDLE)
    assert admit(ACCOUNT) is None


# -- the followers a restart starts ---------------------------------------------------


def _table(queue_dir: Path) -> LeaseTable:
    agent = AgentEntry(name="picasso", key_sha256=["0" * 64], accounts=[ACCOUNT])
    return LeaseTable(
        AgentApiSettings(),
        [agent],
        lambda account: "picasso" if account == ACCOUNT else None,
        RealClock(),
        queue_dir=queue_dir,
    )


def _held(queue_dir: Path, task_id: str, attempt: int) -> None:
    table = _table(queue_dir)
    table.offer(Offer(task_id, attempt, ACCOUNT, "agy-user", ["agy"], {}, "/w"))
    table.hello("picasso", HelloRequest(agent="picasso", accounts=[ACCOUNT], slots=1))
    assert table.take("picasso", 0) is not None


def _task_yaml(queue_dir: Path, task_id: str) -> None:
    (todo_dir(queue_dir) / f"{task_id}.yaml").write_text(
        f"id: {task_id}\ntitle: T\nprompt: p\n", encoding="utf-8"
    )


def test_a_restart_follows_each_lease_whose_task_runs_in_its_attempt(
    queue_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    followed: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        adoption_mod,
        "follow_lease",
        lambda **kw: followed.append((kw["task"].id, kw["account"], kw["linux_user"])),
    )
    for task_id, attempt, on_disk in [
        ("t-run", 2, ("running", 2)),
        ("t-later", 1, ("running", 2)),
        ("t-done", 1, ("completed", 1)),
    ]:
        _task_yaml(queue_dir, task_id)
        _held(queue_dir, task_id, attempt)
        status, attempts = on_disk
        write_state_atomic(
            TaskState(task_id=task_id, status=status, attempts=attempts),  # type: ignore[arg-type]
            state_path_for(queue_dir, task_id),
        )
    table = _table(queue_dir)
    table.load()
    slots: dict[str, DispatchSlot] = {}

    ids = adoption_mod.follow_held_leases(
        queue_dir,
        table=table,
        settings=_agent_settings(),
        clock=RealClock(),
        in_flight_slots=slots,
    )
    for slot in slots.values():
        slot.thread.join(timeout=5)

    assert ids == ["t-run"]
    assert list(slots) == ["t-run"]
    assert slots["t-run"].account == ACCOUNT
    assert followed == [("t-run", ACCOUNT, "agy-user")]
    stops = {tid: lease.stop for tid, lease in table._leases.items()}
    assert stops["t-run"] is None
    for task_id, why in (("t-later", "running in attempt 2"), ("t-done", "completed in attempt 1")):
        stop = stops[task_id]
        assert stop is not None and stop.status is RenewStatus.STOP, task_id
        assert why in stop.detail


def test_a_lease_whose_task_cannot_be_loaded_is_left_to_the_table(
    queue_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _held(queue_dir, "t1", 1)  # no Task YAML, no state
    table = _table(queue_dir)
    table.load()
    slots: dict[str, DispatchSlot] = {}

    ids = adoption_mod.follow_held_leases(
        queue_dir, table=table, settings=_agent_settings(), clock=RealClock(), in_flight_slots=slots
    )

    assert ids == [] and slots == {}
    assert "its state or Task cannot be loaded" in caplog.text
    assert table._leases["t1"].stop is None, "not stopped on a read failure"
    assert lease_path(queue_dir, "t1").exists()


def test_an_ended_lease_no_run_follows_is_forgotten(queue_dir: Path) -> None:
    _task_yaml(queue_dir, "t1")
    table = _table(queue_dir)
    table.offer(Offer("t1", 1, ACCOUNT, "agy-user", ["agy"], {}, "/w"))
    table.hello("picasso", HelloRequest(agent="picasso", accounts=[ACCOUNT], slots=1))
    grant = table.take("picasso", 0)
    assert grant is not None
    table.result("picasso", ResultRequest(task_id="t1", token=grant.token, exit_code=0))
    table.push("picasso", PushRequest(task_id="t1", token=grant.token, status="nothing"))
    write_state_atomic(
        TaskState(task_id="t1", status="completed", attempts=1), state_path_for(queue_dir, "t1")
    )

    ids = adoption_mod.follow_held_leases(
        queue_dir,
        table=table,
        settings=_agent_settings(),
        clock=RealClock(),
        in_flight_slots={},
    )

    assert ids == []
    assert table.phase("t1") is None
    assert not lease_path(queue_dir, "t1").exists()


# -- routing in the dispatch thread ---------------------------------------------------


def _agent_settings() -> Settings:
    settings = load_settings(None)
    return settings.model_copy(
        update={
            "accounts": [AccountSettings(name=ACCOUNT, config_dir="")],
            "agents": [AgentEntry(name="picasso", key_sha256=["0" * 64], accounts=[ACCOUNT])],
        }
    )


@pytest.mark.parametrize("with_table", [True, False])
def test_an_account_an_agent_serves_is_dispatched_on_a_lease(
    queue_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    with_table: bool,
) -> None:
    _task_yaml(queue_dir, "t1")
    task = load_task(task_path_for(queue_dir, "t1"))
    owned: list[Any] = []
    leased: list[Any] = []
    monkeypatch.setattr(dispatcher_mod, "dispatch", lambda **kw: owned.append(kw))
    monkeypatch.setattr(lease_dispatch_mod, "dispatch_by_lease", lambda **kw: leased.append(kw))
    table = _table(queue_dir) if with_table else None

    orchestrator_mod._dispatch_one_safely(
        task,
        queue_dir,
        _agent_settings(),
        RealClock(),
        "claude",
        "",
        "agy-user",
        ACCOUNT,
        lease_table=table,
    )

    assert owned == []
    if with_table:
        assert [kw["table"] for kw in leased] == [table]
        assert leased[0]["linux_user"] == "agy-user"
    else:
        assert leased == []
        assert "served by an agent, and this supervisor serves no lease API" in caplog.text


def test_an_account_no_agent_serves_is_dispatched_as_before(
    queue_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task_yaml(queue_dir, "t1")
    task = load_task(task_path_for(queue_dir, "t1"))
    owned: list[Any] = []
    leased: list[Any] = []
    monkeypatch.setattr(dispatcher_mod, "dispatch", lambda **kw: owned.append(kw))
    monkeypatch.setattr(lease_dispatch_mod, "dispatch_by_lease", lambda **kw: leased.append(kw))
    settings = _agent_settings().model_copy(update={"agents": []})

    orchestrator_mod._dispatch_one_safely(
        task,
        queue_dir,
        settings,
        RealClock(),
        "claude",
        "",
        None,
        ACCOUNT,
        lease_table=_table(queue_dir),
    )

    assert len(owned) == 1
    assert leased == []


# -- the record write of a worker with no pid ----------------------------------------


def test_a_record_with_no_pid_is_written_without_the_lock_it_cannot_have(
    queue_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = state_path_for(queue_dir, "t1")
    running = TaskState(task_id="t1", status="running", attempts=1)
    write_state_atomic(running, path)

    def no_lock(_path: Path) -> Any:
        raise LockTimeout("busy")

    monkeypatch.setattr(store_mod, "state_write_lock", no_lock)
    final = running.model_copy(update={"status": "completed"})

    _state, wrote = _write_unless_finalized(final, path, worker_pid=None, record=True)
    assert wrote is True
    assert load_state(path).status == "completed"
    assert "recording the run without the lock" in caplog.text

    tick = final.model_copy(update={"status": "running"})
    _state, wrote = _write_unless_finalized(tick, path, worker_pid=None)
    assert wrote is False
    assert load_state(path).status == "completed"


# -- the pushed-commit check ---------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def test_a_commit_pushed_from_another_copy_counts_as_pushed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a",
    )
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "b",
    )
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "c",
    )
    middle = _git(repo, "rev-parse", "HEAD~1")
    head = _git(repo, "rev-parse", "HEAD")

    assert [line.split()[1] for line in _unpushed_commits(repo)] == ["c", "b"]
    assert [line.split()[1] for line in _unpushed_commits(repo, pushed=middle)] == ["c"]
    assert _unpushed_commits(repo, pushed=head) == []


def test_an_unreadable_lease_record_leaves_the_api_unstarted(
    queue_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = lease_path(queue_dir, "t1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    settings = _agent_settings()
    settings = settings.model_copy(
        update={"agent_api": settings.agent_api.model_copy(update={"enabled": True})}
    )
    assert (
        agent_api_mod.start_agent_api(settings, RealClock(), queue_dir, admit=lambda _account: None)
        is None
    )
    assert "the agent API is not started" in caplog.text
    running = TaskState(task_id="t1", status="running", attempts=1)
    assert lease_is_live(queue_dir, running), "the reapers leave the task alone"


def test_a_reload_keeps_the_agents_the_supervisor_started_with(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from claude_task_runner.supervisor.daemon import keep_started_agents

    started = _agent_settings()
    changed = started.model_copy(
        update={
            "agents": [AgentEntry(name="other", key_sha256=["1" * 64], accounts=[ACCOUNT])],
            "agent_api": started.agent_api.model_copy(update={"enabled": True}),
            "task_caps": started.task_caps.model_copy(update={"max_tokens_per_task": 7}),
        }
    )

    kept = keep_started_agents(started, changed)

    assert (kept.agents, kept.agent_api) == (started.agents, started.agent_api)
    assert kept.task_caps.max_tokens_per_task == 7, "the rest of the reload applies"
    assert "take effect at the supervisor's next start" in caplog.text
    assert keep_started_agents(started, started) is started
