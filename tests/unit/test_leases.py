"""The supervisor's lease table (ADR-0048 sections 2 and 7).

Driven on a fake clock: a lease lives ``lease_ttl_s`` past the supervisor's receipt
of its last renewal, its task is not offered again until ``regrant_grace_s`` after it
expired, every message carries the current token, and a restart is current-only,
admitted, bounded and idempotent by request id.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_task_runner.agent.protocol import (
    ErrorCode,
    HelloRequest,
    PushRequest,
    ReleaseRequest,
    RenewItem,
    RenewRequest,
    RenewStatus,
    RestartRequest,
    ResultRequest,
)
from claude_task_runner.clock import FakeClock, RealClock
from claude_task_runner.config.schema import AgentApiSettings, AgentEntry
from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import state_path_for, state_write_lock, write_state_atomic
from claude_task_runner.supervisor import leases as leases_mod
from claude_task_runner.supervisor.leases import (
    EventKind,
    LeaseBusy,
    LeaseError,
    LeaseFileError,
    LeaseTable,
    LeaseWriteError,
    Offer,
    Phase,
    lease_path,
)

DIGEST = "0" * 64
AGENTS = [
    AgentEntry(name="picasso", key_sha256=[DIGEST], accounts=["agy1"]),
    AgentEntry(name="other", key_sha256=["1" * 64], accounts=["agy2"]),
]
OWNER = {"agy1.3p": "picasso", "agy1.gemini": "picasso", "agy2.3p": "other"}


def _settings(**overrides: float) -> AgentApiSettings:
    return AgentApiSettings.model_validate(
        {
            "lease_ttl_s": 900,
            "kill_margin_s": 60,
            "regrant_grace_s": 60,
            "renew_interval_s": 30,
            "max_restarts": 2,
            **overrides,
        }
    )


def _offer(task_id: str = "t1", account: str = "agy1.3p", attempt: int = 1) -> Offer:
    return Offer(
        task_id=task_id,
        attempt=attempt,
        account=account,
        linux_user="agy-worker",
        argv=["agy", "-p", "x"],
        env={"TASK_ID": task_id},
        cwd="/srv/agy-work/t1",
        session_id=None,
        start_sha="abc123",
    )


def _table(
    clock: FakeClock | RealClock,
    *,
    queue_dir: Path | None = None,
    admit: dict[str, str] | None = None,
    **settings: float,
) -> LeaseTable:
    refusals = admit or {}
    return LeaseTable(
        _settings(**settings),
        AGENTS,
        OWNER.get,
        clock,
        queue_dir=queue_dir,
        admit=refusals.get,
    )


def _hello(table: LeaseTable, agent: str = "picasso", accounts: list[str] | None = None) -> None:
    table.hello(agent, HelloRequest(agent=agent, accounts=accounts or ["agy1.3p"], slots=2))


def _granted(table: LeaseTable, task_id: str = "t1") -> str:
    table.offer(_offer(task_id))
    grant = table.take("picasso", 0)
    assert grant is not None
    assert grant.task_id == task_id
    return grant.token


def _renew(table: LeaseTable, token: str, task_id: str = "t1", **kw: object) -> RenewStatus:
    item = RenewItem.model_validate({"task_id": task_id, "token": token, "worker": "running", **kw})
    return table.renew("picasso", RenewRequest(leases=[item])).leases[task_id].status


def _drain(table: LeaseTable, task_id: str = "t1") -> list[EventKind]:
    kinds = []
    while (event := table.next_event(task_id, 0)) is not None:
        kinds.append(event.kind)
    return kinds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 12, 17, tzinfo=UTC))


def test_grant_carries_the_offer_and_a_fresh_token(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    table.offer(_offer())
    grant = table.take("picasso", 0)
    assert grant is not None
    assert (grant.task_id, grant.attempt, grant.account, grant.start_sha) == (
        "t1",
        1,
        "agy1.3p",
        "abc123",
    )
    assert grant.argv == ["agy", "-p", "x"]
    assert len(grant.token) == 32
    assert table.phase("t1") is Phase.HELD
    assert _drain(table) == [EventKind.TAKEN]


def test_an_agent_is_given_nothing_before_hello(clock: FakeClock) -> None:
    table = _table(clock)
    table.offer(_offer())
    with pytest.raises(LeaseError) as exc:
        table.take("picasso", 0)
    assert exc.value.code is ErrorCode.UNSETTLED


def test_an_agent_takes_only_its_own_accounts_offers(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table, "other", ["agy2.3p"])
    table.offer(_offer())
    assert table.take("other", 0) is None
    assert table.phase("t1") is Phase.OFFERED


def test_hello_refuses_an_account_the_agent_does_not_serve(clock: FakeClock) -> None:
    table = _table(clock)
    with pytest.raises(LeaseError) as exc:
        _hello(table, "picasso", ["agy2.3p"])
    assert exc.value.code is ErrorCode.NOT_YOURS


def test_an_unknown_agent_is_refused(clock: FakeClock) -> None:
    table = _table(clock)
    with pytest.raises(LeaseError) as exc:
        table.take("nobody", 0)
    assert exc.value.code is ErrorCode.NOT_YOURS


def test_offer_for_an_account_no_agent_serves_is_refused(clock: FakeClock) -> None:
    table = _table(clock)
    with pytest.raises(LeaseError) as exc:
        table.offer(_offer(account="native"))
    assert exc.value.code is ErrorCode.REFUSED


def test_oldest_offer_is_granted_first(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    table.offer(_offer("t2"))
    clock.advance(1)
    table.offer(_offer("t1"))
    first = table.take("picasso", 0)
    assert first is not None
    assert first.task_id == "t2"


def test_renewal_restarts_the_ttl_from_the_supervisors_receipt(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    clock.advance(899)
    assert _renew(table, token) is RenewStatus.OK
    clock.advance(899)
    assert table.phase("t1") is Phase.HELD
    clock.advance(1)
    assert table.phase("t1") is Phase.EXPIRED


def test_an_unrenewed_lease_expires_and_its_follower_is_told(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    clock.advance(900)
    assert _renew(table, token) is RenewStatus.STALE_LEASE
    assert _drain(table) == [EventKind.EXPIRED]


def test_an_expired_task_is_not_offered_again_within_the_grace(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    _granted(table)
    clock.advance(900)
    assert table.phase("t1") is Phase.EXPIRED
    clock.advance(59)
    with pytest.raises(LeaseBusy, match="granted again in 1 s"):
        table.offer(_offer(attempt=2))
    clock.advance(1)
    table.offer(_offer(attempt=2))
    assert table.phase("t1") is Phase.OFFERED


def test_a_live_lease_blocks_a_second_offer(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    _granted(table)
    with pytest.raises(LeaseBusy, match="phase held"):
        table.offer(_offer(attempt=2))


def test_a_wrong_token_is_stale_and_changes_nothing(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    clock.advance(800)
    assert _renew(table, "not-the-token") is RenewStatus.STALE_LEASE
    clock.advance(100)
    assert table.phase("t1") is Phase.EXPIRED, "a stale renewal must not extend the lease"
    with pytest.raises(LeaseError) as exc:
        table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    assert exc.value.code is ErrorCode.STALE_LEASE


@pytest.mark.parametrize("what", ["result", "release", "restart"])
def test_another_agent_with_the_right_token_is_not_yours(clock: FakeClock, what: str) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    with pytest.raises(LeaseError) as exc:
        if what == "result":
            table.result("other", ResultRequest(task_id="t1", token=token, exit_code=0))
        elif what == "release":
            table.release("other", ReleaseRequest(task_id="t1", token=token, reason="deadline"))
        else:
            table.restart("other", RestartRequest(task_id="t1", token=token, request_id="req-0001"))
    assert exc.value.code is ErrorCode.NOT_YOURS
    assert table.phase("t1") is Phase.HELD


def test_events_reach_the_follower_in_order(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    _renew(table, token, events=["a", "b"])
    _renew(table, token, events=[])
    _renew(table, token, events=["c"])
    first = table.next_event("t1", 0)
    second = table.next_event("t1", 0)
    assert first is not None and first.lines == ("a", "b")
    assert second is not None and second.lines == ("c",)
    assert table.next_event("t1", 0) is None


def test_a_requested_stop_rides_on_the_next_renewal(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.request_stop("t1", RenewStatus.CAP_REACHED, "max_duration_s")
    reply = table.renew(
        "picasso", RenewRequest(leases=[RenewItem(task_id="t1", token=token, worker="running")])
    )
    assert reply.leases["t1"].status is RenewStatus.CAP_REACHED
    assert reply.leases["t1"].detail == "max_duration_s"
    with pytest.raises(ValueError, match="not a stop"):
        table.request_stop("t1", RenewStatus.OK, "")


def test_result_then_push_ends_the_lease(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0, events=["last"]))
    assert table.phase("t1") is Phase.RESULTED
    assert _renew(table, token) is RenewStatus.OK, "renewed until the push is reported"
    table.push("picasso", PushRequest(task_id="t1", token=token, status="pushed", commit="f00"))
    assert table.phase("t1") is Phase.DONE
    events = []
    while (event := table.next_event("t1", 0)) is not None:
        events.append(event)
    assert [e.kind for e in events] == [EventKind.LINES, EventKind.RESULT, EventKind.PUSH]
    assert events[1].result is not None and events[1].result.exit_code == 0
    assert events[2].push is not None and events[2].push.commit == "f00"
    assert _renew(table, token) is RenewStatus.STALE_LEASE
    table.forget("t1")
    assert table.phase("t1") is None


def test_a_push_before_the_result_is_refused(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    with pytest.raises(LeaseError) as exc:
        table.push("picasso", PushRequest(task_id="t1", token=token, status="pushed"))
    assert exc.value.code is ErrorCode.REFUSED


def test_a_second_different_result_is_refused(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    with pytest.raises(LeaseError) as exc:
        table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=1))
    assert exc.value.code is ErrorCode.REFUSED


def test_a_repeated_result_and_push_are_answered_as_before(clock: FakeClock) -> None:
    """The agent resends a request whose answer it lost; once the first is recorded,
    the same request with the same token is acknowledged and changes nothing, so a push
    that succeeded is never taken for a stale lease."""
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    result = ResultRequest(task_id="t1", token=token, exit_code=0, events=["last"])
    table.result("picasso", result)
    table.result("picasso", result)
    assert _drain(table) == [EventKind.LINES, EventKind.RESULT], "the repeat queues nothing"
    push = PushRequest(task_id="t1", token=token, status="pushed", commit="f00")
    table.push("picasso", push)
    table.push("picasso", push)
    table.result("picasso", result)
    assert _drain(table) == [EventKind.PUSH]
    assert table.phase("t1") is Phase.DONE
    with pytest.raises(LeaseError) as exc:
        table.push("picasso", push.model_copy(update={"status": "failed"}))
    assert exc.value.code is ErrorCode.STALE_LEASE, "a different report is no repeat"
    with pytest.raises(LeaseError) as exc:
        table.push("picasso", push.model_copy(update={"token": "not-it"}))
    assert exc.value.code is ErrorCode.STALE_LEASE
    with pytest.raises(LeaseError) as exc:
        table.push("other", push)
    assert exc.value.code is ErrorCode.STALE_LEASE


def test_a_result_survives_a_supervisor_restart(clock: FakeClock, tmp_path: Path) -> None:
    """The record keeps the result: a restarted supervisor replays it to the new
    follower, and the agent's resend of it is acknowledged."""
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    result = ResultRequest(
        task_id="t1", token=token, exit_code=3, stopped_by="deadline", stderr_tail="boom"
    )
    table.result("picasso", result)

    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    assert reloaded.phase("t1") is Phase.RESULTED
    event = reloaded.next_event("t1", 0)
    assert event is not None and event.kind is EventKind.RESULT
    assert event.result == result.model_copy(update={"events": []})
    _hello(reloaded)
    reloaded.result("picasso", result)
    reloaded.push("picasso", PushRequest(task_id="t1", token=token, status="nothing"))
    assert _drain(reloaded) == [EventKind.PUSH]


def _restart(table: LeaseTable, token: str, request_id: str = "req-0001") -> str:
    grant = table.restart(
        "picasso", RestartRequest(task_id="t1", token=token, request_id=request_id)
    )
    return grant.token


def test_restart_issues_a_new_token_for_the_same_attempt(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    new = _restart(table, token)
    assert new != token
    assert _renew(table, token) is RenewStatus.STALE_LEASE, "the old token is fenced off"
    assert _renew(table, new) is RenewStatus.OK
    assert _drain(table) == [EventKind.RESTARTED]
    grant = table.hello(
        "picasso", HelloRequest(agent="picasso", accounts=["agy1.3p"], slots=1)
    ).leases[0]
    assert (grant.attempt, grant.restarts, grant.token) == (1, 1, new)


def test_restart_is_idempotent_by_request_id(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    first = _restart(table, token, "req-0001")
    again = _restart(table, token, "req-0001")
    assert again == first
    assert (
        table.hello("picasso", HelloRequest(agent="picasso", accounts=["agy1.3p"], slots=1))
        .leases[0]
        .restarts
        == 1
    )


def test_restart_past_expiry_is_refused_even_inside_the_grace(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    clock.advance(900)
    with pytest.raises(LeaseError) as exc:
        _restart(table, token)
    assert exc.value.code is ErrorCode.STALE_LEASE


def test_restart_is_refused_when_the_account_may_not_take_a_task(clock: FakeClock) -> None:
    table = _table(clock, admit={"agy1.3p": "the account is paused"})
    _hello(table)
    token = _granted(table)
    _drain(table)
    with pytest.raises(LeaseError, match="the account is paused") as exc:
        _restart(table, token)
    assert exc.value.code is ErrorCode.REFUSED
    assert table.phase("t1") is Phase.RELEASED
    assert _drain(table) == [EventKind.RELEASED]


def test_restarts_are_bounded_by_max_restarts(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    token = _restart(table, token, "req-0001")
    token = _restart(table, token, "req-0002")
    with pytest.raises(LeaseError, match="max_restarts") as exc:
        _restart(table, token, "req-0003")
    assert exc.value.code is ErrorCode.REFUSED
    assert table.phase("t1") is Phase.RELEASED


def test_restart_after_the_result_is_refused(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    with pytest.raises(LeaseError) as exc:
        _restart(table, token)
    assert exc.value.code is ErrorCode.REFUSED


def test_hello_lists_held_leases_and_new_work_waits_until_they_are_settled(
    clock: FakeClock,
) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.offer(_offer("t2"))
    reply = table.hello("picasso", HelloRequest(agent="picasso", accounts=["agy1.3p"], slots=2))
    assert [g.task_id for g in reply.leases] == ["t1"]
    assert reply.leases[0].token == token
    assert (reply.renew_interval_s, reply.lease_ttl_s, reply.kill_margin_s) == (30, 900, 60)
    with pytest.raises(LeaseError, match="settle these leases first: t1") as exc:
        table.take("picasso", 0)
    assert exc.value.code is ErrorCode.UNSETTLED
    assert _renew(table, token) is RenewStatus.OK
    grant = table.take("picasso", 0)
    assert grant is not None and grant.task_id == "t2"


@pytest.mark.parametrize(
    "reason", ["workspace_unusable", "restart_failed", "worker_gone", "deadline"]
)
def test_release_frees_the_task_at_once(clock: FakeClock, reason: str) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    table.release(
        "picasso",
        ReleaseRequest.model_validate({"task_id": "t1", "token": token, "reason": reason}),
    )
    assert table.phase("t1") is Phase.RELEASED
    assert _drain(table) == [EventKind.RELEASED]
    table.offer(_offer(attempt=2))
    assert table.phase("t1") is Phase.OFFERED


def test_an_unstoppable_worker_holds_its_task_until_it_is_gone(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="terminate_failed"))
    assert table.phase("t1") is Phase.UNSTOPPABLE
    clock.advance(10_000)
    assert table.phase("t1") is Phase.UNSTOPPABLE, "it does not expire into a regrant"
    with pytest.raises(LeaseBusy, match="could not be stopped"):
        table.offer(_offer(attempt=2))
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="worker_gone"))
    assert table.phase("t1") is Phase.RELEASED


def test_leases_are_recorded_and_reloaded_with_a_fresh_ttl(
    clock: FakeClock, tmp_path: Path
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    record = json.loads(lease_path(tmp_path, "t1").read_text())
    assert (record["phase"], record["token"], record["attempt"]) == ("held", token, 1)
    clock.advance(840)

    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    clock.advance(899)
    assert reloaded.phase("t1") is Phase.HELD, "the TTL starts again from the reload"
    with pytest.raises(LeaseError, match="say hello first"):
        reloaded.take("picasso", 0)
    assert _renew(reloaded, token) is RenewStatus.OK


def test_an_expired_lease_reloads_with_the_rest_of_its_grace(
    clock: FakeClock, tmp_path: Path
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    _granted(table)
    clock.advance(920)
    assert table.phase("t1") is Phase.EXPIRED
    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    clock.advance(39)
    with pytest.raises(LeaseBusy, match="in 1 s"):
        reloaded.offer(_offer(attempt=2))
    clock.advance(1)
    reloaded.offer(_offer(attempt=2))


def test_a_lease_not_renewed_past_its_kill_margin_reloads_expired(
    clock: FakeClock, tmp_path: Path
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    clock.advance(841)

    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    assert reloaded.phase("t1") is Phase.EXPIRED, "its agent stopped the worker by now"
    assert _drain(reloaded) == [EventKind.EXPIRED]
    with pytest.raises(LeaseBusy, match="in 119 s"):
        reloaded.offer(_offer(attempt=2))
    _hello(reloaded)
    assert _renew(reloaded, token) is RenewStatus.STALE_LEASE
    assert json.loads(lease_path(tmp_path, "t1").read_text())["phase"] == "expired"


def test_each_renewal_is_recorded_for_a_restart(clock: FakeClock, tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    clock.advance(800)
    assert _renew(table, token) is RenewStatus.OK
    granted_at = json.loads(lease_path(tmp_path, "t1").read_text())["renewed_at"]
    assert granted_at == "2026-12-17T00:00:00+00:00", "the renewal waits for flush()"
    table.flush()
    clock.advance(800)

    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    assert reloaded.phase("t1") is Phase.HELD


def test_an_ended_lease_is_not_reloaded_and_forget_removes_its_file(
    clock: FakeClock, tmp_path: Path
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="deadline"))
    assert _table(clock, queue_dir=tmp_path).load() == []
    table.forget("t1")
    assert not lease_path(tmp_path, "t1").exists()


def _record(tmp_path: Path, clock: FakeClock) -> dict[str, object]:
    (tmp_path / "state").mkdir(exist_ok=True)
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    _granted(table)
    data: dict[str, object] = json.loads(lease_path(tmp_path, "t1").read_text())
    return data


@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(lambda data: "{not json", id="not-json"),
        pytest.param(lambda data: "[]", id="not-an-object"),
        pytest.param(lambda data: json.dumps({**data, "phase": "lost"}), id="unknown-phase"),
        pytest.param(
            lambda data: json.dumps({k: v for k, v in data.items() if k != "token"}),
            id="missing-key",
        ),
        pytest.param(lambda data: json.dumps({**data, "version": 2}), id="unknown-version"),
        pytest.param(
            lambda data: json.dumps({**data, "renewed_at": "2026-12-17T00:00:00"}),
            id="naive-time",
        ),
        pytest.param(lambda data: json.dumps({**data, "task_id": "t2"}), id="wrong-task"),
    ],
)
def test_an_unreadable_lease_record_stops_the_load(
    clock: FakeClock, tmp_path: Path, spoil: Callable[[dict[str, object]], str]
) -> None:
    path = lease_path(tmp_path, "t1")
    path.write_text(spoil(_record(tmp_path, clock)))
    reloaded = _table(clock, queue_dir=tmp_path)
    with pytest.raises(LeaseFileError, match=r"t1\.json"):
        reloaded.load()
    assert reloaded.held() == [], "nothing is loaded"
    assert path.exists(), "the record stays for the operator to inspect"


def test_released_and_untaken_records_are_removed_on_load(clock: FakeClock, tmp_path: Path) -> None:
    data = _record(tmp_path, clock)
    for task_id, phase in (("t3", "released"), ("t4", "offered")):
        lease_path(tmp_path, task_id).write_text(
            json.dumps({**data, "task_id": task_id, "phase": phase})
        )
    assert _table(clock, queue_dir=tmp_path).load() == ["t1"]
    assert sorted(p.stem for p in lease_path(tmp_path, "t1").parent.glob("*.json")) == ["t1"]


def _state(tmp_path: Path, task_id: str, status: str, attempts: int) -> None:
    write_state_atomic(
        TaskState(task_id=task_id, status=status, attempts=attempts),  # type: ignore[arg-type]
        state_path_for(tmp_path, task_id),
    )


def test_a_done_record_stays_until_its_run_is_recorded(
    clock: FakeClock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data = _record(tmp_path, clock)
    lease_path(tmp_path, "t1").unlink()
    for task_id in ("t2", "t3", "t4", "t5"):
        lease_path(tmp_path, task_id).write_text(
            json.dumps({**data, "task_id": task_id, "phase": "done"})
        )
    _state(tmp_path, "t2", "running", 1)  # its follower never recorded the run
    _state(tmp_path, "t3", "completed", 1)  # recorded
    _state(tmp_path, "t4", "running", 2)  # a later attempt runs
    # t5 has no state that can be read
    assert _table(clock, queue_dir=tmp_path).load() == ["t2"]
    on_disk = sorted(p.stem for p in lease_path(tmp_path, "t1").parent.glob("*.json"))
    assert on_disk == ["t2", "t5"]
    assert "t5: its lease is done, and its state cannot be read" in caplog.text


def test_a_reloaded_done_lease_replays_its_result_and_push(
    clock: FakeClock, tmp_path: Path
) -> None:
    (tmp_path / "state").mkdir(exist_ok=True)
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    table.result(
        "picasso", ResultRequest(task_id="t1", token=token, exit_code=0, events=['{"a":1}'])
    )
    table.push(
        "picasso",
        PushRequest(task_id="t1", token=token, status="pushed", branch="b", commit="c" * 40),
    )
    _state(tmp_path, "t1", "running", 1)

    again = _table(clock, queue_dir=tmp_path)
    assert again.load() == ["t1"]
    assert again.phase("t1") is Phase.DONE
    result = again.next_event("t1", 0)
    push = again.next_event("t1", 0)
    assert result is not None and result.kind is EventKind.RESULT
    assert result.result is not None and result.result.exit_code == 0
    assert result.result.events == [], "its lines are in the stdout log already"
    assert push is not None and push.kind is EventKind.PUSH
    assert push.push is not None and push.push.commit == "c" * 40
    again.forget("t1")
    assert not lease_path(tmp_path, "t1").exists()


def test_a_long_poll_wakes_when_an_offer_arrives() -> None:
    table = _table(RealClock())
    _hello(table)
    got: list[object] = []
    taker = threading.Thread(target=lambda: got.append(table.take("picasso", 5)))
    taker.start()
    time.sleep(0.05)
    table.offer(_offer())
    taker.join(timeout=5)
    assert not taker.is_alive()
    assert len(got) == 1 and got[0] is not None


def test_a_long_poll_with_nothing_to_grant_answers_none() -> None:
    table = _table(RealClock())
    _hello(table)
    started = time.monotonic()
    assert table.take("picasso", 0.05) is None
    assert time.monotonic() - started >= 0.05


def test_an_offer_no_agent_takes_is_withdrawn_after_the_offer_timeout() -> None:
    table = _table(RealClock(), offer_timeout_s=0.05)
    table.offer(_offer())
    assert table.wait_taken("t1") is False
    assert table.phase("t1") is None
    table.offer(_offer(attempt=2))


def test_wait_taken_answers_once_the_agent_takes_the_offer() -> None:
    table = _table(RealClock(), offer_timeout_s=5)
    _hello(table)
    table.offer(_offer())
    taker = threading.Thread(target=lambda: table.take("picasso", 5))
    taker.start()
    try:
        assert table.wait_taken("t1") is True
    finally:
        taker.join(timeout=5)
    assert table.next_event("t1", 0) is not None


def test_wait_taken_for_no_offer_is_false(clock: FakeClock) -> None:
    assert _table(clock).wait_taken("t1") is False


# -- expiry boundaries ---------------------------------------------------------------


def test_a_lease_expires_at_exactly_its_ttl(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    clock.advance(899.999)
    assert table.phase("t1") is Phase.HELD
    clock.advance(0.001)
    assert table.phase("t1") is Phase.EXPIRED
    assert _renew(table, token) is RenewStatus.STALE_LEASE


def test_the_grace_runs_from_the_expiry_not_from_when_it_is_noticed(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    _granted(table)
    clock.advance(950)
    with pytest.raises(LeaseBusy, match="in 10 s"):
        table.offer(_offer(attempt=2))
    clock.advance(10)
    table.offer(_offer(attempt=2))


@pytest.mark.parametrize("reason", ["deadline", "terminate_failed"])
def test_a_release_after_expiry_is_stale_and_the_grace_holds(clock: FakeClock, reason: str) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    clock.advance(900)
    with pytest.raises(LeaseError) as exc:
        table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason=reason))
    assert exc.value.code is ErrorCode.STALE_LEASE
    assert table.phase("t1") is Phase.EXPIRED, "not released, not held as unstoppable"
    clock.advance(59)
    with pytest.raises(LeaseBusy):
        table.offer(_offer(attempt=2))
    clock.advance(1)
    table.offer(_offer(attempt=2))


def test_a_waiting_follower_wakes_at_the_expiry() -> None:
    table = _table(
        RealClock(), lease_ttl_s=0.3, kill_margin_s=0.1, renew_interval_s=0.1, lease_poll_s=0.1
    )
    _hello(table)
    _granted(table)
    assert table.next_event("t1", 1) is not None
    started = time.monotonic()
    event = table.next_event("t1", 5)
    assert event is not None and event.kind is EventKind.EXPIRED
    assert time.monotonic() - started < 1


# -- hello, slots and accounts -------------------------------------------------------


def test_a_second_hello_lists_the_held_leases_again(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    assert _renew(table, token) is RenewStatus.OK
    assert table.take("picasso", 0) is None, "settled"
    _hello(table)
    with pytest.raises(LeaseError, match="settle these leases first: t1"):
        table.take("picasso", 0)


def test_an_agent_is_granted_only_the_accounts_it_said_hello_with(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table, accounts=["agy1.gemini"])
    table.offer(_offer(account="agy1.3p"))
    assert table.take("picasso", 0) is None
    assert table.phase("t1") is Phase.OFFERED


def test_an_agent_is_granted_no_more_leases_than_its_slots(clock: FakeClock) -> None:
    table = _table(clock)
    table.hello("picasso", HelloRequest(agent="picasso", accounts=["agy1.3p"], slots=1))
    token = _granted(table)
    table.offer(_offer("t2"))
    assert table.take("picasso", 0) is None
    assert table.phase("t2") is Phase.OFFERED
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="terminate_failed"))
    assert table.take("picasso", 0) is None, "a worker it could not stop fills its slot"
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="worker_gone"))
    grant = table.take("picasso", 0)
    assert grant is not None and grant.task_id == "t2"


def test_hello_lists_the_workers_an_agent_could_not_stop(clock: FakeClock) -> None:
    """An agent that lost its journal learns the token to report the worker gone with;
    the lease needs no settling, so the agent still takes work for its other slots."""
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="terminate_failed"))
    reply = table.hello("picasso", HelloRequest(agent="picasso", accounts=["agy1.3p"], slots=2))
    assert reply.leases == []
    assert [(g.task_id, g.token) for g in reply.unstoppable] == [("t1", token)]
    table.offer(_offer("t2"))
    assert table.take("picasso", 0) is not None
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="worker_gone"))
    assert table.phase("t1") is Phase.RELEASED
    assert (
        table.hello(
            "picasso", HelloRequest(agent="picasso", accounts=["agy1.3p"], slots=2)
        ).unstoppable
        == []
    )


def test_close_wakes_a_waiting_take() -> None:
    table = _table(RealClock())
    _hello(table)
    got: list[object] = []
    taker = threading.Thread(target=lambda: got.append(table.take("picasso", 30)))
    taker.start()
    time.sleep(0.1)
    started = time.monotonic()
    table.close()
    taker.join(5)
    assert got == [None]
    assert time.monotonic() - started < 2
    table.offer(_offer())
    assert table.take("picasso", 0) is None, "nothing is granted once closed"


def test_tokens_are_compared_in_constant_time(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    seen: list[tuple[bytes, bytes]] = []
    real = leases_mod.hmac.compare_digest

    def compare(a: bytes, b: bytes) -> bool:
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(leases_mod.hmac, "compare_digest", compare)
    assert _renew(table, "wrong") is RenewStatus.STALE_LEASE
    assert _renew(table, token) is RenewStatus.OK
    assert seen == [(token.encode(), b"wrong"), (token.encode(), token.encode())]


# -- renewals ------------------------------------------------------------------------


def test_an_empty_renewal_answers_nothing(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    assert table.renew("picasso", RenewRequest(leases=[])).leases == {}


def test_a_renewal_naming_a_lease_twice_does_not_parse() -> None:
    item = {"task_id": "t1", "token": "x", "worker": "running"}
    with pytest.raises(ValueError, match="twice: t1"):
        RenewRequest.model_validate({"leases": [item, item]})


def test_lines_nobody_follows_are_bounded(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(leases_mod, "MAX_QUEUED_LINES", 3)
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    for lines in (["a", "b"], ["c"], ["d"], ["e"]):
        assert _renew(table, token, events=lines) is RenewStatus.OK
    lines_seen = []
    while (event := table.next_event("t1", 0)) is not None:
        lines_seen.extend(event.lines)
    assert lines_seen == ["a", "b", "c"]
    assert caplog.text.count("later lines are dropped") == 1
    assert _renew(table, token, events=["f"]) is RenewStatus.OK
    assert [e.lines for e in iter(lambda: table.next_event("t1", 0), None)] == [("f",)]


def test_renewals_and_expiry_on_one_table_from_many_threads() -> None:
    clock = FakeClock(datetime(2026, 12, 17, tzinfo=UTC))
    table = _table(clock, lease_ttl_s=100, kill_margin_s=10, renew_interval_s=5)
    _hello(table)
    tokens = {}
    for task_id in ("t1", "t2"):
        table.offer(_offer(task_id))
        grant = table.take("picasso", 0)
        assert grant is not None
        tokens[grant.task_id] = grant.token
    statuses: list[RenewStatus] = []
    errors: list[BaseException] = []

    def renew(task_id: str) -> None:
        try:
            for _ in range(300):
                statuses.append(_renew(table, tokens[task_id], task_id))
        except BaseException as exc:
            errors.append(exc)

    def advance() -> None:
        for _ in range(300):
            clock.advance(1)
            table.phase("t1")

    threads = [threading.Thread(target=renew, args=(t,)) for t in tokens]
    threads.append(threading.Thread(target=advance))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert set(statuses) <= {RenewStatus.OK, RenewStatus.STALE_LEASE}
    phases = dict(table.held())
    for task_id in tokens:
        assert phases[task_id] in (Phase.HELD, Phase.EXPIRED)
        expired = phases[task_id] is Phase.EXPIRED
        assert (_renew(table, tokens[task_id], task_id) is RenewStatus.STALE_LEASE) == expired


# -- restarts ------------------------------------------------------------------------


def test_a_retried_restart_after_a_later_restart_is_stale(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    first = _restart(table, token, "req-0001")
    _restart(table, first, "req-0002")
    with pytest.raises(LeaseError) as exc:
        _restart(table, token, "req-0001")
    assert exc.value.code is ErrorCode.STALE_LEASE


@pytest.mark.parametrize("status", [RenewStatus.CAP_REACHED, RenewStatus.STOP])
def test_a_pending_stop_refuses_a_restart(clock: FakeClock, status: RenewStatus) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    _drain(table)
    table.request_stop("t1", status, "max_turns")
    with pytest.raises(
        LeaseError, match=f"asked for the worker to stop \\({status.value}: max_turns"
    ):
        _restart(table, token)
    assert table.phase("t1") is Phase.RELEASED
    assert _drain(table) == [EventKind.RELEASED]


# -- writes --------------------------------------------------------------------------


def _failing_writes(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Make every lease write fail while the returned flag is set."""
    failing = [True]
    real = leases_mod.write_json_atomic

    def write(path: Path, payload: dict[str, object]) -> None:
        if failing[0]:
            raise OSError(28, "No space left on device")
        real(path, payload)

    monkeypatch.setattr(leases_mod, "write_json_atomic", write)
    return failing


def test_a_grant_that_cannot_be_written_is_not_given(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    table.offer(_offer())
    failing = _failing_writes(monkeypatch)
    with pytest.raises(LeaseWriteError, match="No space left"):
        table.take("picasso", 0)
    assert table.phase("t1") is Phase.OFFERED
    assert _drain(table) == []
    assert not lease_path(tmp_path, "t1").exists()
    failing[0] = False
    grant = table.take("picasso", 0)
    assert grant is not None
    assert json.loads(lease_path(tmp_path, "t1").read_text())["token"] == grant.token


def test_a_restart_that_cannot_be_written_keeps_the_old_token(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    _drain(table)
    failing = _failing_writes(monkeypatch)
    with pytest.raises(LeaseWriteError):
        _restart(table, token)
    assert _drain(table) == []
    failing[0] = False
    assert _renew(table, token) is RenewStatus.OK, "the old token is still the lease's"
    new = _restart(table, token)
    assert (
        table.restart(
            "picasso", RestartRequest(task_id="t1", token=new, request_id="req-0002")
        ).restarts
        == 2
    ), "the failed restart was not counted"


def test_an_end_that_cannot_be_written_is_undone_for_the_agent_to_retry(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    _drain(table)
    failing = _failing_writes(monkeypatch)
    with pytest.raises(LeaseWriteError):
        table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="deadline"))
    with pytest.raises(LeaseWriteError):
        table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    assert table.phase("t1") is Phase.HELD
    assert _drain(table) == [], "no event for a change that did not happen"
    failing[0] = False
    table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    failing[0] = True
    with pytest.raises(LeaseWriteError):
        table.push("picasso", PushRequest(task_id="t1", token=token, status="nothing"))
    assert table.phase("t1") is Phase.RESULTED
    assert _drain(table) == [EventKind.RESULT]


def test_a_renewal_that_cannot_be_written_still_renews(
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    _failing_writes(monkeypatch)
    clock.advance(800)
    assert _renew(table, token) is RenewStatus.OK
    clock.advance(800)
    assert table.phase("t1") is Phase.HELD
    assert "could not record its lease" in caplog.text


def test_a_held_state_lock_does_not_stall_other_requests(tmp_path: Path) -> None:
    """A write waits for its task's state lock with the table's own lock released, so
    the table answers other requests meanwhile."""
    (tmp_path / "state").mkdir()
    table = _table(RealClock(), queue_dir=tmp_path)
    _hello(table)
    _hello(table, "other", ["agy2.3p"])
    table.offer(_offer("t2", account="agy2.3p"))
    grant2 = table.take("other", 0)
    assert grant2 is not None
    table.offer(_offer("t1"))
    held = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with state_write_lock(state_path_for(tmp_path, "t1")):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    held.wait(5)
    taker = threading.Thread(target=lambda: table.take("picasso", 0))
    taker.start()
    try:
        time.sleep(0.2)
        started = time.monotonic()
        reply = table.renew(
            "other",
            RenewRequest(leases=[RenewItem(task_id="t2", token=grant2.token, worker="running")]),
        )
        assert reply.leases["t2"].status is RenewStatus.OK
        assert time.monotonic() - started < 1
    finally:
        release.set()
        holder.join(10)
        taker.join(10)
    assert table.phase("t1") is Phase.HELD


def test_an_older_record_never_overwrites_a_newer_one(clock: FakeClock, tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    stale = leases_mod._Pending("t1", 1, {"phase": "held"})
    table._write(stale)
    assert json.loads(lease_path(tmp_path, "t1").read_text())["phase"] == "resulted"


def _hooked_writes(
    monkeypatch: pytest.MonkeyPatch, hook: Callable[[dict[str, object]], None]
) -> None:
    """Run ``hook`` on each lease record as it is written, with the table's lock
    released; the hook may raise to fail the write."""
    real = leases_mod.write_json_atomic

    def write(path: Path, payload: dict[str, object]) -> None:
        hook(payload)
        real(path, payload)

    monkeypatch.setattr(leases_mod, "write_json_atomic", write)


def test_a_stop_asked_for_during_a_failed_write_stands(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)

    def hook(_payload: dict[str, object]) -> None:
        table.request_stop("t1", RenewStatus.STOP, "cap")
        raise OSError(28, "No space left on device")

    _hooked_writes(monkeypatch, hook)
    with pytest.raises(LeaseWriteError):
        _restart(table, token)
    monkeypatch.undo()
    assert _renew(table, token) is RenewStatus.STOP


def test_a_repeated_restart_waits_until_its_token_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry of a restart whose write is in flight waits for it: when that write
    fails, the retry is not handed the token that was undone."""
    (tmp_path / "state").mkdir()
    table = _table(RealClock(), queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    undone: list[object] = []
    replies: list[str] = []
    retry_done = threading.Event()

    def retry() -> None:
        replies.append(_restart(table, token))
        retry_done.set()

    def hook(payload: dict[str, object]) -> None:
        if undone or payload["restarts"] != 1:
            return
        undone.append(payload["token"])
        threading.Thread(target=retry).start()
        assert not retry_done.wait(0.3), "the retry did not wait for the write"
        raise OSError(28, "No space left on device")

    _hooked_writes(monkeypatch, hook)
    with pytest.raises(LeaseWriteError):
        _restart(table, token)
    assert retry_done.wait(5)
    assert replies and replies[0] != undone[0]
    assert json.loads(lease_path(tmp_path, "t1").read_text())["token"] == replies[0]


def test_a_write_that_raises_something_else_leaves_the_table_usable(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    table.offer(_offer())

    def hook(_payload: dict[str, object]) -> None:
        raise KeyError("a bug")

    _hooked_writes(monkeypatch, hook)
    with pytest.raises(KeyError, match="a bug"):
        table.take("picasso", 0)
    monkeypatch.undo()
    assert table.phase("t1") is Phase.HELD
    table.offer(_offer("t2"))
    assert table.take("picasso", 0) is not None


def test_a_record_of_another_task_loads_nothing(clock: FakeClock, tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    _granted(table, "a1")
    _granted(table, "b1")
    lease_path(tmp_path, "b1").write_text(
        lease_path(tmp_path, "b1").read_text().replace('"b1"', '"c1"')
    )
    reloaded = _table(clock, queue_dir=tmp_path)
    with pytest.raises(LeaseFileError, match="is for task c1"):
        reloaded.load()
    assert reloaded.held() == []


def test_an_expiry_an_offer_notices_is_written(clock: FakeClock, tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    _granted(table)
    clock.advance(901)
    table.offer(_offer("t2"))
    assert json.loads(lease_path(tmp_path, "t1").read_text())["phase"] == "expired"


def test_a_stop_survives_a_supervisor_restart(clock: FakeClock, tmp_path: Path) -> None:
    """The stop asked for is recorded: after a restart, the renewal still answers it,
    and a restart of the worker is refused for it."""
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    table.request_stop("t1", RenewStatus.STOP, "cancelled")

    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    _hello(reloaded)
    assert _renew(reloaded, token) is RenewStatus.STOP
    with pytest.raises(LeaseError, match="asked for the worker to stop"):
        _restart(reloaded, token)


# -- withdrawing an offer: on a stop, or when its dispatch fails --


def test_wait_taken_withdraws_an_untaken_offer_once_the_supervisor_is_stopping() -> None:
    table = _table(RealClock(), offer_timeout_s=60)
    _hello(table)
    table.offer(_offer())
    calls = {"n": 0}

    def stopping() -> bool:
        calls["n"] += 1
        return calls["n"] >= 2  # the stop comes during the wait

    began = time.monotonic()
    assert table.wait_taken("t1", stopping=stopping) is False
    assert time.monotonic() - began < 2.0
    assert table.phase("t1") is None
    assert table.take("picasso", 0) is None


def test_wait_taken_returns_true_for_a_taken_offer_even_while_stopping(
    clock: FakeClock,
) -> None:
    """Once taken, the attempt is the agent's: a stop does not undo it."""
    table = _table(clock)
    _hello(table)
    _granted(table)
    assert table.wait_taken("t1", stopping=lambda: True) is True
    assert table.phase("t1") is not None


def test_withdraw_offer_removes_only_an_untaken_offer(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    assert table.withdraw_offer("t1") is False
    table.offer(_offer())
    assert table.withdraw_offer("t1") is True
    assert table.phase("t1") is None
    assert table.take("picasso", 0) is None
    _granted(table)
    assert table.withdraw_offer("t1") is False
    assert table.phase("t1") is not None
