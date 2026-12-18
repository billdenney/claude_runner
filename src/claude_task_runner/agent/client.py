"""The agent's side of the lease protocol: HTTPS to a pinned supervisor (ADR-0048 §4).

The supervisor's certificate may be self-signed, so it is not checked against a CA:
it is **pinned** by the SHA-256 of its DER form (``getpeercert(binary_form=True)``).
The pin is checked once the TLS handshake is done and before any byte of the request
is written, so the agent's key never reaches a server it has not pinned. Two pins may
be held at once, for a certificate rotation.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import ssl
from collections.abc import Sequence
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from claude_task_runner.agent.protocol import (
    MAX_BODY_BYTES,
    ErrorCode,
    ErrorReply,
    Route,
    route_path,
)

_Reply = TypeVar("_Reply", bound=BaseModel)


class AgentLinkError(RuntimeError):
    """The supervisor could not be reached, or its answer could not be read."""


class SupervisorFailed(AgentLinkError):
    """The supervisor answered ``internal``: it failed, and did not refuse. A link
    error, so the request is retried."""


class PinMismatch(AgentLinkError):
    """The server's certificate is not one the agent has pinned. Nothing was sent."""


class AgentApiError(RuntimeError):
    """The supervisor refused the request: its error code and detail."""

    def __init__(self, code: ErrorCode, detail: str, status: int) -> None:
        super().__init__(f"{code.value} ({status}): {detail}" if detail else code.value)
        self.code = code
        self.detail = detail
        self.status = status


def normalize_pin(pin: str) -> str:
    """A SHA-256 fingerprint as lowercase hex, from either that form or ``openssl
    x509 -fingerprint -sha256``'s ``AB:CD:...``. Raises ``ValueError`` otherwise."""
    text = pin.strip().lower().removeprefix("sha256:").replace(":", "")
    if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
        raise ValueError(f"not a SHA-256 certificate fingerprint: {pin!r}")
    return text


def certificate_pin(der: bytes) -> str:
    """The pin of a DER certificate."""
    return hashlib.sha256(der).hexdigest()


class AgentClient:
    """Sends protocol requests to one supervisor, pinning its certificate each time."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        pins: Sequence[str],
        key: str,
        timeout_s: float = 60.0,
    ) -> None:
        if not 1 <= len(pins) <= 2:
            raise ValueError("an agent holds one or two certificate pins")
        self._host = host
        self._port = port
        self._pins = [normalize_pin(pin) for pin in pins]
        self._key = key
        self._timeout_s = timeout_s
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # The pin replaces the CA check and the name check: a self-signed certificate
        # has neither, and the pin is stricter than both.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        self._context = context

    def call(
        self,
        route: Route,
        request: BaseModel,
        reply_model: type[_Reply],
        *,
        timeout_s: float | None = None,
    ) -> _Reply:
        """Send ``request`` to ``route`` and read the answer as ``reply_model``.

        Raises :class:`PinMismatch` (nothing sent), :class:`AgentLinkError` (no answer,
        an unreadable one, or :class:`SupervisorFailed`) or :class:`AgentApiError` (a
        refusal).
        """
        body = request.model_dump_json().encode("utf-8")
        conn = http.client.HTTPSConnection(
            self._host,
            self._port,
            context=self._context,
            timeout=timeout_s if timeout_s is not None else self._timeout_s,
        )
        try:
            try:
                conn.connect()
            except OSError as exc:
                raise AgentLinkError(f"cannot reach {self._host}:{self._port}: {exc}") from exc
            self._check_pin(conn)
            try:
                conn.request(
                    "POST",
                    route_path(route),
                    body=body,
                    headers={
                        "Authorization": f"Bearer {self._key}",
                        "Content-Type": "application/json",
                    },
                )
                response = conn.getresponse()
                data = response.read(MAX_BODY_BYTES + 1)
            except (OSError, http.client.HTTPException) as exc:
                raise AgentLinkError(f"{route.value}: no answer: {exc}") from exc
        finally:
            conn.close()
        if len(data) > MAX_BODY_BYTES:
            raise AgentLinkError(f"{route.value}: the answer is larger than {MAX_BODY_BYTES} bytes")
        if response.status != 200:
            try:
                error = ErrorReply.model_validate_json(data)
            except ValidationError as exc:
                raise AgentLinkError(
                    f"{route.value}: HTTP {response.status} with an unreadable body"
                ) from exc
            if error.error is ErrorCode.INTERNAL:
                raise SupervisorFailed(f"{route.value}: the supervisor failed: {error.detail}")
            raise AgentApiError(error.error, error.detail, response.status)
        try:
            return reply_model.model_validate_json(data)
        except ValidationError as exc:
            raise AgentLinkError(f"{route.value}: the answer does not parse: {exc}") from exc

    def _check_pin(self, conn: http.client.HTTPSConnection) -> None:
        sock = conn.sock
        der = sock.getpeercert(binary_form=True) if isinstance(sock, ssl.SSLSocket) else None
        if not der:
            raise PinMismatch(f"{self._host}:{self._port} presented no certificate")
        seen = certificate_pin(der).encode("ascii")
        matched = False
        for pin in self._pins:
            matched |= hmac.compare_digest(seen, pin.encode("ascii"))
        if not matched:
            raise PinMismatch(
                f"{self._host}:{self._port} presented a certificate with SHA-256 "
                f"{seen.decode()}, which is not pinned; nothing was sent"
            )
