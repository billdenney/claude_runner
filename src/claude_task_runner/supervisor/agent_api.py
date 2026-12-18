"""The supervisor's HTTPS listener for agents (ADR-0048 section 4).

Built on the standard library: a :class:`http.server.ThreadingHTTPServer` whose
listening socket is wrapped by :mod:`ssl`. Each connection's TLS handshake runs in
its own handler thread with a timeout, so a client that stalls in the handshake
holds one thread, not the accept loop.

Every request is authenticated first: a request whose ``Authorization: Bearer`` key
does not match an ``[[agents]]`` digest gets ``401`` and ``{"error":
"unauthorized"}``, whatever its path, so an unauthenticated client learns nothing
about the routes. Then the route (``POST /v1/<name>``), the body (JSON of at most
:data:`agent.protocol.MAX_BODY_BYTES`, parsed by the protocol's strict models), and
the lease table decide the answer. Keys are never logged.

At most :data:`MAX_HANDLERS` connections are served at once; a connection past that is
closed unanswered, with a WARNING, and the agent's client retries it. The renewals a
request leaves to write are written after its reply (:meth:`LeaseTable.flush`).
"""

from __future__ import annotations

import logging
import ssl
import sys
import threading
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from claude_task_runner.agent.keys import key_matches
from claude_task_runner.agent.protocol import (
    API_VERSION,
    MAX_BODY_BYTES,
    Ack,
    ErrorCode,
    ErrorReply,
    HelloRequest,
    LeaseReply,
    LeaseRequest,
    PushRequest,
    ReleaseRequest,
    RenewRequest,
    RestartReply,
    RestartRequest,
    ResultRequest,
    Route,
)
from claude_task_runner.clock import Clock
from claude_task_runner.config.schema import AgentApiSettings, AgentEntry, Settings
from claude_task_runner.runner.account_dispatch import _DISPATCHABLE_STATES
from claude_task_runner.supervisor import account_pause
from claude_task_runner.supervisor.leases import (
    LeaseError,
    LeaseFileError,
    LeaseTable,
    LeaseWriteError,
)
from claude_task_runner.supervisor.states import SupervisorSnapshot

logger = logging.getLogger(__name__)

HANDSHAKE_TIMEOUT_S = 15.0
"""How long a client has to finish the TLS handshake."""

READ_TIMEOUT_S = 30.0
"""How long a client has to send a request on an open connection."""

MAX_HANDLERS = 64
"""The most connections served at once. Each agent holds one long poll per free slot
and a request or two besides."""


RouteWork = Callable[[str, Any], BaseModel]
"""A route's work: the authenticated agent and the parsed request to the answer."""


class AgentApiServer:
    """The listener: :meth:`start` binds and serves on a thread, :meth:`stop` ends it."""

    def __init__(
        self, settings: AgentApiSettings, agents: Sequence[AgentEntry], table: LeaseTable
    ) -> None:
        self._settings = settings
        self._agents = list(agents)
        self._table = table
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._routes: dict[str, tuple[type[BaseModel], RouteWork]] = {
            Route.HELLO: (HelloRequest, self._on_hello),
            Route.LEASE: (LeaseRequest, self._on_lease),
            Route.RENEW: (RenewRequest, table.renew),
            Route.RESTART: (RestartRequest, self._on_restart),
            Route.RELEASE: (ReleaseRequest, self._acked(table.release)),
            Route.RESULT: (ResultRequest, self._acked(table.result)),
            Route.PUSH: (PushRequest, self._acked(table.push)),
        }

    def _on_hello(self, agent: str, request: HelloRequest) -> BaseModel:
        if request.agent != agent:
            raise LeaseError(
                ErrorCode.NOT_YOURS, f"the key is agent {agent!r}'s, not {request.agent!r}'s"
            )
        return self._table.hello(agent, request)

    def _on_lease(self, agent: str, _request: LeaseRequest) -> BaseModel:
        return LeaseReply(grant=self._table.take(agent, self._settings.lease_poll_s))

    def _on_restart(self, agent: str, request: RestartRequest) -> BaseModel:
        return RestartReply(grant=self._table.restart(agent, request))

    @staticmethod
    def _acked(call: Callable[[str, Any], None]) -> RouteWork:
        def run(agent: str, request: Any) -> BaseModel:
            call(agent, request)
            return Ack()

        return run

    @property
    def address(self) -> tuple[str, int]:
        """The bound address and port (the port the system chose when ``port`` was 0)."""
        if self._server is None:
            raise RuntimeError("the agent API is not started")
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self, *, port: int | None = None) -> None:
        """Bind ``[agent_api]`` listen and port (``port`` overrides it; 0 for any) and
        serve on a daemon thread."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self._settings.cert_file, self._settings.key_file)
        handler = _make_handler(self._authenticate, self._routes, self._table.flush)
        bind = (self._settings.listen, self._settings.port if port is None else port)
        server = _Server(bind, handler, bind_and_activate=False)
        server.daemon_threads = True
        try:
            server.allow_reuse_address = True
            server.server_bind()
            server.server_activate()
            server.socket = context.wrap_socket(
                server.socket, server_side=True, do_handshake_on_connect=False
            )
        except BaseException:
            server.server_close()
            raise
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, name="agent-api", kwargs={"poll_interval": 0.1}
        )
        self._thread.daemon = True
        self._thread.start()
        logger.info("agent API listening on %s:%d", *self.address)

    def stop(self) -> None:
        """Stop serving. The long polls waiting for work end at once, with no grant."""
        if self._server is None:
            return
        self._table.close()
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None

    def _authenticate(self, header: str | None) -> str | None:
        """The agent whose key ``header`` carries, or ``None``."""
        if header is None or not header.startswith("Bearer "):
            return None
        key = header.removeprefix("Bearer ").strip()
        for agent in self._agents:
            if key_matches(key, agent.key_sha256):
                return agent.name
        return None


class _Server(ThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._handlers = threading.BoundedSemaphore(MAX_HANDLERS)

    def process_request(self, request: Any, client_address: Any) -> None:
        """Serve the connection on a thread of its own, unless :data:`MAX_HANDLERS` are
        busy: then close it."""
        if not self._handlers.acquire(blocking=False):
            logger.warning(
                "agent API: %d connections are being served; closed the one from %s",
                MAX_HANDLERS,
                client_address,
            )
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._handlers.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._handlers.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that fails the handshake or drops the connection is logged in a
        line (:meth:`Handler.setup` names it), not with socketserver's traceback; any
        other error is a bug and keeps its traceback."""
        exc = sys.exc_info()[1]
        if isinstance(exc, OSError):
            logger.debug("agent API: connection from %s failed: %s", client_address, exc)
            return
        logger.exception("agent API: request from %s failed", client_address)


def _make_handler(
    authenticate: Callable[[str | None], str | None],
    routes: dict[str, tuple[type[BaseModel], RouteWork]],
    after_reply: Callable[[], None],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "claude-task-runner"

        def version_string(self) -> str:
            return self.server_version

        def setup(self) -> None:
            conn = self.request
            assert isinstance(conn, ssl.SSLSocket)
            conn.settimeout(HANDSHAKE_TIMEOUT_S)
            try:
                conn.do_handshake()
            except (OSError, ssl.SSLError) as exc:
                logger.info("agent API: TLS handshake with %s failed: %s", self.client_address, exc)
                conn.close()
                # The server's handle_error ends the connection without a traceback.
                raise
            conn.settimeout(READ_TIMEOUT_S)
            super().setup()

        def handle(self) -> None:
            try:
                super().handle()
            except (TimeoutError, ssl.SSLError, ConnectionError) as exc:
                # A client that went away or stalled: its thread ends, the server goes on.
                logger.info("agent API: connection from %s ended: %s", self.client_address, exc)

        def do_POST(self) -> None:
            agent = authenticate(self.headers.get("Authorization"))
            if agent is None:
                logger.warning("agent API: unauthorized request from %s", self.client_address[0])
                self._error(ErrorCode.UNAUTHORIZED, "")
                return
            prefix = f"/{API_VERSION}/"
            name = self.path.removeprefix(prefix) if self.path.startswith(prefix) else ""
            route = routes.get(name)
            if route is None:
                self._error(ErrorCode.NOT_FOUND, f"no route {self.path}")
                return
            model, run = route
            length = self.headers.get("Content-Length")
            if (
                length is None
                or not (length.isascii() and length.isdecimal())
                # int() refuses a string of over 4300 digits; none so long is a size.
                or len(length) > len(str(MAX_BODY_BYTES))
                or int(length) > MAX_BODY_BYTES
            ):
                self._error(
                    ErrorCode.BAD_REQUEST,
                    f"a body of at most {MAX_BODY_BYTES} bytes with a Content-Length",
                )
                return
            try:
                request = model.model_validate_json(self.rfile.read(int(length)))
            except ValidationError as exc:
                self._error(ErrorCode.BAD_REQUEST, _short(exc))
                return
            try:
                reply = run(agent, request)
            except LeaseError as exc:
                self._error(exc.code, exc.detail)
                return
            except LeaseWriteError as exc:
                logger.error("agent API: %s from agent %s failed: %s", name, agent, exc)
                self._error(ErrorCode.INTERNAL, "the lease could not be recorded")
                return
            except Exception:
                logger.exception("agent API: %s from agent %s failed", name, agent)
                self._error(ErrorCode.INTERNAL, "internal error")
                return
            self._send(200, reply)
            self.wfile.flush()
            after_reply()

        def _not_post(self) -> None:
            if authenticate(self.headers.get("Authorization")) is None:
                self._error(ErrorCode.UNAUTHORIZED, "")
                return
            self._error(ErrorCode.NOT_FOUND, "every route is POST")

        def __getattr__(self, name: str) -> Callable[[], None]:
            # BaseHTTPRequestHandler runs do_<METHOD>, and answers 501 for a method with
            # none, before any check of the key. Every method but POST goes through the
            # key first, as an unknown path does.
            if name.startswith("do_"):
                return self._not_post
            raise AttributeError(name)

        def _error(self, code: ErrorCode, detail: str) -> None:
            self._send(code.http_status, ErrorReply(error=code, detail=detail))

        def _send(self, status: int, reply: BaseModel) -> None:
            body = reply.model_dump_json().encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            # One request a connection: the agent's client opens one for each.
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("agent API %s: " + format, self.client_address[0], *args)

    return Handler


def _short(exc: ValidationError) -> str:
    """The first errors of a refused body, without echoing the values sent."""
    parts = [
        f"{'.'.join(str(p) for p in err['loc']) or 'body'}: {err['msg']}"
        for err in exc.errors()[:3]
    ]
    return "; ".join(parts)


def admission(
    queue_dir: Path, snapshot: Callable[[], SupervisorSnapshot]
) -> Callable[[str], str | None]:
    """The ``admit`` of a :class:`LeaseTable`: whether an account may restart a worker
    now (ADR-0048 section 7). It may unless the operator has paused it or its state in
    the supervisor's latest ``snapshot`` is not one that dispatches (throttled, say). The
    restart keeps the attempt's slot, so the account's capacity is not asked."""

    def admit(account: str) -> str | None:
        try:
            if account in account_pause.paused_names(queue_dir):
                return f"account {account} is paused"
        except OSError as exc:
            return f"the account pause markers cannot be read ({exc})"
        state = snapshot().accounts.get(account)
        if state is None:
            return f"account {account} has no state yet"
        if state.state not in _DISPATCHABLE_STATES:
            return f"account {account} is {state.state.value}"
        return None

    return admit


def start_agent_api(
    settings: Settings,
    clock: Clock,
    queue_dir: Path,
    *,
    admit: Callable[[str], str | None],
) -> tuple[LeaseTable, AgentApiServer] | None:
    """Load the leases on record and start the listener, when ``[agent_api]`` is on.

    ``None`` when it is off. The table answers which agent serves an account from the
    ``[[agents]]`` entries; ``admit`` is as :class:`supervisor.leases.LeaseTable` takes it.
    A lease record that cannot be read (:class:`supervisor.leases.LeaseFileError`)
    starts nothing, with an ERROR, and answers ``None``: the accounts agents serve take
    no work, and the reapers leave that record's task alone
    (:func:`supervisor.leases.lease_is_live`), until the operator has settled it.
    """
    api = settings.agent_api
    if not api.enabled:
        return None

    def account_agent(account: str) -> str | None:
        entry = settings.agent_of(account)
        return None if entry is None else entry.name

    table = LeaseTable(api, settings.agents, account_agent, clock, queue_dir=queue_dir, admit=admit)
    try:
        loaded = table.load()
    except LeaseFileError as exc:
        logger.error("the agent API is not started: %s", exc)
        return None
    if loaded:
        logger.info("reloaded %d lease(s): %s", len(loaded), ", ".join(loaded))
    server = AgentApiServer(api, settings.agents, table)
    server.start()
    return table, server
