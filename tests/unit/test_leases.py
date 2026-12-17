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
from claude_task_runner.supervisor.leases import (
    EventKind,
    LeaseBusy,
    LeaseError,
    LeaseTable,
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
    assert len(grant.token) >= 32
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


def test_a_second_result_is_refused(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    with pytest.raises(LeaseError) as exc:
        table.result("picasso", ResultRequest(task_id="t1", token=token, exit_code=0))
    assert exc.value.code is ErrorCode.REFUSED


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


def test_the_operator_may_release_an_unstoppable_task(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    token = _granted(table)
    assert table.operator_release("t1") is False, "only a held unstoppable task"
    table.release("picasso", ReleaseRequest(task_id="t1", token=token, reason="terminate_failed"))
    assert table.operator_release("t1") is True
    assert table.phase("t1") is Phase.RELEASED


def test_withdraw_takes_back_an_offer_not_yet_taken(clock: FakeClock) -> None:
    table = _table(clock)
    _hello(table)
    table.offer(_offer())
    assert table.withdraw("t1") is True
    assert table.take("picasso", 0) is None
    _granted(table)
    assert table.withdraw("t1") is False, "a taken offer is not withdrawn"


def test_leases_are_recorded_and_reloaded_with_a_fresh_ttl(
    clock: FakeClock, tmp_path: Path
) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    token = _granted(table)
    record = json.loads(lease_path(tmp_path, "t1").read_text())
    assert (record["phase"], record["token"], record["attempt"]) == ("held", token, 1)
    clock.advance(890)

    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    clock.advance(899)
    assert reloaded.phase("t1") is Phase.HELD, "the TTL starts again from the reload"
    with pytest.raises(LeaseError, match="say hello first"):
        reloaded.take("picasso", 0)
    assert _renew(reloaded, token) is RenewStatus.OK


def test_an_expired_lease_reloads_with_a_fresh_grace(clock: FakeClock, tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    table = _table(clock, queue_dir=tmp_path)
    _hello(table)
    _granted(table)
    clock.advance(1000)
    assert table.phase("t1") is Phase.EXPIRED
    reloaded = _table(clock, queue_dir=tmp_path)
    assert reloaded.load() == ["t1"]
    with pytest.raises(LeaseBusy):
        reloaded.offer(_offer(attempt=2))
    clock.advance(60)
    reloaded.offer(_offer(attempt=2))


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


def test_an_unreadable_lease_file_is_skipped_loudly(
    clock: FakeClock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = lease_path(tmp_path, "bad")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert _table(clock, queue_dir=tmp_path).load() == []
    assert "cannot be read" in caplog.text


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
