"""Dispatch on an agent's lease (ADR-0048): the supervisor's side of an attempt.

The agent is a script on a thread that calls the real lease table as the API would:
it takes the offer, renews with the worker's lines, reports the result and the push.
No worker, sudo, systemd or network is involved.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.agent.protocol import (
    HelloRequest,
    PushRequest,
    ReleaseRequest,
    RenewItem,
    RenewRequest,
    RenewStatus,
    RestartRequest,
    ResultRequest,
)
from claude_task_runner.backends.base import Backend
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.clock import RealClock
from claude_task_runner.config.schema import (
    AgentApiSettings,
    AgentEntry,
    FailureClassifierSettings,
    HookSettings,
    Settings,
    TaskCapsSettings,
)
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import load_state, state_path_for, write_state_atomic
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import (
    LEASE_ENDED_STOP_REASON,
    UNSTARTABLE_STOP_REASON,
    ResumeStrategy,
    SpawnPlan,
)
from claude_task_runner.runner.lease_dispatch import dispatch_by_lease, follow_lease
from claude_task_runner.supervisor.leases import (
    LeaseError,
    LeaseTable,
    Offer,
    Phase,
    lease_is_live,
    lease_path,
)

from ._agy_refusal import BLOCKED_LINES, AgyLinesBackend, settings_on_pool

AGENT = "picasso"
ACCOUNT = "agy1"
USER = "agy-user"
COMMIT = "a" * 40
_HOOKS = HookSettings(
    pre_dispatch_command="",
    pre_dispatch_timeout_s=120,
    post_dispatch_command="",
    post_dispatch_timeout_s=60,
)
_CLASSIFIER = FailureClassifierSettings(failure_circuit_breaker_threshold=3)


def _init() -> str:
    return json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"})


def _assistant(tokens: int = 15) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": "x"}],
                "usage": {"input_tokens": tokens, "output_tokens": 0},
            },
        }
    )


def _result() -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "stop_reason": "end_turn",
            "is_error": False,
            "total_cost_usd": 0.01,
            "duration_ms": 5,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    )


class _Backend(ClaudeBackend):
    """The claude backend with no preparation of the account's files, which runs
    as the account's user through sudo."""

    def prepare(self, request: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _quick_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatcher_mod, "_CAP_TICK_S", 0.05)
    monkeypatch.setattr(dispatcher_mod.shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    (qd / ".claude_task_runner" / "state").mkdir(parents=True)
    return qd


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    wd = tmp_path / "work"
    wd.mkdir()
    (wd / "REPORT.md").write_text("done\n")
    return wd


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    cd = tmp_path / "claude-config"
    cd.mkdir()
    return cd


def _table(queue_dir: Path, **api: Any) -> LeaseTable:
    settings = AgentApiSettings(**{"offer_timeout_s": 5.0, **api})
    agent = AgentEntry(name=AGENT, key_sha256=["0" * 64], accounts=[ACCOUNT])
    return LeaseTable(
        settings,
        [agent],
        lambda account: AGENT if account == ACCOUNT else None,
        RealClock(),
        queue_dir=queue_dir,
    )


def _task(workdir: Path) -> Task:
    return Task.model_validate(
        {
            "id": "t1",
            "title": "t",
            "prompt": "p",
            "working_dir": str(workdir),
            "deliverable_paths": ["REPORT.md"],
        }
    )


def _caps(**over: Any) -> TaskCapsSettings:
    base: dict[str, Any] = {
        "max_tokens_per_task": 0,
        "max_duration_s_per_task": 0,
        "heartbeat_silence_alert_s": 600,
        "heartbeat_silence_kill_s": 0,
    }
    return TaskCapsSettings(**{**base, **over})


def _dispatch(
    table: LeaseTable,
    queue_dir: Path,
    workdir: Path,
    config_dir: Path,
    *,
    caps: TaskCapsSettings | None = None,
    state: TaskState | None = None,
    plan: SpawnPlan | None = None,
    task: Task | None = None,
    backend: Backend | None = None,
    backend_settings: Settings | None = None,
    **extra: Any,
) -> dispatcher_mod.DispatchOutcome:
    return dispatch_by_lease(
        table=table,
        task=task or _task(workdir),
        state=state or TaskState(task_id="t1"),
        plan=plan
        or SpawnPlan(strategy=ResumeStrategy.FRESH, session_id=None, prompt="p", extra_args=[]),
        queue_dir=queue_dir,
        clock=RealClock(),
        settings_caps=caps or _caps(),
        settings_hooks=_HOOKS,
        settings_failure_classifier=_CLASSIFIER,
        settings_dispatch=None,
        claude_executable="claude",
        claude_config_dir=str(config_dir),
        linux_user=USER,
        account=ACCOUNT,
        backend=backend or _Backend(),
        backend_settings=backend_settings,
        **extra,
    )


class ScriptedAgent:
    """An agent as a thread: hello, take one grant, then ``script(agent, grant)``."""

    def __init__(self, table: LeaseTable, script: Callable[[ScriptedAgent, Any], None]) -> None:
        self.table = table
        self.script = script
        self.grant: Any = None
        self.answers: list[RenewStatus] = []
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> ScriptedAgent:
        self.thread.start()
        return self

    def _run(self) -> None:
        try:
            self.table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
            grant = None
            while grant is None:
                grant = self.table.take(AGENT, 0.05)
            self.grant = grant
            self.script(self, grant)
        except BaseException as exc:
            self.error = exc

    def renew(self, *lines: str) -> RenewStatus:
        reply = self.table.renew(
            AGENT,
            RenewRequest(
                leases=[
                    RenewItem(
                        task_id=self.grant.task_id,
                        token=self.grant.token,
                        worker="running",
                        events=list(lines),
                    )
                ]
            ),
        )
        status = reply.leases[self.grant.task_id].status
        self.answers.append(status)
        return status

    def result(self, exit_code: int = 0, stopped_by: str = "none", stderr: str = "") -> None:
        self.table.result(
            AGENT,
            ResultRequest(
                task_id=self.grant.task_id,
                token=self.grant.token,
                exit_code=exit_code,
                stopped_by=stopped_by,  # type: ignore[arg-type]
                stderr_tail=stderr,
            ),
        )

    def push(self, status: str = "nothing", commit: str | None = None) -> None:
        self.table.push(
            AGENT,
            PushRequest(
                task_id=self.grant.task_id,
                token=self.grant.token,
                status=status,  # type: ignore[arg-type]
                branch="claude/t1" if commit else None,
                commit=commit,
            ),
        )

    def join(self) -> None:
        self.thread.join(timeout=10)
        assert not self.thread.is_alive()
        if self.error is not None:
            raise self.error


def test_an_attempt_on_a_lease_is_recorded_from_its_lines_result_and_push(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        assert grant.linux_user == USER
        assert grant.cwd == str(workdir)
        assert "HOME" not in grant.env
        assert grant.env["TASK_ID"] == "t1"
        assert grant.argv[0] == "claude"
        assert agent.renew(_init(), _assistant()) is RenewStatus.OK
        assert agent.renew(_result()) is RenewStatus.OK
        agent.result(exit_code=0, stderr="warn: something\n")
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    run = outcome.run_record
    assert outcome.new_state.status == "completed"
    assert run.stop_reason == "end_turn"
    assert run.error is None
    assert run.pid is None
    assert run.account == ACCOUNT
    assert outcome.summary.session_id == "sess-1"
    on_disk = load_state(state_path_for(queue_dir, "t1"))
    assert on_disk.status == "completed"
    assert on_disk.attempts == 1
    assert on_disk.pid is None
    stdout_log = dispatcher_mod.task_logs_dir(queue_dir, "t1") / "attempt-1.stream.jsonl"
    log = stdout_log.read_text().splitlines()
    assert log == [_init(), _assistant(), _result()]
    stderr_log = dispatcher_mod._stderr_path_for_stdout_log(stdout_log)
    assert stderr_log.read_text() == "warn: something\n"
    # The lease has ended and its file is gone.
    assert table.phase("t1") is None
    assert not lease_path(queue_dir, "t1").exists()


def test_an_offer_no_agent_takes_defers_the_task_and_counts_no_attempt(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir, offer_timeout_s=0.2)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))

    outcome = _dispatch(table, queue_dir, workdir, config_dir)

    assert outcome.new_state.status == "deferred"
    assert outcome.new_state.attempts == 0
    assert outcome.run_record.stop_reason == UNSTARTABLE_STOP_REASON
    assert "no agent took the attempt on account agy1" in (outcome.run_record.error or "")
    assert load_state(state_path_for(queue_dir, "t1")).status == "deferred"
    assert table.phase("t1") is None


def test_a_task_whose_earlier_lease_still_lives_is_deferred(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)
    table.offer(Offer("t1", 1, ACCOUNT, USER, ["claude"], {}, str(workdir)))
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    assert table.take(AGENT, 0) is not None

    outcome = _dispatch(table, queue_dir, workdir, config_dir)

    assert outcome.new_state.status == "deferred"
    assert "has a lease in phase held" in (outcome.run_record.error or "")
    assert table.phase("t1") is Phase.HELD


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("worker_gone", "its lease released: worker_gone"),
        ("workspace_unusable", "its lease released: workspace_unusable"),
    ],
)
def test_a_lease_given_back_before_the_result_fails_the_run_as_lease_ended(
    queue_dir: Path, workdir: Path, config_dir: Path, reason: str, expected: str
) -> None:
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init())
        table.release(
            AGENT,
            ReleaseRequest(task_id=grant.task_id, token=grant.token, reason=reason),  # type: ignore[arg-type]
        )

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert outcome.new_state.status == "failed"
    assert outcome.run_record.stop_reason == LEASE_ENDED_STOP_REASON
    assert (outcome.run_record.error or "").startswith(expected)
    assert outcome.new_state.attempts == 1
    assert not lease_path(queue_dir, "t1").exists()


def test_a_worker_stopped_at_its_deadline_fails_the_run_as_lease_ended(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _assistant())
        agent.result(exit_code=143, stopped_by="deadline")
        agent.push("skipped")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert outcome.new_state.status == "failed"
    assert outcome.run_record.stop_reason == LEASE_ENDED_STOP_REASON
    assert outcome.run_record.error == "the agent stopped the worker at its deadline"


def test_a_cap_asks_the_agent_to_stop_the_worker_and_the_run_is_killed_by_it(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)
    stopped = threading.Event()

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _assistant(1_000), _assistant(1_000))
        # The dispatch loop meets the cap and asks for a stop, which the next
        # renewal is answered with.
        for _ in range(200):
            if agent.renew() is RenewStatus.CAP_REACHED:
                stopped.set()
                break
            threading.Event().wait(0.02)
        agent.result(exit_code=143, stopped_by="cap_reached")
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(
        table, queue_dir, workdir, config_dir, caps=_caps(max_tokens_per_task=1_500)
    )
    agent.join()

    assert stopped.is_set()
    assert outcome.new_state.status == "failed"
    assert outcome.run_record.killed_by_cap == "tokens"


def test_a_cap_stop_pending_at_a_restart_is_recorded_as_the_cap(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _assistant(1_000), _assistant(1_000))
        for _ in range(200):
            if table._leases["t1"].stop is not None:
                break
            threading.Event().wait(0.02)
        # The worker is gone before the stop reached the agent, which asks to restart it.
        with pytest.raises(LeaseError, match="asked for the worker to stop"):
            table.restart(
                AGENT, RestartRequest(task_id="t1", token=grant.token, request_id="req-0001")
            )

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(
        table, queue_dir, workdir, config_dir, caps=_caps(max_tokens_per_task=1_500)
    )
    agent.join()

    assert outcome.new_state.status == "failed"
    assert outcome.run_record.killed_by_cap == "tokens"
    assert outcome.run_record.stop_reason != "lease_ended"


def test_the_pushed_commit_counts_as_pushed_in_the_evidence_gate(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def unpushed(working_dir: Path, *, git_user: str | None = None, pushed: str | None = None):
        seen["pushed"] = pushed
        seen["git_user"] = git_user
        return []

    monkeypatch.setattr(dispatcher_mod, "_unpushed_commits", unpushed)
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _result())
        agent.result()
        agent.push("pushed", commit=COMMIT)

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert outcome.new_state.status == "completed"
    assert seen == {"pushed": COMMIT, "git_user": None}


@pytest.mark.parametrize("commit", ["--output=/tmp/x", "abc", "A" * 40])
def test_a_push_report_whose_commit_is_not_an_object_name_counts_nothing_as_pushed(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch, commit: str
) -> None:
    seen: dict[str, Any] = {}

    def unpushed(working_dir: Path, *, git_user: str | None = None, pushed: str | None = None):
        seen["pushed"] = pushed
        return []

    monkeypatch.setattr(dispatcher_mod, "_unpushed_commits", unpushed)
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _result())
        agent.result()
        agent.push("pushed", commit=commit)

    agent = ScriptedAgent(table, script).start()
    _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert seen == {"pushed": None}


def _restarted(queue_dir: Path, workdir: Path, *, phase_after: Callable[[ScriptedAgent], None]):
    """A lease granted and renewed by one table, which a second table reloads as a
    restarted supervisor would; the running state and log the first left behind."""
    first = _table(queue_dir)
    first.offer(Offer("t1", 1, ACCOUNT, USER, ["claude"], {"TASK_ID": "t1"}, str(workdir)))
    holder: dict[str, Any] = {}

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init())
        holder["agent"] = agent
        phase_after(agent)

    agent = ScriptedAgent(first, script).start()
    agent.join()
    log = queue_dir / "logs-t1.jsonl"
    log.write_text(_init() + "\n")
    state = TaskState(
        task_id="t1",
        status="running",
        attempts=1,
        last_started_at=datetime.now(UTC),
        log_path=str(log),
    )
    write_state_atomic(state, state_path_for(queue_dir, "t1"))
    second = _table(queue_dir)
    second.load()
    return second, agent, state


def _follow(table: LeaseTable, queue_dir: Path, workdir: Path, config_dir: Path, state: TaskState):
    return follow_lease(
        table=table,
        task=_task(workdir),
        state=state,
        queue_dir=queue_dir,
        clock=RealClock(),
        settings_caps=_caps(),
        settings_hooks=_HOOKS,
        settings_failure_classifier=_CLASSIFIER,
        settings_dispatch=None,
        claude_config_dir=str(config_dir),
        linux_user=USER,
        account=ACCOUNT,
        backend=_Backend(),
        backend_settings=None,
    )


def test_a_restarted_supervisor_follows_a_held_lease_to_its_end(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table, agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
    agent.table = table
    assert table.phase("t1") is Phase.HELD

    def finish() -> None:
        table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
        agent.renew(_assistant(), _result())
        agent.result()
        agent.push("nothing")

    finisher = threading.Thread(target=finish, daemon=True)
    finisher.start()
    outcome = _follow(table, queue_dir, workdir, config_dir, state)
    finisher.join(timeout=10)

    assert outcome.new_state.status == "completed"
    assert outcome.summary.session_id == "sess-1"
    assert Path(state.log_path or "").read_text().splitlines() == [_init(), _assistant(), _result()]


def test_a_lease_that_ends_before_its_follower_starts_is_recorded_from_its_events(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table, agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
    agent.table = table
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    agent.renew(_assistant(), _result())
    agent.result()
    agent.push("nothing")
    assert table.phase("t1") is Phase.DONE

    outcome = _follow(table, queue_dir, workdir, config_dir, state)

    assert outcome.new_state.status == "completed"
    assert outcome.run_record.stop_reason == "end_turn"


def test_a_restarted_supervisor_records_a_result_it_had_received_before(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    def resulted(agent: ScriptedAgent) -> None:
        agent.renew(_result())
        agent.result(exit_code=0, stderr="tail")

    table, agent, state = _restarted(queue_dir, workdir, phase_after=resulted)
    agent.table = table
    assert table.phase("t1") is Phase.RESULTED
    Path(state.log_path or "").write_text(_init() + "\n" + _result() + "\n")

    def push() -> None:
        table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
        agent.push("nothing")

    pusher = threading.Thread(target=push, daemon=True)
    pusher.start()
    outcome = _follow(table, queue_dir, workdir, config_dir, state)
    pusher.join(timeout=10)

    assert outcome.new_state.status == "completed"
    assert outcome.run_record.stop_reason == "end_turn"


def test_a_lease_that_expired_while_the_supervisor_was_down_is_recorded_at_once(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table, _agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
    record = json.loads(lease_path(queue_dir, "t1").read_text())
    record["phase"] = "expired"
    lease_path(queue_dir, "t1").write_text(json.dumps(record))
    table = _table(queue_dir)
    table.load()

    outcome = _follow(table, queue_dir, workdir, config_dir, state)

    assert outcome.new_state.status == "failed"
    assert outcome.run_record.stop_reason == LEASE_ENDED_STOP_REASON
    assert outcome.run_record.error == "its lease was expired at a restart"
    # The lease stays in its regrant grace.
    assert table.phase("t1") is Phase.EXPIRED


RUNNING = TaskState(task_id="t1", status="running", attempts=2)


@pytest.mark.parametrize(
    ("phase", "live"),
    [
        ("held", True),
        ("resulted", True),
        ("expired", True),
        ("unstoppable", True),
        ("done", True),
        ("released", False),
    ],
)
def test_lease_is_live_by_phase(queue_dir: Path, phase: str, live: bool) -> None:
    path = lease_path(queue_dir, "t1")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"phase": phase, "attempt": 2}))
    assert lease_is_live(queue_dir, RUNNING) is live


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(RUNNING.model_copy(update={"attempts": 3}), id="a-later-attempt"),
        pytest.param(RUNNING.model_copy(update={"pid": 4242}), id="a-local-worker"),
        pytest.param(RUNNING.model_copy(update={"status": "failed"}), id="not-running"),
    ],
)
def test_a_lease_file_of_another_run_exempts_nothing(queue_dir: Path, state: TaskState) -> None:
    path = lease_path(queue_dir, "t1")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"phase": "expired", "attempt": 2}))
    assert lease_is_live(queue_dir, state) is False


def test_lease_is_live_without_a_file_or_with_one_that_cannot_be_read(
    queue_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert lease_is_live(queue_dir, RUNNING) is False
    path = lease_path(queue_dir, "t1")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert lease_is_live(queue_dir, RUNNING) is True
    assert "cannot be read" in caplog.text
    path.write_text("[]")
    assert lease_is_live(queue_dir, RUNNING) is True


# -- a done lease across a restart -------------------------------------------------------


def test_a_restart_between_the_push_and_its_record_replays_both(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    def finished(agent: ScriptedAgent) -> None:
        agent.renew(_result())
        agent.result(exit_code=0, stderr="tail")
        agent.push("pushed", COMMIT)

    table, _agent, state = _restarted(queue_dir, workdir, phase_after=finished)
    assert table.phase("t1") is Phase.DONE, "kept on disk until the run was recorded"
    Path(state.log_path or "").write_text(_init() + "\n" + _result() + "\n")

    outcome = _follow(table, queue_dir, workdir, config_dir, state)

    assert outcome.new_state.status == "completed"
    assert outcome.run_record.stop_reason == "end_turn"
    assert outcome.run_record.error is None
    assert table.phase("t1") is None
    assert not lease_path(queue_dir, "t1").exists()


def test_a_follower_with_no_log_or_start_on_record_follows_the_attempts_own_log(
    queue_dir: Path, workdir: Path, config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def finished(agent: ScriptedAgent) -> None:
        agent.result(exit_code=0)
        agent.push("nothing")

    table, _agent, state = _restarted(queue_dir, workdir, phase_after=finished)
    bare = state.model_copy(update={"log_path": None, "last_started_at": None})
    write_state_atomic(bare, state_path_for(queue_dir, "t1"))

    outcome = _follow(table, queue_dir, workdir, config_dir, bare)

    assert outcome.run_record.stop_reason == "no_result", "recorded, from an empty log"
    assert "names no stdout log" in caplog.text
    own_log = dispatcher_mod.task_logs_dir(queue_dir, "t1") / "attempt-1.stream.jsonl"
    assert own_log.is_file(), "followed from the attempt's own log"
    assert not lease_path(queue_dir, "t1").exists()


# -- a follower that fails -------------------------------------------------------------


def _stopping_agent(table: LeaseTable, agent: ScriptedAgent) -> threading.Thread:
    """Renew until the supervisor says stop, then report the stop and the push."""

    def run() -> None:
        table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
        for _ in range(200):
            if agent.renew() is RenewStatus.STOP:
                break
            time.sleep(0.02)
        agent.result(exit_code=-1, stopped_by="stop")
        agent.push("nothing")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_a_log_that_cannot_be_opened_stops_the_worker_and_records_the_run(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table, agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
    agent.table = table
    unopenable = state.model_copy(update={"log_path": str(queue_dir)})  # a directory
    stopper = _stopping_agent(table, agent)

    outcome = _follow(table, queue_dir, workdir, config_dir, unopenable)
    stopper.join(timeout=10)

    assert RenewStatus.STOP in agent.answers
    assert outcome.new_state.status != "running"
    assert table.phase("t1") is None
    assert not lease_path(queue_dir, "t1").exists()


def test_a_follower_that_crashes_stops_the_worker_and_forgets_the_lease(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.runner import lease_dispatch as lease_dispatch_mod

    def crash(self: Any, *_a: Any) -> None:
        raise RuntimeError("the follower broke")

    monkeypatch.setattr(lease_dispatch_mod._LeaseLines, "__init__", crash)
    table, agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
    agent.table = table
    stopper = _stopping_agent(table, agent)

    with pytest.raises(RuntimeError, match="the follower broke"):
        _follow(table, queue_dir, workdir, config_dir, state)
    stopper.join(timeout=10)

    assert RenewStatus.STOP in agent.answers
    assert table.phase("t1") is None, "waited out, then forgotten"
    assert not lease_path(queue_dir, "t1").exists()
    assert not lease_is_live(queue_dir, state), "the reapers may recover the run"


# -- checks made before the pre-dispatch hook ------------------------------------------


@pytest.mark.parametrize(
    ("over", "hello", "why"),
    [
        pytest.param({"linux_user": None}, True, "has no linux_user", id="no-linux-user"),
        pytest.param({}, False, "has not connected", id="agent-not-connected"),
        pytest.param({"account": "other"}, True, "no agent serves account 'other'", id="no-agent"),
    ],
)
def test_an_attempt_no_agent_could_take_is_deferred_before_its_hook(
    queue_dir: Path,
    workdir: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    over: dict[str, Any],
    hello: bool,
    why: str,
) -> None:
    from claude_task_runner.runner import lease_dispatch as lease_dispatch_mod

    def no_hook(**_kw: Any) -> None:
        raise AssertionError("the attempt was prepared: its hook and HEAD snapshot ran")

    monkeypatch.setattr(lease_dispatch_mod, "_prepare_attempt", no_hook)
    table = _table(queue_dir)
    if hello:
        table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    task = _task(workdir)

    outcome = dispatch_by_lease(
        table=table,
        task=task,
        state=TaskState(task_id="t1"),
        plan=SpawnPlan(strategy=ResumeStrategy.FRESH, session_id=None, prompt="p", extra_args=[]),
        queue_dir=queue_dir,
        clock=RealClock(),
        settings_caps=_caps(),
        settings_hooks=_HOOKS,
        settings_failure_classifier=_CLASSIFIER,
        settings_dispatch=None,
        claude_executable="claude",
        claude_config_dir=str(config_dir),
        linux_user=over.get("linux_user", USER),
        account=over.get("account", ACCOUNT),
        backend=_Backend(),
        backend_settings=None,
    )

    assert outcome.new_state.status == "deferred"
    assert outcome.new_state.attempts == 0
    assert why in (outcome.run_record.error or "")
    assert table.phase("t1") is None


def test_a_push_report_that_never_comes_ends_the_drain_at_the_leases_expiry(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    table = _table(
        queue_dir,
        lease_ttl_s=0.6,
        kill_margin_s=0.1,
        renew_interval_s=0.2,
        regrant_grace_s=0,
        lease_poll_s=0.2,
    )

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _result())
        agent.result(exit_code=0)  # and no push report: the agent is gone

    agent = ScriptedAgent(table, script).start()
    started = time.monotonic()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert time.monotonic() - started < 60, "the TTL bounds the wait for the push"
    assert outcome.run_record.stop_reason == "end_turn", "recorded from its result"
    assert outcome.new_state.status != "running"
    assert table.phase("t1") is Phase.EXPIRED


def test_an_account_whose_backend_hands_its_worker_a_secret_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_env = {"HOME": "/home/agy-user", "TASK_ID": "t1", "AGY_TOKEN": "s3cret"}
    monkeypatch.setattr(
        dispatcher_mod, "_worker_env", lambda *_a: ({}, dict(worker_env), {"AGY_TOKEN"})
    )
    with pytest.raises(dispatcher_mod.DispatchError, match="AGY_TOKEN") as raised:
        dispatcher_mod._agent_env(_Backend(), "/cfg", "t1")
    assert "s3cret" not in str(raised.value), "the secret's value is never shown"

    monkeypatch.setattr(dispatcher_mod, "_worker_env", lambda *_a: ({}, dict(worker_env), set()))
    env, prefix, stdin = dispatcher_mod._agent_env(_Backend(), "/cfg", "t1")
    assert "HOME" not in env, "the agent runs the worker as the user, with that user's HOME"
    assert (env["TASK_ID"], prefix, stdin) == ("t1", [], None)


def test_a_leased_tiered_run_records_what_it_asked_for(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    """The tier's row serves the attempt (ADR-0046): the grant runs its model, and the
    running state, the session and the run record name the tier, backend, model and
    effort, though a leased run has no pid."""
    from claude_task_runner.backends.base import ModelResolution
    from claude_task_runner.backends.routing import Serving
    from claude_task_runner.backends.tiers import Ask

    table = _table(queue_dir)
    asked = Serving(
        tier="strong",
        ask=Ask("claude-sonnet-5-5", "high", backend="claude"),
        resolution=ModelResolution("claude-sonnet-5-5", "high"),
        backend="claude",
    )
    seen: dict[str, Any] = {}

    def script(agent: ScriptedAgent, grant: Any) -> None:
        seen["argv"] = list(grant.argv)
        agent.renew(_init(), _assistant())
        # The follower writes the session once it has read the init line.
        for _ in range(500):
            running = load_state(state_path_for(queue_dir, "t1"))
            if running.session_id is not None:
                break
            time.sleep(0.01)
        seen["running"] = running
        agent.renew(_result())
        agent.result(exit_code=0)
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir, asked=asked)
    agent.join()

    assert "claude-sonnet-5-5" in seen["argv"]
    running = seen["running"]
    assert (running.tier, running.model, running.effort) == ("strong", "claude-sonnet-5-5", "high")
    assert running.pid is None
    assert (running.session_id, running.session_model, running.session_effort) == (
        "sess-1",
        "claude-sonnet-5-5",
        "high",
    ), "the session written while the worker runs keeps its model pin"
    run = outcome.run_record
    assert (run.tier, run.backend, run.model, run.effort) == (
        "strong",
        "claude",
        "claude-sonnet-5-5",
        "high",
    )
    on_disk = load_state(state_path_for(queue_dir, "t1"))
    assert on_disk.session_id == "sess-1"
    assert (on_disk.session_backend, on_disk.session_model, on_disk.session_effort) == (
        "claude",
        "claude-sonnet-5-5",
        "high",
    )
    assert on_disk.schema_version == 3


def test_a_loop_that_raises_records_its_error_not_the_stop_it_asked_for(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor's loop raised and asked the agent to stop the worker: the run says
    the loop failed and why, not that the agent stopped it at the supervisor's request."""
    from claude_task_runner.runner import lease_dispatch as lease_dispatch_mod
    from claude_task_runner.runner.dispatcher import DISPATCH_LOOP_ERROR_STOP_REASON

    def broken(**_kw: Any) -> None:
        raise RuntimeError("a parser bug")

    monkeypatch.setattr(lease_dispatch_mod, "_dispatch_loop", broken)
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        while agent.renew(_init()) is not RenewStatus.STOP:
            time.sleep(0.02)
        agent.result(exit_code=-1, stopped_by="stop")
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert outcome.run_record.stop_reason == DISPATCH_LOOP_ERROR_STOP_REASON
    assert "a parser bug" in (outcome.run_record.error or "")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def git_workdir(tmp_path: Path) -> Path:
    """A clone of a local bare remote, on a task branch; its report is not there yet."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(remote))
    wd = tmp_path / "gitwork"
    _git(tmp_path, "clone", "--quiet", str(remote), str(wd))
    (wd / "README").write_text("seed\n")
    _git(wd, "add", "README")
    _git(wd, "commit", "--quiet", "-m", "seed")
    _git(wd, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    _git(wd, "checkout", "--quiet", "-b", "claude/t1")
    return wd


def test_a_leased_commit_the_agent_pushed_completes_the_run(
    queue_dir: Path, git_workdir: Path, config_dir: Path
) -> None:
    """The output-evidence gate on a real worktree: the worker's commit, pushed by the
    agent, is the run's output (no deliverable is written)."""
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        (git_workdir / "work.py").write_text("x = 1\n")
        _git(git_workdir, "add", "work.py")
        _git(git_workdir, "commit", "--quiet", "-m", "work")
        _git(git_workdir, "push", "--quiet", "origin", "claude/t1")
        agent.renew(_init(), _result())
        agent.result()
        agent.push("pushed", commit=_git(git_workdir, "rev-parse", "HEAD"))

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, git_workdir, config_dir)
    agent.join()

    assert outcome.new_state.status == "completed", outcome.run_record.error
    assert outcome.run_record.stop_reason == "end_turn"


def test_a_leased_run_with_no_output_fails_the_gate(
    queue_dir: Path, git_workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(_init(), _result())
        agent.result()
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, git_workdir, config_dir)
    agent.join()

    assert outcome.new_state.status == "failed"
    assert outcome.run_record.stop_reason == "end_turn_no_output"


def test_a_leased_run_that_leaves_work_uncommitted_fails_the_gate(
    queue_dir: Path, git_workdir: Path, config_dir: Path
) -> None:
    table = _table(queue_dir)

    def script(agent: ScriptedAgent, grant: Any) -> None:
        (git_workdir / "REPORT.md").write_text("done\n")
        (git_workdir / "notes.md").write_text("not committed\n")
        agent.renew(_init(), _result())
        agent.result()
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, git_workdir, config_dir)
    agent.join()

    assert outcome.new_state.status == "failed"
    assert outcome.run_record.stop_reason == "uncommitted_work_left"
    assert "notes.md" in (outcome.run_record.error or "")


def test_the_agent_runs_the_worker_in_the_backends_workspace(
    queue_dir: Path,
    workdir: Path,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend with a workspace of its own for the task (``agy``'s workspace_template)
    has it in place of ``working_dir`` on the lease path too: the hooks'
    TASK_WORKING_DIR, the agent's cwd, the running state, the gate and the run record;
    the hooks are told the task's own directory as TASK_SOURCE_WORKING_DIR."""
    from claude_task_runner.runner import hooks as hooks_mod

    workspace = tmp_path / "agy-work" / "t1"
    workspace.mkdir(parents=True)
    (workspace / "REPORT.md").write_text("done\n")
    monkeypatch.setattr(dispatcher_mod, "attempt_workspace", lambda *_a: workspace)
    hooks: list[tuple[str, Path | None, Path | None]] = []

    def pre(settings: Any, task: Task, **kw: Any) -> None:
        hooks.append(("pre", task.working_dir, kw["source_working_dir"]))

    def post(settings: Any, task: Task, **kw: Any) -> None:
        hooks.append(("post", task.working_dir, kw["source_working_dir"]))

    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", pre)
    monkeypatch.setattr(hooks_mod, "run_post_dispatch", post)
    gated: list[Path | None] = []
    real_gate = dispatcher_mod._verify_output_evidence

    def gate(*, task: Task, **kw: Any) -> Any:
        gated.append(task.working_dir)
        return real_gate(task=task, **kw)

    monkeypatch.setattr(dispatcher_mod, "_verify_output_evidence", gate)
    table = _table(queue_dir)
    seen: dict[str, Any] = {}

    def script(agent: ScriptedAgent, grant: Any) -> None:
        seen["cwd"] = grant.cwd
        seen["running"] = load_state(state_path_for(queue_dir, "t1")).workspace
        agent.renew(_init(), _result())
        agent.result()
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(table, queue_dir, workdir, config_dir)
    agent.join()

    assert seen == {"cwd": str(workspace), "running": str(workspace)}
    assert hooks == [("pre", workspace, workdir), ("post", workspace, workdir)]
    assert gated == [workspace]
    assert outcome.new_state.status == "completed"
    assert outcome.run_record.workspace == str(workspace)


def test_a_follower_after_a_restart_looks_in_the_attempts_workspace(
    queue_dir: Path,
    workdir: Path,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "agy-work" / "t1"
    workspace.mkdir(parents=True)
    gated: list[Path | None] = []

    def gate(*, task: Task, **kw: Any) -> Any:
        gated.append(task.working_dir)
        return dispatcher_mod.OutputEvidence(
            has_commit=False, has_sidecar=False, has_deliverable=True
        )

    monkeypatch.setattr(dispatcher_mod, "_verify_output_evidence", gate)

    def phase_after(agent: ScriptedAgent) -> None:
        return None

    table, agent, state = _restarted(queue_dir, workdir, phase_after=phase_after)
    state = state.model_copy(update={"workspace": str(workspace)})
    write_state_atomic(state, state_path_for(queue_dir, "t1"))

    def finish() -> None:
        agent.table = table
        agent.renew(_result())
        agent.result()
        agent.push("nothing")

    thread = threading.Thread(target=finish, daemon=True)
    thread.start()
    outcome = _follow(table, queue_dir, workdir, config_dir, state)
    thread.join(timeout=10)

    assert gated == [workspace]
    assert outcome.new_state.status == "completed"


def test_a_state_changed_while_the_hook_ran_refuses_the_start_and_offers_nothing(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator's release made while the pre-dispatch hook ran stands: the lease
    path's start goes through the same recheck as a local worker's."""
    from claude_task_runner.runner import hooks as hooks_mod

    released = TaskState(task_id="t1", status="pending", attempts=0, deferral_count=1)

    def pre(settings: Any, task: Task, **kw: Any) -> None:
        write_state_atomic(released, state_path_for(queue_dir, "t1"))

    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", pre)
    table = _table(queue_dir)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))

    with pytest.raises(dispatcher_mod.StartRefused):
        _dispatch(table, queue_dir, workdir, config_dir)

    assert load_state(state_path_for(queue_dir, "t1")) == released
    assert table.phase("t1") is None


def test_a_state_changed_while_on_offer_is_not_overwritten_by_the_deferral(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = _table(queue_dir, offer_timeout_s=0.2)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    released = TaskState(task_id="t1", status="pending", attempts=1)

    def untaken(task_id: str) -> bool:
        write_state_atomic(released, state_path_for(queue_dir, "t1"))
        return False

    monkeypatch.setattr(table, "wait_taken", untaken)

    outcome = _dispatch(table, queue_dir, workdir, config_dir)

    assert load_state(state_path_for(queue_dir, "t1")) == released
    assert outcome.new_state == released


def test_a_deferral_after_a_monitor_tick_is_written(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The monitor's ticks rewrite the running state while the attempt is on offer; the
    deferral compares the file with the last of them, not with the state before the
    start, so it is written."""
    table = _table(queue_dir)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))

    def untaken(task_id: str) -> bool:
        deadline = time.monotonic() + 5
        while load_state(state_path_for(queue_dir, "t1")).dispatcher_alive_at is None:
            assert time.monotonic() < deadline, "the monitor never ticked"
            time.sleep(0.02)
        return False

    monkeypatch.setattr(table, "wait_taken", untaken)

    outcome = _dispatch(
        table, queue_dir, workdir, config_dir, caps=_caps(dispatcher_alive_write_interval_s=0.05)
    )

    on_disk = load_state(state_path_for(queue_dir, "t1"))
    assert on_disk.status == "deferred"
    assert on_disk == outcome.new_state


def test_a_deferral_waits_for_a_tick_still_writing_after_the_monitor_stopped(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The monitor's stop gives up on a tick after one interval and a second, with its
    write on disk but not yet the writer's state. The deferral waits for it and compares
    the file with what it wrote, so the task is deferred rather than left running with
    no lease."""
    real_write = dispatcher_mod._write_running
    writing = threading.Event()
    calls: list[str] = []

    def slow(state: TaskState, state_path: Path, update: Any) -> TaskState:
        # The tick is on disk; the writer has not yet taken it as its state.
        written = real_write(state, state_path, update)
        calls.append(threading.current_thread().name)
        # The first write is the monitor's start, on the dispatching thread; the
        # second is its first tick.
        if len(calls) == 2:
            writing.set()
            time.sleep(1.6)
        return written

    monkeypatch.setattr(dispatcher_mod, "_write_running", slow)
    table = _table(queue_dir)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))

    def untaken(task_id: str) -> bool:
        assert writing.wait(5)
        return False

    monkeypatch.setattr(table, "wait_taken", untaken)

    outcome = _dispatch(
        table, queue_dir, workdir, config_dir, caps=_caps(dispatcher_alive_write_interval_s=0.05)
    )

    on_disk = load_state(state_path_for(queue_dir, "t1"))
    assert on_disk.status == "deferred"
    assert on_disk == outcome.new_state


def test_an_attempt_with_no_directory_is_deferred_before_its_hook(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.runner import hooks as hooks_mod

    def no_hook(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("the pre-dispatch hook ran")

    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", no_hook)
    table = _table(queue_dir)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    task = _task(workdir).model_copy(update={"working_dir": None})

    outcome = _dispatch(table, queue_dir, workdir, config_dir, task=task)

    assert outcome.new_state.status == "deferred"
    assert outcome.new_state.attempts == 0
    assert "it has neither" in (outcome.run_record.error or "")
    assert table.phase("t1") is None


def test_a_task_with_no_working_dir_runs_in_its_backends_workspace(
    queue_dir: Path,
    workdir: Path,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agy's workspace_template gives the attempt a directory of its own; the task
    needs no working_dir of its own then."""
    workspace = tmp_path / "agy-work" / "t1"
    workspace.mkdir(parents=True)
    (workspace / "REPORT.md").write_text("done\n")
    monkeypatch.setattr(dispatcher_mod, "attempt_workspace", lambda *_a: workspace)
    table = _table(queue_dir)
    seen: dict[str, Any] = {}

    def script(agent: ScriptedAgent, grant: Any) -> None:
        seen["cwd"] = grant.cwd
        agent.renew(_init(), _result())
        agent.result()
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    task = _task(workdir).model_copy(update={"working_dir": None})
    outcome = _dispatch(table, queue_dir, workdir, config_dir, task=task)
    agent.join()

    assert seen == {"cwd": str(workspace)}
    assert outcome.new_state.status == "completed"


def test_a_resume_on_its_sessions_account_runs_where_the_session_ran(
    queue_dir: Path, workdir: Path, config_dir: Path, tmp_path: Path
) -> None:
    """A resume of a session on the account that made it runs in the workspace the state
    records (runner.workspace.attempt_workspace), on the lease path too."""
    workspace = tmp_path / "agy-work" / "t1"
    workspace.mkdir(parents=True)
    (workspace / "REPORT.md").write_text("done\n")
    state = TaskState(
        task_id="t1",
        status="failed",
        attempts=1,
        session_id="sess-1",
        session_account=ACCOUNT,
        workspace=str(workspace),
    )
    write_state_atomic(state, state_path_for(queue_dir, "t1"))
    table = _table(queue_dir)
    seen: dict[str, Any] = {}

    def script(agent: ScriptedAgent, grant: Any) -> None:
        seen["cwd"] = grant.cwd
        seen["running"] = load_state(state_path_for(queue_dir, "t1")).workspace
        agent.renew(_init(), _result())
        agent.result()
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(
        table,
        queue_dir,
        workdir,
        config_dir,
        state=state,
        plan=SpawnPlan(
            strategy=ResumeStrategy.RESUME, session_id="sess-1", prompt="p", extra_args=[]
        ),
    )
    agent.join()

    assert seen == {"cwd": str(workspace), "running": str(workspace)}
    assert outcome.run_record.workspace == str(workspace)


def test_running_writes_write_nothing_once_closed(queue_dir: Path) -> None:
    """A tick that takes the lock after the deferral read the state cannot change the
    file under it."""
    state = TaskState(task_id="t1", status="running", attempts=1)
    path = state_path_for(queue_dir, "t1")
    write_state_atomic(state, path)
    writes = dispatcher_mod._RunningWrites(state, path, account=ACCOUNT)

    assert writes.close() == state
    writes.alive(datetime.now(UTC))
    writes.heartbeat(datetime.now(UTC))
    writes.session("sess-2")

    assert load_state(path) == state


class TestTheRepairAfterALease:
    """A run an agent made on a lease, and one a restarted supervisor followed, go through
    the backend's repair of what the worker left, as the account's user."""

    @pytest.fixture
    def calls(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Path, str | None]]:
        seen: list[tuple[str, Path, str | None]] = []

        def record(
            self: Any,
            task_id: str,
            queue_dir: Path,
            linux_user: str | None,
            settings: Any,
            started_at: Any,
        ) -> list[str]:
            assert started_at is not None
            seen.append((task_id, queue_dir, linux_user))
            return []

        monkeypatch.setattr(_Backend, "repair_after_run", record)
        return seen

    def test_a_leased_run_is_repaired(
        self, queue_dir: Path, workdir: Path, config_dir: Path, calls: list[Any]
    ) -> None:
        table = _table(queue_dir)

        def script(agent: ScriptedAgent, grant: Any) -> None:
            agent.renew(_init(), _assistant())
            agent.renew(_result())
            agent.result(exit_code=0)
            agent.push("nothing")

        agent = ScriptedAgent(table, script).start()
        _dispatch(table, queue_dir, workdir, config_dir)
        agent.join()
        assert calls == [("t1", queue_dir, USER)]

    def test_a_followed_lease_is_repaired(
        self, queue_dir: Path, workdir: Path, config_dir: Path, calls: list[Any]
    ) -> None:
        table, agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
        agent.table = table
        table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
        agent.renew(_assistant(), _result())
        agent.result()
        agent.push("nothing")
        _follow(table, queue_dir, workdir, config_dir, state)
        assert calls == [("t1", queue_dir, USER)]


def test_a_leased_run_its_provider_refused_records_the_refusal_on_the_accounts_pool(
    queue_dir: Path, workdir: Path, config_dir: Path, tmp_path: Path
) -> None:
    """ADR-0045, update of 2026-12-18: the lease path reads the refusal through the
    backend's own parser, and keys it on the account's quota pool."""
    from claude_task_runner.backends.base import ModelResolution
    from claude_task_runner.backends.routing import Serving
    from claude_task_runner.backends.tiers import Ask

    table = _table(queue_dir)
    asked = Serving(
        tier=None,
        ask=Ask("claude-opus-5-5", "medium", backend="agy"),
        resolution=ModelResolution("claude-opus-5-5", "medium"),
        backend="agy",
    )

    def script(agent: ScriptedAgent, grant: Any) -> None:
        agent.renew(*BLOCKED_LINES)
        agent.result(exit_code=1)
        agent.push("nothing")

    agent = ScriptedAgent(table, script).start()
    outcome = _dispatch(
        table,
        queue_dir,
        workdir,
        config_dir,
        asked=asked,
        backend=AgyLinesBackend(),
        backend_settings=settings_on_pool(tmp_path, ACCOUNT),
    )
    agent.join()

    on_disk = load_state(state_path_for(queue_dir, "t1"))
    assert outcome.run_record.stop_reason == "provider_refused"
    assert on_disk.status == "pending"
    assert [(r.backend, r.pool, r.model) for r in on_disk.provider_refusals] == [
        ("agy", "3p", "claude-opus-5-5")
    ]
    assert (on_disk.session_id, on_disk.session_account) == (None, None)


def test_a_followed_lease_its_provider_refused_records_the_refusal_on_the_accounts_pool(
    queue_dir: Path, workdir: Path, config_dir: Path, tmp_path: Path
) -> None:
    table, agent, state = _restarted(queue_dir, workdir, phase_after=lambda agent: None)
    agent.table = table
    state = state.model_copy(update={"backend": "agy", "model": "claude-opus-5-5"})
    write_state_atomic(state, state_path_for(queue_dir, "t1"))
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    agent.renew(*BLOCKED_LINES)
    agent.result(exit_code=1)
    agent.push("nothing")

    outcome = follow_lease(
        table=table,
        task=_task(workdir),
        state=state,
        queue_dir=queue_dir,
        clock=RealClock(),
        settings_caps=_caps(),
        settings_hooks=_HOOKS,
        settings_failure_classifier=_CLASSIFIER,
        settings_dispatch=None,
        claude_config_dir=str(config_dir),
        linux_user=USER,
        account=ACCOUNT,
        backend=AgyLinesBackend(),
        backend_settings=settings_on_pool(tmp_path, ACCOUNT),
    )

    assert outcome.run_record.stop_reason == "provider_refused"
    assert outcome.new_state.status == "pending"
    assert [(r.backend, r.pool, r.model) for r in outcome.new_state.provider_refusals] == [
        ("agy", "3p", "claude-opus-5-5")
    ]


def test_a_stopping_supervisor_offers_nothing_and_leaves_the_state_as_it_was(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    """The stop arrives while the dispatch prepares (its pre-dispatch hook, say):
    the gate refuses the attempt before its running write, so no lease is offered
    and the state is the one the dispatch was handed."""
    from claude_task_runner.runner.spawn_gate import SpawnGate

    table = _table(queue_dir, offer_timeout_s=0.2)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    before = TaskState(task_id="t1", status="failed", attempts=2, stop_reason="orphaned")
    write_state_atomic(before, state_path_for(queue_dir, "t1"))
    flag = {"stop": True}
    gate = SpawnGate(stopping=lambda: flag["stop"])

    with pytest.raises(
        dispatcher_mod.StartRefused,
        match=r"^the supervisor is stopping; task t1 not started; its state is left as it is$",
    ):
        _dispatch(table, queue_dir, workdir, config_dir, state=before, spawn_gate=gate)

    assert load_state(state_path_for(queue_dir, "t1")) == before
    assert table.phase("t1") is None
    assert gate.close(0.0) == []


def test_an_offer_holds_the_gate_until_it_is_settled(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    """An offer no agent takes leaves the gate when it is settled, so a stop
    does not wait for it afterwards."""
    from claude_task_runner.runner.spawn_gate import SpawnGate

    table = _table(queue_dir, offer_timeout_s=0.2)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    gate = SpawnGate()

    outcome = _dispatch(table, queue_dir, workdir, config_dir, spawn_gate=gate)

    assert outcome.new_state.status == "deferred"
    assert gate.close(0.0) == []


def test_a_monitor_that_fails_to_start_leaves_the_gate_and_puts_the_state_back(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread start can fail under load. Between the running write and the offer
    that leaves the gate (or the stop would wait its whole bound for it) and puts back
    the state the dispatch was handed (or the task would sit running with no lease)."""
    from claude_task_runner.runner import lease_dispatch as lease_dispatch_mod
    from claude_task_runner.runner.spawn_gate import SpawnGate

    def failing_start(self: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(lease_dispatch_mod._DispatcherAliveMonitor, "start", failing_start)
    table = _table(queue_dir, offer_timeout_s=0.2)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    before = TaskState(task_id="t1", status="failed", attempts=2, stop_reason="orphaned")
    write_state_atomic(before, state_path_for(queue_dir, "t1"))
    gate = SpawnGate()

    with pytest.raises(RuntimeError, match=r"^can't start new thread$"):
        _dispatch(table, queue_dir, workdir, config_dir, state=before, spawn_gate=gate)

    assert gate.close(0.0) == []
    assert load_state(state_path_for(queue_dir, "t1")) == before
    assert table.phase("t1") is None


def test_a_stop_while_the_attempt_is_on_offer_withdraws_it_at_once(
    queue_dir: Path, workdir: Path, config_dir: Path
) -> None:
    """No agent has taken the offer when the stop comes: it is withdrawn within a
    check interval, not after offer_timeout_s, so no agent can take it once the
    supervisor has gone. Nothing is recorded: the state is put back as the dispatch
    found it, and the start is refused, as a start refused at the gate is."""
    from claude_task_runner.runner.spawn_gate import SpawnGate

    table = _table(queue_dir, offer_timeout_s=60.0)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    before = TaskState(task_id="t1", status="failed", attempts=2, stop_reason="orphaned")
    write_state_atomic(before, state_path_for(queue_dir, "t1"))
    flag = {"stop": False}
    gate = SpawnGate(stopping=lambda: flag["stop"])

    def stop_once_offered() -> None:
        deadline = time.monotonic() + 30
        while table.phase("t1") is None and time.monotonic() < deadline:
            time.sleep(0.01)
        flag["stop"] = True

    stopper = threading.Thread(target=stop_once_offered, daemon=True)
    stopper.start()
    began = time.monotonic()
    with pytest.raises(
        dispatcher_mod.StartRefused,
        match=r"^the supervisor is stopping; task t1's offer was withdrawn before an agent "
        r"took it; its state is put back as it was$",
    ):
        _dispatch(table, queue_dir, workdir, config_dir, state=before, spawn_gate=gate)
    stopper.join(timeout=5)

    assert time.monotonic() - began < 5.0
    assert table.phase("t1") is None
    assert load_state(state_path_for(queue_dir, "t1")) == before
    assert gate.close(0.0) == []


def test_a_raise_while_on_offer_withdraws_the_offer_and_puts_the_state_back(
    queue_dir: Path, workdir: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Something raises while the attempt waits for an agent: the offer still
    standing is withdrawn, so no agent takes it for a task that is not running."""
    from claude_task_runner.runner.spawn_gate import SpawnGate

    table = _table(queue_dir, offer_timeout_s=60.0)
    table.hello(AGENT, HelloRequest(agent=AGENT, accounts=[ACCOUNT], slots=1))
    before = TaskState(task_id="t1", status="failed", attempts=2, stop_reason="orphaned")
    write_state_atomic(before, state_path_for(queue_dir, "t1"))

    def interrupted(_task_id: str, stopping: object = None) -> bool:
        raise RuntimeError("interrupted")

    monkeypatch.setattr(table, "wait_taken", interrupted)
    gate = SpawnGate()

    with pytest.raises(RuntimeError, match=r"^interrupted$"):
        _dispatch(table, queue_dir, workdir, config_dir, state=before, spawn_gate=gate)

    assert table.phase("t1") is None
    assert table.take(AGENT, 0) is None
    assert load_state(state_path_for(queue_dir, "t1")) == before
    assert gate.close(0.0) == []
