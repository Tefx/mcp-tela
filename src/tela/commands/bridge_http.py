"""Single-attempt MCP HTTP transport. It never reconnects or replays a call."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import http.client
import socket
from ssl import SSLSocket
from threading import Lock
from typing import Literal

from tela.commands.http_client import gateway_http_url
from tela.core.bearer import is_bearer_token
from tela.core.bridge_protocol import bridge_http_headers, bridge_http_timeouts_valid
from tela.core.models import CredentialRole
from tela.shell.mcp_admission_contract import (
    MAX_WARMING_BODY_BYTES,
    is_warming_admission_body,
)
from tela.shell.result import Result


INVALID_TIMEOUT_MESSAGE = (
    "INVALID_TIMEOUT: connect_timeout_seconds and write_timeout_seconds must be finite > 0; "
    "response_timeout_seconds must be None or finite > 0"
)

_HttpPhase = Literal[
    "connect", "write", "response_headers", "response_body", "http_status"
]
_IO_ERRORS = (OSError, http.client.HTTPException, ValueError, OverflowError)


def _has_warming_body(response: http.client.HTTPResponse, content_type: str) -> bool:
    # The gateway emits a bounded, length-delimited JSON response. Reject
    # ambiguous framing and incomplete bodies, even if the received prefix
    # happens to parse as a complete JSON object.
    if (
        content_type.partition(";")[0].strip().lower() != "application/json"
        or response.getheader("Transfer-Encoding") is not None
    ):
        return False
    length = response.getheader("Content-Length", "") or ""
    if len(length) > 4 or not length.isascii() or not length.isdecimal():
        return False
    size = int(length)
    if not 0 < size <= MAX_WARMING_BODY_BYTES:
        return False
    body = response.read(size)
    return len(body) == size and is_warming_admission_body(body)


@dataclass(frozen=True)
class BridgeHttpError:
    """Facts for one HTTP attempt; no field authorizes resubmission by itself.

    ``authenticated_warming`` describes a pre-dispatch rejection on this exact
    transport exchange. The caller still needs the original M2 binding, renewed
    admission, handshake, recovery budget, and a live request before replay.
    """

    phase: _HttpPhase
    message: str
    request_sent: bool | None
    status_code: int | None = None
    authenticated_warming: bool = False
    cancelled: bool = False


class BridgeCancelHandle:
    """One-shot cancellation signal, safe to use from another thread."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._cancelled = False
        self._aborts: set[Callable[[], None]] = set()

    @property
    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            aborts = tuple(self._aborts)
            self._aborts.clear()
        for abort in aborts:
            abort()

    def _register_abort(self, abort: Callable[[], None]) -> None:
        with self._lock:
            if not self._cancelled:
                self._aborts.add(abort)
                return
        abort()

    def _clear_abort(self, abort: Callable[[], None]) -> None:
        with self._lock:
            self._aborts.discard(abort)


class _RequestCancelled(Exception):
    pass


@dataclass(frozen=True)
class BridgeHttpResponse:
    """MCP response preserved as received, including returned tool errors."""

    content_type: str
    body: bytes
    session_id: str | None


def _io_error(
    phase: _HttpPhase, exc: Exception, request_sent: bool | None
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    if isinstance(exc, TimeoutError) and phase in {"response_headers", "response_body"}:
        message = "MCP_REQUEST_TIMEOUT: response deadline expired"
    else:
        message = f"MCP_FORWARD_FAILED: {phase} failed"
    return Result(error=BridgeHttpError(phase, message, request_sent))


def post_mcp_http(
    *,
    mcp_url: str,
    bearer_token: str,
    payload: bytes,
    session_id: str | None,
    connect_timeout_seconds: float,
    write_timeout_seconds: float,
    response_timeout_seconds: float | None,
    credential_role: CredentialRole = CredentialRole.DATA,
    trusted_local_gateway: bool = False,
    cancel: BridgeCancelHandle | None = None,
    on_sse_payload: Callable[[bytes], None] | None = None,
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    """POST once to the selected data endpoint, without redirects or proxying.

    Plain HTTP is loopback-only. The local owner may vouch for the identified
    loopback peer; without such proof, only verified HTTPS can authenticate a
    warming response. A directly read response belongs to this POST, not to a
    later probe or a replacement session.
    """
    return _mcp_http(
        method="POST",
        mcp_url=mcp_url,
        bearer_token=bearer_token,
        payload=payload,
        session_id=session_id,
        connect_timeout_seconds=connect_timeout_seconds,
        write_timeout_seconds=write_timeout_seconds,
        response_timeout_seconds=response_timeout_seconds,
        credential_role=credential_role,
        trusted_local_gateway=trusted_local_gateway,
        cancel=cancel,
        on_sse_payload=on_sse_payload,
    )


def stream_mcp_sse_get(
    *,
    mcp_url: str,
    bearer_token: str,
    session_id: str | None,
    connect_timeout_seconds: float,
    write_timeout_seconds: float,
    response_timeout_seconds: float | None,
    on_sse_payload: Callable[[bytes], None],
    last_event_id: str | None = None,
    on_event_id: Callable[[str], None] | None = None,
    credential_role: CredentialRole = CredentialRole.DATA,
    cancel: BridgeCancelHandle | None = None,
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    """Open one independent GET SSE stream. Callbacks run on the reading thread.

    Report explicit event IDs at completed event boundaries, after any payload
    callback. A caller can supply a cursor for this attempt; EOF never reconnects.
    """
    return _mcp_http(
        method="GET",
        mcp_url=mcp_url,
        bearer_token=bearer_token,
        session_id=session_id,
        connect_timeout_seconds=connect_timeout_seconds,
        write_timeout_seconds=write_timeout_seconds,
        response_timeout_seconds=response_timeout_seconds,
        credential_role=credential_role,
        cancel=cancel,
        on_sse_payload=on_sse_payload,
        last_event_id=last_event_id,
        on_event_id=on_event_id,
    )


def _cancelled_error(
    phase: _HttpPhase, request_sent: bool | None
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    return Result(error=BridgeHttpError(
        phase, "MCP_REQUEST_CANCELLED: request aborted", request_sent, cancelled=True,
    ))


def _mcp_http(
    *,
    method: Literal["POST", "GET"],
    mcp_url: str,
    bearer_token: str,
    session_id: str | None,
    connect_timeout_seconds: float,
    write_timeout_seconds: float,
    response_timeout_seconds: float | None,
    credential_role: CredentialRole,
    cancel: BridgeCancelHandle | None,
    on_sse_payload: Callable[[bytes], None] | None,
    payload: bytes | None = None,
    trusted_local_gateway: bool = False,
    last_event_id: str | None = None,
    on_event_id: Callable[[str], None] | None = None,
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    if cancel is not None and cancel.is_cancelled:
        return _cancelled_error("connect", False)
    timeouts = [connect_timeout_seconds, write_timeout_seconds]
    if response_timeout_seconds is not None:
        timeouts.append(response_timeout_seconds)
    try:
        valid_timeouts = all(
            type(value) in (int, float) for value in timeouts
        ) and bridge_http_timeouts_valid(
            connect_timeout_seconds=connect_timeout_seconds,
            write_timeout_seconds=write_timeout_seconds,
            response_timeout_seconds=response_timeout_seconds,
        )
    except OverflowError:
        valid_timeouts = False
    if not valid_timeouts:
        return Result(error=BridgeHttpError("connect", INVALID_TIMEOUT_MESSAGE, False))

    parsed = gateway_http_url(mcp_url)
    if parsed is None or parsed.hostname is None or parsed.path != "/mcp":
        return Result(
            error=BridgeHttpError("connect", "INVALID_MCP_URL: expected /mcp", False)
        )
    if credential_role is not CredentialRole.DATA or not is_bearer_token(bearer_token):
        return Result(
            error=BridgeHttpError(
                "connect", "HTTP_CREDENTIAL_ROLE: data credential required", False
            )
        )
    headers: dict[str, str | bytes]
    if method == "POST":
        if not payload:
            return Result(
                error=BridgeHttpError("write", "MCP_FORWARD_FAILED: empty request", False)
            )
        headers = dict(bridge_http_headers(
            bearer_token=bearer_token,
            payload_length=len(payload),
            session_id=session_id,
        ))
    else:
        headers = {"Authorization": f"Bearer {bearer_token}", "Accept": "text/event-stream"}
        if session_id is not None:
            headers["mcp-session-id"] = session_id
        if last_event_id is not None:
            try:
                if any(char in last_event_id for char in "\0\r\n"):
                    raise ValueError
                headers["Last-Event-ID"] = last_event_id.encode("utf-8")
            except ValueError:
                return Result(error=BridgeHttpError(
                    "connect", "INVALID_LAST_EVENT_ID: expected a single SSE event ID", False
                ))

    tls = parsed.scheme == "https"
    connection_cls = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    connection = connection_cls(
        parsed.hostname, parsed.port, timeout=connect_timeout_seconds
    )
    phase: _HttpPhase = "connect"
    request_sent: bool | None = False
    response: http.client.HTTPResponse | None = None
    sock: socket.socket | None = None
    io_lock = Lock()

    def check_cancelled() -> None:
        if cancel is not None and cancel.is_cancelled:
            raise _RequestCancelled

    def close() -> None:
        with io_lock:
            if response is not None:
                with suppress(OSError):
                    response.close()
            with suppress(OSError):
                connection.close()

    def abort() -> None:
        # Keep the socket even when getresponse() transfers it to the response.
        # Shutdown wakes blocked I/O before close takes the lock; closing under
        # the lock avoids racing http.client state or triggering an implicit connect.
        if sock is not None:
            with suppress(OSError):
                if isinstance(sock, SSLSocket):
                    # SSLSocket.shutdown also clears TLS state, which the I/O
                    # thread may still be using. Shut down only the TCP socket.
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                else:
                    sock.shutdown(socket.SHUT_RDWR)
        close()

    try:
        check_cancelled()
        # http.client owns DNS/TCP/TLS establishment until connect returns.
        # A cancellation during that bounded attempt forbids sending any data.
        connection.connect()
        sock = connection.sock
        if cancel is not None:
            cancel._register_abort(abort)

        with io_lock:
            check_cancelled()
            phase = "write"
            if sock is not None:
                sock.settimeout(write_timeout_seconds)
            target = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
            connection.putrequest(method, target)
            for name, value in headers.items():
                connection.putheader(name, value)
            if method == "GET":
                request_sent = None
            connection.endheaders()
            if payload is not None:
                check_cancelled()
                request_sent = None
                connection.send(payload)
            request_sent = True

            phase = "response_headers"
            check_cancelled()
            if sock is not None:
                sock.settimeout(response_timeout_seconds)
            response = connection.getresponse()
            check_cancelled()

            phase = "response_body"
            content_type = response.getheader("Content-Type", "") or ""
            if not 200 <= response.status <= 299:
                warming = (
                    method == "POST"
                    and response.status == 503
                    and (tls or trusted_local_gateway)
                    and _has_warming_body(response, content_type)
                )
                check_cancelled()
                return Result(error=BridgeHttpError(
                    "http_status",
                    f"MCP_FORWARD_FAILED: http {response.status}",
                    True,
                    status_code=response.status,
                    authenticated_warming=warming,
                ))

            is_sse = content_type.partition(";")[0].strip().lower() == "text/event-stream"
            if method == "GET" and not is_sse:
                check_cancelled()
                return Result(error=BridgeHttpError(
                    phase, "MCP_FORWARD_FAILED: expected text/event-stream", True
                ))
            session_id = response.getheader("mcp-session-id")
            if not is_sse or on_sse_payload is None:
                body = response.read()
                check_cancelled()
                return Result(value=BridgeHttpResponse(content_type, body, session_id))

        def read_line() -> bytes:
            with io_lock:
                check_cancelled()
                line = response.readline()
                check_cancelled()
                return line

        _dispatch_sse(read_line, on_sse_payload, on_event_id, check_cancelled)
        check_cancelled()
        return Result(value=BridgeHttpResponse(content_type, b"", session_id))
    except _RequestCancelled:
        return _cancelled_error(phase, request_sent)
    except _IO_ERRORS as exc:
        if cancel is not None and cancel.is_cancelled:
            return _cancelled_error(phase, request_sent)
        return _io_error(phase, exc, request_sent)
    finally:
        if cancel is not None:
            cancel._clear_abort(abort)
        close()


def _dispatch_sse(
    read_line: Callable[[], bytes],
    on_payload: Callable[[bytes], None],
    on_event_id: Callable[[str], None] | None,
    check_cancelled: Callable[[], None],
) -> None:
    data: list[bytes] = []
    event_id: bytes | None = None
    first_line = True
    while line := read_line():
        if first_line:
            line = line.removeprefix(b"\xef\xbb\xbf")
            first_line = False
        if not line.endswith(b"\n"):
            break  # EOF does not dispatch an unterminated event.
        line = line[:-1].removesuffix(b"\r")
        if not line:
            if data:
                on_payload(b"\n".join(data))
                data.clear()
                check_cancelled()
            if event_id is not None and on_event_id is not None:
                on_event_id(event_id.decode("utf-8", errors="replace"))
                event_id = None
            continue
        field, _, value = line.partition(b":")
        value = value.removeprefix(b" ")
        if field == b"data":
            data.append(value)
        elif on_event_id is not None and field == b"id" and b"\0" not in value:
            event_id = value
