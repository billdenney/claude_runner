"""The supervisor's HTTPS listener and the agent's pinned client (ADR-0048 section 4).

On the loopback address with the test-only certificates in
``tests/fixtures/agent_tls``: authentication comes before anything else, the client
pins the certificate before it sends a byte, and a lease's whole life runs over the
link.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_task_runner.agent.client import (
    AgentApiError,
    AgentClient,
    AgentLinkError,
    PinMismatch,
    SupervisorFailed,
    certificate_pin,
    normalize_pin,
)
from claude_task_runner.agent.keys import key_digest, new_key
from claude_task_runner.agent.protocol import (
    Ack,
    ErrorCode,
    HelloReply,
    HelloRequest,
    LeaseReply,
    LeaseRequest,
    PushRequest,
    RenewItem,
    RenewReply,
    RenewRequest,
    RenewStatus,
    ResultRequest,
    Route,
)
from claude_task_runner.clock import RealClock
from claude_task_runner.config.schema import AgentApiSettings, AgentEntry, Settings
from claude_task_runner.queue.store import state_path_for, state_write_lock
from claude_task_runner.supervisor.agent_api import AgentApiServer, start_agent_api
from claude_task_runner.supervisor.leases import (
    EventKind,
    LeaseTable,
    LeaseWriteError,
    Offer,
    Phase,
)

from .test_agent_settings import _data

TLS = Path(__file__).parent.parent / "fixtures" / "agent_tls"
KEY = new_key()
OTHER_KEY = new_key()


def _pin(cert: Path) -> str:
    return certificate_pin(ssl.PEM_cert_to_DER_cert(cert.read_text()))


@pytest.fixture
def table() -> LeaseTable:
    agents = [
        AgentEntry(name="picasso", key_sha256=[key_digest(KEY)], accounts=["agy1"]),
        AgentEntry(name="other", key_sha256=[key_digest(OTHER_KEY)], accounts=["agy2"]),
    ]
    owner = {"agy1.3p": "picasso", "agy2.3p": "other"}
    return LeaseTable(_settings(), agents, owner.get, RealClock())


def _settings() -> AgentApiSettings:
    return AgentApiSettings(
        enabled=True,
        cert_file=str(TLS / "cert.pem"),
        key_file=str(TLS / "key.pem"),
        lease_poll_s=0.2,
    )


@pytest.fixture
def server(table: LeaseTable) -> Iterator[AgentApiServer]:
    agents = [
        AgentEntry(name="picasso", key_sha256=[key_digest(KEY)], accounts=["agy1"]),
        AgentEntry(name="other", key_sha256=[key_digest(OTHER_KEY)], accounts=["agy2"]),
    ]
    api = AgentApiServer(_settings(), agents, table)
    api.start(port=0)
    yield api
    api.stop()


def _client(server: AgentApiServer, key: str = KEY, pins: list[str] | None = None) -> AgentClient:
    host, port = server.address
    return AgentClient(host, port, pins=pins or [_pin(TLS / "cert.pem")], key=key, timeout_s=10)


def _hello(client: AgentClient, agent: str = "picasso", account: str = "agy1.3p") -> HelloReply:
    return client.call(
        Route.HELLO, HelloRequest(agent=agent, accounts=[account], slots=1), HelloReply
    )


def _offer() -> Offer:
    return Offer(
        task_id="t1",
        attempt=1,
        account="agy1.3p",
        linux_user="agy-worker",
        argv=["agy"],
        env={},
        cwd="/w",
    )


def _raw(server: AgentApiServer, request: bytes) -> str:
    """Send ``request`` as is over TLS and read the whole answer, which ends the
    connection (every refusal here closes it)."""
    host, port = server.address
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    chunks = []
    with (
        socket.create_connection((host, port), timeout=5) as raw,
        context.wrap_socket(raw) as tls,
    ):
        tls.sendall(request)
        while chunk := tls.recv(4096):
            chunks.append(chunk)
    return b"".join(chunks).decode()


def test_a_whole_lease_runs_over_the_link(server: AgentApiServer, table: LeaseTable) -> None:
    client = _client(server)
    hello = _hello(client)
    assert hello.leases == []
    assert hello.lease_poll_s == 0.2
    assert client.call(Route.LEASE, LeaseRequest(free_slots=1), LeaseReply).grant is None
    table.offer(_offer())
    grant = client.call(Route.LEASE, LeaseRequest(free_slots=1), LeaseReply).grant
    assert grant is not None and grant.task_id == "t1"
    renew = RenewRequest(
        leases=[RenewItem(task_id="t1", token=grant.token, worker="running", events=["e1"])]
    )
    reply = client.call(Route.RENEW, renew, RenewReply)
    assert reply.leases["t1"].status is RenewStatus.OK
    result = ResultRequest(task_id="t1", token=grant.token, exit_code=0)
    assert client.call(Route.RESULT, result, Ack).ok is True
    push = PushRequest(task_id="t1", token=grant.token, status="pushed", commit="f00")
    client.call(Route.PUSH, push, Ack)
    assert table.phase("t1") is Phase.DONE
    kinds = []
    while (event := table.next_event("t1", 0)) is not None:
        kinds.append(event.kind)
    assert kinds == [EventKind.TAKEN, EventKind.LINES, EventKind.RESULT, EventKind.PUSH]


@pytest.mark.parametrize("key", ["", "Bearer", "ctra1_" + "0" * 64, "not-a-key"])
def test_a_request_without_a_valid_key_is_unauthorized_and_told_nothing(
    server: AgentApiServer, key: str
) -> None:
    with pytest.raises(AgentApiError) as exc:
        _hello(_client(server, key=key))
    assert (exc.value.code, exc.value.status, exc.value.detail) == (
        ErrorCode.UNAUTHORIZED,
        401,
        "",
    )


def test_an_unauthorized_request_to_an_unknown_path_is_still_just_unauthorized(
    server: AgentApiServer,
) -> None:
    answer = _raw(server, b"GET /secret HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
    assert answer.startswith("HTTP/1.1 401")
    assert answer.endswith('{"error":"unauthorized","detail":""}')


def test_a_key_speaks_only_for_its_own_agent(server: AgentApiServer) -> None:
    with pytest.raises(AgentApiError) as exc:
        _hello(_client(server, key=OTHER_KEY), agent="picasso")
    assert exc.value.code is ErrorCode.NOT_YOURS
    assert exc.value.status == 403


def test_an_unknown_route_is_not_found(server: AgentApiServer) -> None:
    client = _client(server)
    with pytest.raises(AgentApiError) as exc:
        client.call(Route.HELLO, Ack(), Ack)
    assert exc.value.code is ErrorCode.BAD_REQUEST, "an Ack is not a hello"

    answer = _raw(
        server,
        f"POST /v1/nothing HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n"
        "Content-Length: 2\r\n\r\n{}".encode(),
    )
    assert answer.startswith("HTTP/1.1 404")


def test_a_body_too_large_is_refused_before_it_is_read(server: AgentApiServer) -> None:
    answer = _raw(
        server,
        f"POST /v1/hello HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n"
        "Content-Length: 999999999\r\n\r\n".encode(),
    )
    assert answer.startswith("HTTP/1.1 400")


def test_a_stale_token_is_refused_over_the_link(server: AgentApiServer, table: LeaseTable) -> None:
    client = _client(server)
    _hello(client)
    table.offer(_offer())
    assert client.call(Route.LEASE, LeaseRequest(free_slots=1), LeaseReply).grant is not None
    stale = RenewRequest(leases=[RenewItem(task_id="t1", token="old", worker="running")])
    assert client.call(Route.RENEW, stale, RenewReply).leases["t1"].status is (
        RenewStatus.STALE_LEASE
    )
    with pytest.raises(AgentApiError) as exc:
        client.call(Route.RESULT, ResultRequest(task_id="t1", token="old", exit_code=0), Ack)
    assert (exc.value.code, exc.value.status) == (ErrorCode.STALE_LEASE, 409)


def test_new_work_waits_for_hello(server: AgentApiServer) -> None:
    with pytest.raises(AgentApiError) as exc:
        _client(server).call(Route.LEASE, LeaseRequest(free_slots=1), LeaseReply)
    assert exc.value.code is ErrorCode.UNSETTLED


def test_a_second_pin_and_the_openssl_spelling_are_accepted(server: AgentApiServer) -> None:
    real = _pin(TLS / "cert.pem")
    colons = ":".join(real[i : i + 2] for i in range(0, 64, 2)).upper()
    client = _client(server, pins=[_pin(TLS / "other-cert.pem"), colons])
    assert _hello(client).leases == []


@pytest.mark.parametrize("pin", ["", "ab" * 31, "zz" * 32, "sha1:" + "ab" * 20])
def test_a_malformed_pin_is_refused(pin: str) -> None:
    with pytest.raises(ValueError, match="fingerprint"):
        normalize_pin(pin)


def test_the_key_is_not_sent_to_a_server_that_is_not_pinned() -> None:
    """An impostor with another certificate completes the handshake and then reads
    what the client sends: nothing, because the pin is checked first."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(TLS / "other-cert.pem", TLS / "other-key.pem")
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    received: list[bytes] = []

    def serve() -> None:
        conn, _ = listener.accept()
        with context.wrap_socket(conn, server_side=True) as tls:
            tls.settimeout(2)
            try:
                while chunk := tls.recv(4096):
                    received.append(chunk)
            except (TimeoutError, ssl.SSLError, OSError):
                pass

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        client = AgentClient("127.0.0.1", port, pins=[_pin(TLS / "cert.pem")], key=KEY)
        with pytest.raises(PinMismatch, match="nothing was sent"):
            _hello(client)
    finally:
        thread.join(timeout=5)
        listener.close()
    assert b"".join(received) == b""


def test_keys_never_reach_the_log(
    server: AgentApiServer, table: LeaseTable, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    client = _client(server)
    _hello(client)
    with pytest.raises(AgentApiError):
        _hello(_client(server, key=OTHER_KEY), agent="picasso")
    with pytest.raises(AgentApiError):
        _hello(_client(server, key="ctra1_" + "a" * 64))
    assert KEY not in caplog.text
    assert OTHER_KEY not in caplog.text
    assert "unauthorized request" in caplog.text


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return int(probe.getsockname()[1])


def _queue_settings(tmp_path: Path, *, enabled: bool) -> Settings:
    data = _data(tmp_path)
    data["agent_api"] = (
        {
            "enabled": True,
            "listen": "127.0.0.1",
            "port": _free_port(),
            "cert_file": str(TLS / "cert.pem"),
            "key_file": str(TLS / "key.pem"),
        }
        if enabled
        else {}
    )
    if enabled:
        data["agents"] = [{"name": "picasso", "key_sha256": [key_digest(KEY)], "accounts": ["ag"]}]
    return Settings.model_validate(data)


def test_start_agent_api_does_nothing_when_it_is_off(tmp_path: Path) -> None:
    settings = _queue_settings(tmp_path, enabled=False)
    assert start_agent_api(settings, RealClock(), tmp_path, admit=lambda _a: None) is None


def test_start_agent_api_serves_the_agents_accounts(tmp_path: Path) -> None:
    settings = _queue_settings(tmp_path, enabled=True)
    started = start_agent_api(settings, RealClock(), tmp_path, admit=lambda _a: None)
    assert started is not None
    _table, api = started
    try:
        pools = [a.name for a in settings.accounts if a.name.startswith("ag.")]
        assert _hello(_client(api), account=pools[0]).leases == []
        with pytest.raises(AgentApiError) as exc:
            _hello(_client(api), account="native")
        assert exc.value.code is ErrorCode.NOT_YOURS
    finally:
        api.stop()


@pytest.mark.parametrize(
    "length",
    [
        pytest.param("\u00b2", id="superscript-two"),
        pytest.param("", id="empty"),
        pytest.param("-1", id="negative"),
        pytest.param("1e3", id="not-decimal"),
        pytest.param("\u0663", id="arabic-indic-three"),
    ],
)
def test_a_content_length_that_is_not_ascii_digits_is_refused(
    server: AgentApiServer, length: str
) -> None:
    answer = _raw(
        server,
        f"POST /v1/hello HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n"
        f"Content-Length: {length}\r\n\r\n".encode(),
    )
    assert answer.startswith("HTTP/1.1 400"), answer
    assert '"error":"bad_request"' in answer


def test_a_content_length_shorter_than_the_body_is_refused(server: AgentApiServer) -> None:
    body = b'{"agent": "picasso", "accounts": [], "slots": 1}'
    answer = _raw(
        server,
        f"POST /v1/hello HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n"
        "Content-Length: 10\r\n\r\n".encode()
        + body,
    )
    assert answer.startswith("HTTP/1.1 400")


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_every_method_but_post_checks_the_key_first(server: AgentApiServer, method: str) -> None:
    anonymous = _raw(server, f"{method} /v1/hello HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert anonymous.startswith("HTTP/1.1 401"), anonymous
    keyed = _raw(
        server,
        f"{method} /v1/hello HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n\r\n".encode(),
    )
    assert keyed.startswith("HTTP/1.1 404"), keyed


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(RuntimeError("a bug"), id="bug"),
        pytest.param(LeaseWriteError("disk full"), id="write"),
    ],
)
def test_a_supervisor_failure_is_internal_and_a_link_error_to_the_agent(
    server: AgentApiServer,
    table: LeaseTable,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    def boom(*_args: object) -> None:
        raise failure

    monkeypatch.setattr(table, "hello", boom)
    with pytest.raises(SupervisorFailed) as exc:
        _hello(_client(server))
    assert isinstance(exc.value, AgentLinkError), "the agent retries it"
    assert not isinstance(exc.value, AgentApiError)
    answer = _raw(
        server,
        f"POST /v1/hello HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n"
        "Content-Length: 50\r\n\r\n".encode()
        + b'{"agent": "picasso", "accounts": [], "slots": 1}  ',
    )
    assert answer.startswith("HTTP/1.1 500")
    assert '"error":"internal"' in answer


def test_a_failed_handshake_prints_no_traceback(
    server: AgentApiServer, capfd: pytest.CaptureFixture[str]
) -> None:
    host, port = server.address
    with socket.create_connection((host, port), timeout=5) as plain:
        plain.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        with contextlib.suppress(ConnectionResetError):
            plain.recv(4096)
    client = _client(server)
    _hello(client)  # the server goes on, and has finished with the plain connection
    assert "Traceback" not in capfd.readouterr().err


def test_a_content_length_too_long_to_be_a_size_is_refused(server: AgentApiServer) -> None:
    answer = _raw(
        server,
        f"POST /v1/hello HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\n"
        f"Content-Length: {'9' * 5000}\r\n\r\n".encode(),
    )
    assert answer.startswith("HTTP/1.1 400"), answer[:200]
    assert '"error":"bad_request"' in answer


def test_connections_past_the_cap_are_closed(
    server: AgentApiServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each connection holds a thread; past MAX_HANDLERS at once, one is closed
    unanswered, and a slot is free again once a connection ends."""
    assert server._server is not None
    monkeypatch.setattr(server._server, "_handlers", threading.BoundedSemaphore(1))
    host, port = server.address
    with socket.create_connection((host, port), timeout=5):
        time.sleep(0.2)  # the first connection's thread waits in its handshake
        with pytest.raises((ssl.SSLError, ConnectionError, OSError)):
            _raw(server, b"POST /v1/hello HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
    time.sleep(0.2)
    answer = _raw(server, b"POST /v1/hello HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
    assert answer.startswith("HTTP/1.1 401")


def test_stop_ends_a_waiting_long_poll(table: LeaseTable) -> None:
    agents = [AgentEntry(name="picasso", key_sha256=[key_digest(KEY)], accounts=["agy1"])]
    settings = _settings().model_copy(update={"lease_poll_s": 30.0})
    api = AgentApiServer(settings, agents, table)
    api.start(port=0)
    try:
        client = _client(api)
        _hello(client)
        got: list[object] = []
        poll = threading.Thread(
            target=lambda: got.append(
                client.call(Route.LEASE, LeaseRequest(free_slots=1), LeaseReply).grant
            )
        )
        poll.start()
        time.sleep(0.3)
    finally:
        started = time.monotonic()
        api.stop()
    poll.join(10)
    assert got == [None]
    assert time.monotonic() - started < 5


def test_a_renewal_is_answered_before_it_is_written(tmp_path: Path) -> None:
    """The renewal's write waits for the task's state lock; the agent's answer does not."""
    (tmp_path / "state").mkdir()
    agents = [AgentEntry(name="picasso", key_sha256=[key_digest(KEY)], accounts=["agy1"])]
    table = LeaseTable(
        _settings(), agents, {"agy1.3p": "picasso"}.get, RealClock(), queue_dir=tmp_path
    )
    api = AgentApiServer(_settings(), agents, table)
    api.start(port=0)
    held = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with state_write_lock(state_path_for(tmp_path, "t1")):
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold_lock)
    try:
        client = _client(api)
        _hello(client)
        table.offer(_offer())
        grant = client.call(Route.LEASE, LeaseRequest(free_slots=1), LeaseReply).grant
        assert grant is not None
        holder.start()
        assert held.wait(5)
        started = time.monotonic()
        reply = client.call(
            Route.RENEW,
            RenewRequest(leases=[RenewItem(task_id="t1", token=grant.token, worker="running")]),
            RenewReply,
        )
        assert reply.leases["t1"].status is RenewStatus.OK
        assert time.monotonic() - started < 2
    finally:
        release.set()
        holder.join(10)
        api.stop()
