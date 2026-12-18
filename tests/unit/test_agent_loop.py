"""The agent's loop against the real lease table (ADR-0048 sections 2, 6 and 7).

The link is in-process (the table's methods behind the protocol's error codes), the
worker units are fakes that keep their state in memory, and the push is a fake that
records what it was asked. Nothing here runs systemd, sudo or git.
"""

from __future__ import annotations

import os
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from claude_task_runner.agent.agent import Agent
from claude_task_runner.agent.client import AgentApiError, AgentLinkError
from claude_task_runner.agent.config import AgentConfig
from claude_task_runner.agent.journal import Journal
from claude_task_runner.agent.protocol import (
    Ack,
    ErrorCode,
    LeaseReply,
    ReleaseRequest,
    RenewStatus,
    RestartReply,
    Route,
)
from claude_task_runner.agent.push import PushOutcome
from claude_task_runner.agent.units import (
    EXIT_FILE,
    STDOUT_FILE,
    TerminateFailed,
    UnitError,
    WorkerUnits,
)
from claude_task_runner.clock import FakeClock
from claude_task_runner.config.schema import AgentApiSettings, AgentEntry
from claude_task_runner.supervisor.leases import EventKind, LeaseError, LeaseTable, Offer, Phase

BOOT = "boot-1"


class InProcessLink:
    """The protocol's routes straight onto a lease table, with its error codes."""

    def __init__(self, table: LeaseTable, agent: str = "picasso") -> None:
        self.table = table
        self.agent = agent
        self.down = False
        self.calls: list[Route] = []

    def call(
        self, route: Route, request: BaseModel, reply_model: type[Any], *, timeout_s: Any = None
    ) -> Any:
        self.calls.append(route)
        if self.down:
            raise AgentLinkError("the supervisor is down")
        t = self.table
        try:
            if route is Route.HELLO:
                return t.hello(self.agent, request)  # type: ignore[arg-type]
            if route is Route.LEASE:
                return LeaseReply(grant=t.take(self.agent, 0))
            if route is Route.RENEW:
                return t.renew(self.agent, request)  # type: ignore[arg-type]
            if route is Route.RESTART:
                return RestartReply(grant=t.restart(self.agent, request))  # type: ignore[arg-type]
            if route is Route.RELEASE:
                t.release(self.agent, request)  # type: ignore[arg-type]
            elif route is Route.RESULT:
                t.result(self.agent, request)  # type: ignore[arg-type]
            elif route is Route.PUSH:
                t.push(self.agent, request)  # type: ignore[arg-type]
            return Ack()
        except LeaseError as exc:
            raise AgentApiError(exc.code, exc.detail, exc.code.http_status) from exc


class FakeUnits(WorkerUnits):
    def __init__(self) -> None:
        super().__init__("agy-worker")
        self.active: set[str] = set()
        self.started: list[tuple[str, list[str], str]] = []
        self.stopped: list[str] = []
        self.deadlines: list[tuple[str, float, str]] = []
        self.cleared: list[str] = []
        self.clear_fails: set[str] = set()
        self.arm_fails = False
        self.stuck: set[str] = set()

    def start(self, unit: str, *, argv: Any, env: Any, cwd: str, run_dir: Path) -> None:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / STDOUT_FILE).write_text("")
        self.active.add(unit)
        self.started.append((unit, list(argv), cwd))

    def is_active(self, unit: str) -> bool:
        return unit in self.active

    def stop(self, unit: str) -> None:
        self.stopped.append(unit)
        if unit in self.stuck:
            raise TerminateFailed(f"worker unit {unit} is still active after it was stopped")
        self.active.discard(unit)

    def arm_deadline(self, unit: str, seconds: float, *, timer: str) -> None:
        if self.arm_fails:
            raise UnitError("systemd-run as 'agy-worker' exited 1: no user manager")
        self.deadlines.append((unit, seconds, timer))

    def clear_deadline(self, timer: str) -> None:
        if timer in self.clear_fails:
            raise UnitError(f"systemctl stop {timer} as 'agy-worker' exited 1")
        self.cleared.append(timer)


class Pushes:
    def __init__(self, outcome: PushOutcome | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.allowed: list[bool] = []
        self.outcome = outcome or PushOutcome("pushed", "claude/t1", "f00")

    def __call__(self, **kwargs: Any) -> PushOutcome:
        self.calls.append(kwargs)
        self.allowed.append(kwargs["time_left"]() > 0)
        return self.outcome


class World:
    """A supervisor's table, one agent, and the host's fakes."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.sup_clock = FakeClock(datetime(2026, 12, 17, tzinfo=UTC))
        self.now = 1000.0
        settings = AgentApiSettings(max_restarts=2)
        agents = [AgentEntry(name="picasso", key_sha256=["0" * 64], accounts=["agy1"])]
        self.table = LeaseTable(settings, agents, {"agy1.3p": "picasso"}.get, self.sup_clock)
        self.link = InProcessLink(self.table)
        self.units = FakeUnits()
        self.pushes = Pushes()
        self.worker_cmds: list[list[str]] = []
        self.workspace_answer: bool | None = True
        """``None``: the worker user cannot be asked whether a workspace is there."""
        (tmp_path / "work").mkdir()
        self.config = AgentConfig(
            name="picasso",
            supervisor="127.0.0.1:8443",
            pins=["ab" * 32],
            key_file=tmp_path / "agent.key",
            journal_dir=tmp_path / "journal",
            worker_user="agy-worker",
            workspace_root=tmp_path / "work",
            runs_dir=tmp_path / "runs",
            accounts=["agy1.3p"],
            slots=1,
        )
        self.agent = self.new_agent()

    def run_worker(self, argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        command = argv[argv.index("agy-worker") + 1 :]
        if command[0] == "env":
            command = command[1:]
            while "=" in command[0]:
                command = command[1:]
        self.worker_cmds.append(command)
        if command[:2] == ["sh", "-c"] and command[4:5] == ["-d"]:
            if self.workspace_answer is None:
                return subprocess.CompletedProcess(argv, 1, "", "sudo: a password is required")
            there = self.workspace_answer and Path(command[5]).is_dir()
            return subprocess.CompletedProcess(argv, 0, "yes\n" if there else "no\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def new_agent(self) -> Agent:
        return Agent(
            self.config,
            self.link,
            self.units,
            Journal(self.config.journal_dir),
            push=self.pushes,
            run_worker=self.run_worker,
            clock=lambda: self.now,
            boot=BOOT,
            worker_uid=os.getuid(),
            spawn=lambda work: work(),
        )

    def offer(self, task_id: str = "t1") -> None:
        cwd = self.tmp / "work" / task_id
        cwd.mkdir(exist_ok=True)
        self.table.offer(
            Offer(
                task_id=task_id,
                attempt=1,
                account="agy1.3p",
                linux_user="agy-worker",
                argv=["agy", "-p", "go"],
                env={"TASK_ID": task_id},
                cwd=str(cwd),
                start_sha="s0",
            )
        )

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.sup_clock.advance(seconds)

    def started_worker(self) -> str:
        self.agent.tick()
        self.offer()
        self.agent.poll_once()
        self.agent.tick()
        unit = self.units.started[-1][0]
        return unit

    def run_dir(self, unit: str) -> Path:
        return self.config.runs_dir / unit

    def exit(self, unit: str, code: int | None = 0, output: str = "") -> None:
        if output:
            with open(self.run_dir(unit) / STDOUT_FILE, "a") as fh:
                fh.write(output)
        if code is not None:
            (self.run_dir(unit) / EXIT_FILE).write_text(f"{code}\n")
        self.units.active.discard(unit)

    def events(self, task_id: str = "t1") -> list[Any]:
        found = []
        while (event := self.table.next_event(task_id, 0)) is not None:
            found.append(event)
        return found


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_a_grant_runs_reports_its_result_and_is_pushed(world: World) -> None:
    unit = world.started_worker()
    assert unit == "ctr-worker-t1-a1-r0"
    assert world.units.started[0][1] == ["agy", "-p", "go"]
    assert ["mkdir", "-p", "-m", "2750", str(world.run_dir(unit))] in world.worker_cmds

    with open(world.run_dir(unit) / STDOUT_FILE, "a") as fh:
        fh.write('{"type":"a"}\n{"type":"b"}\n{"type":"partial')
    world.advance(30)
    world.agent.tick()
    lines = [e.lines for e in world.events() if e.kind is EventKind.LINES]
    assert lines == [('{"type":"a"}', '{"type":"b"}')], "only complete lines are forwarded"

    world.exit(unit, 0, output='"}\n')
    world.agent.tick()
    kinds = [e.kind for e in world.events()]
    assert kinds == [EventKind.LINES, EventKind.RESULT, EventKind.PUSH]
    assert world.table.phase("t1") is Phase.DONE
    assert world.pushes.allowed == [True]
    call = world.pushes.calls[0]
    assert (call["task_id"], call["start_sha"], call["worker_user"]) == ("t1", "s0", "agy-worker")
    assert Journal(world.config.journal_dir).entries() == []


def test_each_acknowledged_renewal_moves_the_deadline_timer(world: World) -> None:
    unit = world.started_worker()
    first = world.units.deadlines[-1]
    assert first[0] == unit
    assert first[1] == pytest.approx(840)
    world.advance(30)
    world.agent.tick()
    second = world.units.deadlines[-1]
    assert second[2] != first[2]
    assert world.units.cleared == [first[2]], "the new timer replaces the previous one"
    assert second[1] == pytest.approx(840)


def test_no_acknowledgement_means_the_agent_stops_the_worker_at_its_deadline(
    world: World,
) -> None:
    unit = world.started_worker()
    world.link.down = True
    world.advance(839)
    world.agent.tick()
    assert unit not in world.units.stopped
    world.advance(1)
    world.agent.tick()
    assert world.units.stopped == [unit]
    world.link.down = False
    world.agent.tick()
    assert world.pushes.calls == [], "nothing is pushed after the deadline"


def test_cap_reached_stops_the_worker_and_its_result_says_so(world: World) -> None:
    unit = world.started_worker()
    world.table.request_stop("t1", RenewStatus.CAP_REACHED, "max_duration_s")
    world.advance(30)
    world.agent.tick()
    assert world.units.stopped == [unit]
    world.agent.tick()
    results = [e.result for e in world.events() if e.kind is EventKind.RESULT]
    assert results[0] is not None
    assert (results[0].stopped_by, results[0].exit_code) == ("cap_reached", -1)


def test_a_worker_that_cannot_be_stopped_holds_the_task_until_it_is_gone(world: World) -> None:
    unit = world.started_worker()
    world.units.stuck.add(unit)
    world.table.request_stop("t1", RenewStatus.STOP, "cancelled")
    world.advance(30)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.UNSTOPPABLE
    # The agent keeps the worker's slot and renews nothing for it, so it neither drops
    # the entry as stale nor removes the workspace while the worker may still run.
    calls = len(world.link.calls)
    world.advance(30)
    world.agent.tick()
    assert Route.RENEW not in world.link.calls[calls:]
    assert world.agent.free_slots() == 0
    assert [e.task_id for e in Journal(world.config.journal_dir).entries()] == ["t1"]
    assert not any(cmd[0] == "rm" for cmd in world.worker_cmds)
    # Once the unit is no longer active, the agent reports the worker gone.
    world.units.active.discard(unit)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.RELEASED
    assert Journal(world.config.journal_dir).entries() == []
    assert world.agent.free_slots() == 1
    assert not any(cmd[0] == "rm" for cmd in world.worker_cmds)


def test_an_unstoppable_worker_is_still_reported_gone_after_the_agent_restarts(
    world: World,
) -> None:
    unit = world.started_worker()
    world.units.stuck.add(unit)
    world.table.request_stop("t1", RenewStatus.STOP, "cancelled")
    world.advance(30)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.UNSTOPPABLE

    world.agent = world.new_agent()
    world.agent.tick()
    assert not any(cmd[0] == "rm" for cmd in world.worker_cmds)
    assert world.agent.free_slots() == 0
    world.units.active.discard(unit)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.RELEASED
    assert Journal(world.config.journal_dir).entries() == []


def test_an_unstoppable_worker_is_reported_gone_after_its_journal_is_lost(
    world: World,
) -> None:
    """hello lists the lease of a worker the agent could not stop; an agent with no
    journal entry for it holds the slot, leaves the workspace, and reports the worker
    gone with the listed token once its unit is."""
    unit = world.started_worker()
    world.units.stuck.add(unit)
    world.table.request_stop("t1", RenewStatus.STOP, "cancelled")
    world.advance(30)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.UNSTOPPABLE
    Journal(world.config.journal_dir).remove("t1")

    world.agent = world.new_agent()
    world.agent.tick()
    assert world.agent.free_slots() == 0
    assert [e.unstoppable for e in Journal(world.config.journal_dir).entries()] == [True]
    assert not any(cmd[0] == "rm" for cmd in world.worker_cmds)
    world.units.active.discard(unit)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.RELEASED
    assert Journal(world.config.journal_dir).entries() == []


def test_a_gone_report_the_supervisor_cannot_take_yet_is_sent_again(world: World) -> None:
    unit = world.started_worker()
    world.units.stuck.add(unit)
    world.table.request_stop("t1", RenewStatus.STOP, "cancelled")
    world.advance(30)
    world.agent.tick()
    world.units.active.discard(unit)
    world.link.down = True
    world.agent.tick()
    assert [e.task_id for e in Journal(world.config.journal_dir).entries()] == ["t1"]
    world.link.down = False
    world.agent.tick()
    assert world.table.phase("t1") is Phase.RELEASED


def test_a_stale_lease_stops_the_worker_and_removes_the_workspace(world: World) -> None:
    unit = world.started_worker()
    world.link.down = True
    world.advance(900)
    world.agent.tick()
    world.link.down = False
    world.advance(30)
    world.agent.tick()
    assert unit in world.units.stopped
    removal = ["rm", "-rf", "--one-file-system", "--", str(world.tmp / "work" / "t1")]
    assert removal in world.worker_cmds
    assert Journal(world.config.journal_dir).entries() == []


def test_a_workspace_outside_the_root_is_never_removed(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.agent._remove_workspace(str(world.tmp))
    world.agent._remove_workspace(str(world.tmp / "work"))
    assert not any(cmd[:2] == ["rm", "-rf"] for cmd in world.worker_cmds)
    assert "is not under" in caplog.text


def _restart_agent(world: World) -> None:
    world.agent = world.new_agent()


def test_a_restarted_agent_keeps_renewing_a_worker_that_still_runs(world: World) -> None:
    world.config = world.config.model_copy(update={"slots": 2})
    world.agent = world.new_agent()
    unit = world.started_worker()
    _restart_agent(world)
    world.offer("t2")
    world.agent.tick()
    assert world.units.started == [(unit, ["agy", "-p", "go"], str(world.tmp / "work" / "t1"))]
    world.agent.poll_once()
    world.agent.tick()
    assert [u for u, _a, _c in world.units.started][-1] == "ctr-worker-t2-a1-r0", (
        "new work only once the held lease is settled by its renewal"
    )


def test_a_worker_gone_after_a_reboot_is_restarted_on_a_new_token(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    world.advance(60)
    _restart_agent(world)
    world.agent.tick()
    assert [u for u, _a, _c in world.units.started] == [unit, "ctr-worker-t1-a1-r1"]
    lock = str(world.tmp / "work" / "t1" / ".git" / "index.lock")
    assert ["rm", "-f", "--", lock] in world.worker_cmds
    kinds = [e.kind for e in world.events()]
    assert EventKind.RESTARTED in kinds
    assert world.table.phase("t1") is Phase.HELD


def test_a_missing_workspace_releases_the_lease_at_once(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    (world.tmp / "work" / "t1").rmdir()
    _restart_agent(world)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.RELEASED
    assert Journal(world.config.journal_dir).entries() == []


def test_a_worker_that_exited_while_the_agent_was_down_is_reported(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, 3)
    _restart_agent(world)
    world.agent.tick()
    results = [e.result for e in world.events() if e.kind is EventKind.RESULT]
    assert results and results[0] is not None and results[0].exit_code == 3
    assert world.table.phase("t1") is Phase.DONE
    assert len(world.units.started) == 1, "not restarted"


def test_a_journaled_lease_the_supervisor_does_not_list_is_stale(world: World) -> None:
    unit = world.started_worker()
    world.table.release(
        "picasso",
        ReleaseRequest(
            task_id="t1",
            token=Journal(world.config.journal_dir).entries()[0].token,
            reason="deadline",
        ),
    )
    _restart_agent(world)
    world.agent.tick()
    assert unit in world.units.stopped
    assert Journal(world.config.journal_dir).entries() == []


def test_a_restart_the_supervisor_refuses_drops_the_lease(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    world.table._admit = lambda _account: "the account is paused"
    _restart_agent(world)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.RELEASED
    assert len(world.units.started) == 1


def test_the_push_waits_for_a_fresh_acknowledgement(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, 0)
    world.link.down = True
    world.agent.tick()
    assert world.pushes.calls == [], "no result delivered, so no push yet"
    world.link.down = False
    world.agent.tick()
    assert world.pushes.allowed == [True]


def test_a_failed_push_is_reported_as_such(world: World) -> None:
    world.pushes.outcome = PushOutcome("failed", "claude/t1", "f00", "rejected")
    unit = world.started_worker()
    world.exit(unit, 0)
    world.agent.tick()
    pushes = [e.push for e in world.events() if e.kind is EventKind.PUSH]
    assert pushes[0] is not None
    assert (pushes[0].status, pushes[0].detail) == ("failed", "rejected")


def test_free_slots_bound_what_the_agent_asks_for(world: World) -> None:
    world.started_worker()
    world.offer("t2")
    before = list(world.link.calls)
    world.agent.poll_once()
    assert world.link.calls == before, "one slot, one worker: no lease request"


class LosesLeaseAnswers(InProcessLink):
    """Grants a lease and then loses the answer, once."""

    def __init__(self, table: LeaseTable) -> None:
        super().__init__(table)
        self.lose_next = True

    def call(
        self, route: Route, request: BaseModel, reply_model: type[Any], *, timeout_s: Any = None
    ) -> Any:
        reply = super().call(route, request, reply_model, timeout_s=timeout_s)
        if route is Route.LEASE and self.lose_next and reply.grant is not None:
            self.lose_next = False
            raise AgentLinkError("the answer was lost")
        return reply


def test_a_grant_whose_answer_was_lost_is_settled_by_a_new_hello(world: World) -> None:
    world.link = LosesLeaseAnswers(world.table)
    world.agent = world.new_agent()
    world.agent.tick()
    world.offer()
    with pytest.raises(AgentLinkError):
        world.agent.poll_once()
    assert world.table.phase("t1") is Phase.HELD, "granted, though the agent never heard"
    world.agent.poll_once()
    assert world.link.calls.count(Route.LEASE) == 1, "no new work until it said hello again"

    world.agent.tick()
    assert world.link.calls.count(Route.HELLO) == 2
    assert [u for u, _a, _c in world.units.started] == ["ctr-worker-t1-a1-r1"], (
        "the lost grant's worker starts on a restart"
    )
    world.advance(30)
    world.agent.tick()
    world.agent.poll_once()
    assert world.link.calls.count(Route.LEASE) == 1, "its one slot is taken"


def test_a_new_hello_leaves_a_running_worker_alone(world: World) -> None:
    unit = world.started_worker()
    with open(world.run_dir(unit) / STDOUT_FILE, "a") as fh:
        fh.write('{"type":"a"}\n')
    world.advance(30)
    world.agent.tick()
    world.events()
    world.agent._hello_again.set()
    world.advance(30)
    world.agent.tick()
    assert [u for u, _a, _c in world.units.started] == [unit]
    assert [e.lines for e in world.events() if e.kind is EventKind.LINES] == [], (
        "nothing is read twice"
    )


class Flaky(InProcessLink):
    """Fails the routes in ``fail`` before the supervisor sees them, and loses the answer
    of the routes in ``lose`` after it acted on them."""

    def __init__(self, table: LeaseTable) -> None:
        super().__init__(table)
        self.fail: set[Route] = set()
        self.lose: set[Route] = set()

    def call(
        self, route: Route, request: BaseModel, reply_model: type[Any], *, timeout_s: Any = None
    ) -> Any:
        if route in self.fail:
            self.calls.append(route)
            raise AgentLinkError(f"{route.value} failed")
        reply = super().call(route, request, reply_model, timeout_s=timeout_s)
        if route in self.lose:
            raise AgentLinkError(f"the answer to {route.value} was lost")
        return reply


def _flaky(world: World) -> Flaky:
    link = Flaky(world.table)
    world.link = link
    world.agent = world.new_agent()
    return link


def _journaled(world: World) -> Any:
    (entry,) = Journal(world.config.journal_dir).entries()
    return entry


def test_the_timer_is_armed_and_journaled_before_the_worker_starts(world: World) -> None:
    seen: list[Any] = []
    start = world.units.start

    def checking_start(unit: str, **kw: Any) -> None:
        seen.append((list(world.units.deadlines), _journaled(world).deadline_timer))
        start(unit, **kw)

    world.units.start = checking_start  # type: ignore[method-assign]
    world.started_worker()
    ((deadlines, timer),) = seen
    assert deadlines and timer == deadlines[-1][2]


def test_a_timer_that_cannot_be_armed_releases_the_lease_unstarted(world: World) -> None:
    world.units.arm_fails = True
    world.agent.tick()
    world.offer()
    world.agent.poll_once()
    world.agent.tick()
    assert world.units.started == []
    assert world.table.phase("t1") is Phase.RELEASED
    assert Journal(world.config.journal_dir).entries() == []


def test_a_timer_that_cannot_be_stopped_is_journaled_and_tried_again(world: World) -> None:
    world.started_worker()
    first = world.units.deadlines[-1][2]
    world.units.clear_fails.add(first)
    world.advance(30)
    world.agent.tick()
    entry = _journaled(world)
    assert entry.stale_timers == (first,)
    assert entry.deadline_timer == world.units.deadlines[-1][2] != first
    world.units.clear_fails.clear()
    world.agent.tick()
    assert world.units.cleared == [first]
    assert _journaled(world).stale_timers == ()


def test_a_timer_that_cannot_be_moved_leaves_the_earlier_one(world: World) -> None:
    world.started_worker()
    first = world.units.deadlines[-1][2]
    world.units.arm_fails = True
    world.advance(30)
    world.agent.tick()
    assert _journaled(world).deadline_timer == first
    assert world.units.cleared == []


def test_hello_counts_as_connected_only_once_every_lease_is_settled(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    link = _flaky(world)
    link.fail.add(Route.RESTART)
    world.agent.tick()
    assert world.agent.connected, "a restart that got no answer is asked again from tick"
    assert _journaled(world).restart_request is not None
    assert world.units.started[-1][0] == unit
    link.fail.clear()
    world.agent.tick()
    assert world.units.started[-1][0] == "ctr-worker-t1-a1-r1"


def test_a_hello_that_fails_while_settling_is_said_again(world: World) -> None:
    world.started_worker()
    link = _flaky(world)
    link.fail.add(Route.RENEW)

    def failing_settle(*_a: Any) -> None:
        raise AgentLinkError("down while settling")

    world.agent._settle = failing_settle  # type: ignore[method-assign]
    with pytest.raises(AgentLinkError):
        world.agent.tick()
    assert not world.agent.connected
    assert world.agent._hello_again.is_set()


def test_a_restart_whose_answer_was_lost_is_asked_again_with_its_id(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    link = _flaky(world)
    link.lose.add(Route.RESTART)
    world.agent.tick()
    request_id = _journaled(world).restart_request
    assert world.table.phase("t1") is Phase.HELD
    assert world.units.started[-1][0] == unit, "no answer, so nothing started"
    link.lose.clear()
    _restart_agent(world)  # the supervisor now lists the lease on its new token
    world.agent.tick()
    assert world.units.started[-1][0] == "ctr-worker-t1-a1-r1"
    assert _journaled(world).restart_request is None
    restarted = [e for e in world.events() if e.kind is EventKind.RESTARTED]
    assert len(restarted) == 1, f"one restart for request {request_id}, not two"


def test_a_restart_refused_for_a_reason_that_may_pass_is_asked_again(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    original = world.link.call

    def busy(route: Route, request: BaseModel, reply_model: type[Any], **kw: Any) -> Any:
        if route is Route.RESTART:
            raise AgentApiError(ErrorCode.INTERNAL, "the supervisor could not write", 500)
        return original(route, request, reply_model, **kw)

    world.link.call = busy  # type: ignore[method-assign]
    _restart_agent(world)
    world.agent.tick()
    assert _journaled(world).restart_request is not None, "kept, to ask again"
    world.link.call = original  # type: ignore[method-assign]
    world.agent.tick()
    assert world.units.started[-1][0] == "ctr-worker-t1-a1-r1"


def test_a_workspace_that_cannot_be_asked_about_is_asked_again(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, code=None)
    world.workspace_answer = None
    _restart_agent(world)
    world.agent.tick()
    assert world.table.phase("t1") is Phase.HELD, "not released as gone"
    world.workspace_answer = True
    world.agent.tick()
    assert world.units.started[-1][0] == "ctr-worker-t1-a1-r1"


def test_unsettled_forces_a_renewal_and_then_a_new_hello(world: World) -> None:
    world.config = world.config.model_copy(update={"slots": 3})
    world.agent = world.new_agent()
    world.started_worker()
    link = _flaky(world)
    link.fail.add(Route.RENEW)
    world.agent.tick()
    world.offer("t2")
    assert world.agent.poll_once() is False
    assert world.agent._renew_now.is_set(), "a renewal settles the leases held here"
    link.fail.clear()
    renewals = link.calls.count(Route.RENEW)
    world.agent.tick()
    assert link.calls.count(Route.RENEW) == renewals + 1
    assert world.agent.poll_once() is True

    world.table._unsettled.pop("picasso")  # the supervisor restarted and forgot the hello
    world.offer("t3")
    world.agent.tick()
    assert world.agent.poll_once() is False
    assert world.agent._hello_again.is_set()
    hellos = link.calls.count(Route.HELLO)
    world.agent.tick()
    assert link.calls.count(Route.HELLO) == hellos + 1


def test_the_poller_waits_after_an_empty_reply(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.agent import agent as agent_mod

    stop = threading.Event()
    waits: list[float] = []

    class Poller:
        connected = True

        def __init__(self) -> None:
            self.polls = 0

        def free_slots(self) -> int:
            return 1

        def poll_once(self) -> bool:
            self.polls += 1
            return False

        def tick(self) -> None:
            if waits.count(agent_mod.TICK_S) >= 3:
                stop.set()

    real_wait = stop.wait

    def wait(timeout: float | None = None) -> bool:
        waits.append(timeout or 0)
        return real_wait(0.001)

    monkeypatch.setattr(stop, "wait", wait)
    poller = Poller()
    agent_mod.run_agent(poller, stop)  # type: ignore[arg-type]
    assert poller.polls < 50, "an empty reply does not make the poller spin"


def test_a_push_report_that_got_no_answer_is_sent_again_without_a_second_push(
    world: World,
) -> None:
    unit = world.started_worker()
    world.exit(unit, 0)
    link = _flaky(world)
    link.fail.add(Route.PUSH)
    world.agent.tick()
    assert len(world.pushes.calls) == 1
    assert _journaled(world).push is not None, "the outcome waits in the journal"
    _restart_agent(world)
    link.fail.clear()
    world.agent.tick()
    assert len(world.pushes.calls) == 1, "the same commit is never pushed twice"
    assert world.table.phase("t1") is Phase.DONE
    assert Journal(world.config.journal_dir).entries() == []


def test_the_push_runs_off_the_loop(world: World) -> None:
    jobs: list[Any] = []
    world.agent._spawn = jobs.append
    unit = world.started_worker()
    world.exit(unit, 0)
    world.agent.tick()
    assert len(jobs) == 1 and world.pushes.calls == [], "started, not yet run"
    renewals = world.link.calls.count(Route.RENEW)
    world.advance(30)
    world.agent.tick()
    assert world.link.calls.count(Route.RENEW) == renewals + 1, "renewals go on meanwhile"
    jobs[0]()
    world.agent.tick()
    assert world.table.phase("t1") is Phase.DONE


def test_the_push_is_given_the_time_left_and_skips_at_the_deadline(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, 0)
    world.agent.tick()
    time_left = world.pushes.calls[0]["time_left"]
    assert time_left() == pytest.approx(840)


def test_a_stale_worker_that_cannot_be_stopped_keeps_its_workspace(world: World) -> None:
    unit = world.started_worker()
    token = _journaled(world).token
    world.table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="deadline"))

    def failing_stop(_unit: str) -> None:
        raise UnitError("systemctl --user stop as 'agy-worker' exited 1: sudo refused")

    world.units.stop = failing_stop  # type: ignore[method-assign]
    _restart_agent(world)
    world.agent.tick()
    assert (world.tmp / "work" / "t1").is_dir()
    assert _journaled(world).unstoppable
    assert world.agent.free_slots() == 0
    world.units.active.discard(unit)
    world.agent.tick()
    assert Journal(world.config.journal_dir).entries() == []


def test_a_worker_stopped_by_its_timer_is_reported_stopped_by_deadline(world: World) -> None:
    unit = world.started_worker()
    world.link.down = True
    world.advance(841)
    world.exit(unit, code=None)  # its timer stopped it; no exit file
    world.link.down = False
    world.agent.tick()
    results = [e.result for e in world.events() if e.kind is EventKind.RESULT]
    assert results and results[0] is not None
    assert results[0].stopped_by == "deadline"


def test_the_last_line_of_output_is_delivered_before_the_result(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, 0, output='{"type":"a"}\n{"type":"last"}')
    world.agent.tick()
    events = world.events()
    lines = [line for e in events if e.kind is EventKind.LINES for line in e.lines]
    assert lines == ['{"type":"a"}', '{"type":"last"}']
    assert [e.kind for e in events][-2:] == [EventKind.RESULT, EventKind.PUSH]


def test_output_beyond_the_bound_waits_and_the_result_waits_for_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_task_runner.agent import agent as agent_mod

    monkeypatch.setattr(agent_mod, "MAX_EVENT_BYTES", 40)
    unit = world.started_worker()
    world.link.down = True
    with open(world.run_dir(unit) / STDOUT_FILE, "a") as fh:
        fh.write("".join(f'{{"n":{i:03d}}}\n' for i in range(10)))
    world.advance(30)
    world.agent.tick()
    held = world.agent._held["t1"]
    assert held.pending_bytes() <= 40
    world.link.down = False
    world.exit(unit, 0)
    for _ in range(10):
        world.advance(30)
        world.agent.tick()
    events = world.events()
    lines = [line for e in events if e.kind is EventKind.LINES for line in e.lines]
    assert lines == [f'{{"n":{i:03d}}}' for i in range(10)]
    assert EventKind.RESULT in [e.kind for e in events]


def test_a_symlinked_output_file_is_never_read(world: World) -> None:
    unit = world.started_worker()
    secret = world.tmp / "agent.key"
    secret.write_text("the agent's key\n")
    (world.run_dir(unit) / STDOUT_FILE).unlink(missing_ok=True)
    (world.run_dir(unit) / STDOUT_FILE).symlink_to(secret)
    world.advance(30)
    world.agent.tick()
    lines = [line for e in world.events() if e.kind is EventKind.LINES for line in e.lines]
    assert lines == []


def test_an_empty_output_file_sends_no_events(world: World) -> None:
    unit = world.started_worker()
    (world.run_dir(unit) / STDOUT_FILE).write_text("")
    world.advance(30)
    world.agent.tick()
    assert [e for e in world.events() if e.kind is EventKind.LINES] == []


def test_an_agent_without_a_boot_id_refuses_to_start(world: World) -> None:
    from claude_task_runner.agent.agent import AgentStartError

    with pytest.raises(AgentStartError, match="boot id"):
        Agent(
            world.config,
            world.link,
            world.units,
            Journal(world.config.journal_dir),
            boot="",
            worker_uid=os.getuid(),
        )


def test_an_in_flight_poll_holds_its_slot(world: World) -> None:
    world.agent.tick()
    world.offer()
    seen: list[int] = []
    original = world.link.call

    def watching(route: Route, request: BaseModel, reply_model: type[Any], **kw: Any) -> Any:
        if route is Route.LEASE:
            seen.append(world.agent.free_slots())
        return original(route, request, reply_model, **kw)

    world.link.call = watching  # type: ignore[method-assign]
    world.agent.poll_once()
    assert seen == [0], "the main loop sees no free slot while a poll is out"


def test_a_queued_grant_starts_once_when_a_hello_lists_it(world: World) -> None:
    """The poller queued a grant, and a later poll got no answer: the next hello lists
    the grant. It is started from the queue before the hello, so settling it neither
    restarts it nor starts a second worker on its workspace."""
    world.agent.tick()
    world.offer()
    assert world.agent.poll_once()
    world.agent._hello_again.set()
    world.agent.tick()
    assert [u for u, _a, _c in world.units.started] == ["ctr-worker-t1-a1-r0"]
    assert Route.RESTART not in world.link.calls
    assert world.table.phase("t1") is Phase.HELD


def test_a_push_of_a_dropped_lease_has_no_time_left(world: World) -> None:
    jobs: list[Any] = []
    world.agent._spawn = jobs.append  # type: ignore[assignment]
    unit = world.started_worker()
    world.exit(unit, 0)
    world.agent.tick()
    assert len(jobs) == 1, "the push waits on its thread"
    world.sup_clock.advance(1000)  # the supervisor lets the lease expire
    world.advance(30)
    world.agent.tick()
    assert Journal(world.config.journal_dir).entries() == [], "dropped as stale"
    jobs[0]()
    assert world.pushes.allowed == [False]


def test_a_result_refused_for_good_is_not_sent_again(world: World) -> None:
    unit = world.started_worker()
    world.exit(unit, 0)
    original = world.link.call

    def refusing(route: Route, request: BaseModel, reply_model: type[Any], **kw: Any) -> Any:
        if route is Route.RESULT:
            world.link.calls.append(route)
            raise AgentApiError(ErrorCode.REFUSED, "the result is already in", 409)
        return original(route, request, reply_model, **kw)

    world.link.call = refusing  # type: ignore[method-assign]
    world.agent.tick()
    assert Journal(world.config.journal_dir).entries() == []
    assert world.agent.free_slots() == 1
    sent = world.link.calls.count(Route.RESULT)
    world.advance(2)
    world.agent.tick()
    assert world.link.calls.count(Route.RESULT) == sent == 1


def test_a_worker_the_agent_stopped_before_it_went_down_is_reported(world: World) -> None:
    """The agent stopped the worker at the supervisor's request and went down before it
    reported the result: the agent after it reports the stop, and asks no restart (one
    the supervisor would refuse for the stop it asked for)."""
    world.started_worker()
    world.table.request_stop("t1", RenewStatus.STOP, "cancelled")
    world.advance(30)
    world.agent.tick()
    assert _journaled(world).stopped_by == "stop"
    assert world.table.phase("t1") is Phase.HELD, "its result is not reported yet"
    _restart_agent(world)
    world.agent.tick()
    results = [e.result for e in world.events() if e.kind is EventKind.RESULT]
    assert len(results) == 1 and results[0] is not None
    assert results[0].stopped_by == "stop"
    assert Route.RESTART not in world.link.calls


def test_the_deadline_counts_from_when_the_grant_arrived(world: World) -> None:
    """A long poll answers when it grants: the supervisor times the lease from then,
    so the agent's deadline does not lose the time the poll waited."""
    world.agent.tick()
    world.offer()
    original = world.link.call

    def waiting(route: Route, request: BaseModel, reply_model: type[Any], **kw: Any) -> Any:
        if route is Route.LEASE:
            world.now += 100
        return original(route, request, reply_model, **kw)

    world.link.call = waiting  # type: ignore[method-assign]
    assert world.agent.poll_once()
    world.agent.tick()
    assert world.units.deadlines[-1][1] == pytest.approx(840)


def test_a_restart_carries_the_old_workers_timer_on_to_be_stopped(world: World) -> None:
    unit = world.started_worker()
    old_timer = world.units.deadlines[-1][2]
    world.exit(unit, code=None)
    world.advance(60)
    _restart_agent(world)
    world.agent.tick()
    assert world.units.started[-1][0] == "ctr-worker-t1-a1-r1"
    assert old_timer in world.units.cleared
    assert _journaled(world).stale_timers == ()
