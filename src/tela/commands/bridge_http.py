"""Single-attempt MCP HTTP transport. It never reconnects or replays a call."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import errno
import http.client
import json
import selectors
import socket
import ssl
import subprocess
import sys
from threading import Event, Lock, Thread
from time import monotonic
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

ADMISSION_TIMEOUT_MESSAGE = "MCP_REQUEST_TIMEOUT: admission deadline expired"
CANCELLED_MESSAGE = "MCP_REQUEST_CANCELLED: request aborted"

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
    transport exchange. The stdio bridge uses it only to repeat initialize;
    it never replays business requests.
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


_Address = tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes]
_Candidate = tuple[socket.AddressFamily, socket.SocketKind, int, str, _Address]


def _resolve(
    host: str,
    port: int,
    remaining: Callable[[], float],
    cancel: BridgeCancelHandle | None,
) -> list[_Candidate]:
    # Numeric endpoints (including loopback HTTP) don't need a resolver process.
    try:
        return socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST
        )
    except socket.gaierror:
        pass

    # The OS resolver can block inside getaddrinfo with no cancellation API.
    # Isolate only that call: kill and reap on expiry, never abandon a thread.
    remaining()
    with subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import json, socket, sys; "
            "print(json.dumps(socket.getaddrinfo(sys.argv[1], int(sys.argv[2]), "
            "type=socket.SOCK_STREAM)))",
            host,
            str(port),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as resolver:

        def abort() -> None:
            with suppress(OSError):
                resolver.kill()

        if cancel is not None:
            cancel._register_abort(abort)
        try:
            output, _ = resolver.communicate(timeout=remaining())
            remaining()
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError from exc
        finally:
            if cancel is not None:
                cancel._clear_abort(abort)
            if resolver.returncode is None:
                abort()
        if resolver.returncode != 0:
            raise OSError("Address resolution failed")
        # JSON arrays round-trip the address tuples needed by socket.connect_ex.
        return [
            (family, kind, proto, name, tuple(address))
            for family, kind, proto, name, address in json.loads(output)
        ]


def _connect_socket(
    host: str,
    port: int,
    context: ssl.SSLContext | None,
    expires_at: float,
    cancel: BridgeCancelHandle | None,
) -> socket.socket:
    def remaining() -> float:
        if cancel is not None and cancel.is_cancelled:
            raise _RequestCancelled
        seconds = expires_at - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    remaining()
    candidates = _resolve(host, port, remaining, cancel)
    wake, signal = socket.socketpair()
    with wake, signal, selectors.DefaultSelector() as selector:
        signal.setblocking(False)
        selector.register(wake, selectors.EVENT_READ)

        def abort() -> None:
            with suppress(OSError):
                signal.send(b"\x00")

        def wait(sock: socket.socket, events: int) -> None:
            selector.register(sock, events)
            try:
                while not selector.select(remaining()):
                    pass
                remaining()  # A wake or an expired budget beats socket readiness.
            finally:
                selector.unregister(sock)

        if cancel is not None:
            cancel._register_abort(abort)
        try:
            failure: OSError = OSError("No TCP address candidates")
            for family, kind, proto, _, address in candidates:
                remaining()
                try:
                    sock = socket.socket(family, kind, proto)
                except OSError as exc:
                    failure = exc
                    continue
                try:
                    sock.setblocking(False)
                    error = sock.connect_ex(address)
                    if error in {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EINTR}:
                        wait(sock, selectors.EVENT_WRITE)
                        error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if error:
                        raise OSError(error, "TCP connection failed")
                except OSError as exc:
                    sock.close()
                    remaining()
                    failure = exc
                    continue
                except BaseException:
                    sock.close()
                    raise
                break
            else:
                raise failure

            try:
                remaining()
                if context is not None:
                    tls = context.wrap_socket(
                        sock, server_hostname=host, do_handshake_on_connect=False
                    )
                    sock = tls
                    while True:
                        remaining()
                        try:
                            tls.do_handshake()
                        except ssl.SSLWantReadError:
                            wait(tls, selectors.EVENT_READ)
                        except ssl.SSLWantWriteError:
                            wait(tls, selectors.EVENT_WRITE)
                        else:
                            break
                remaining()
                return sock
            except BaseException:
                sock.close()
                raise
        finally:
            if cancel is not None:
                cancel._clear_abort(abort)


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
    deadline: float | None = None,
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    """POST once to the selected data endpoint, without redirects or proxying.

    Plain HTTP is loopback-only. The local owner may vouch for the identified
    loopback peer; without such proof, only verified HTTPS can authenticate a
    warming response. A directly read response belongs to this POST, not to a
    later probe or a replacement session. An absolute monotonic deadline, if
    supplied, bounds this exchange from connection setup through response body.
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
        deadline=deadline,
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


def delete_mcp_session(
    *,
    mcp_url: str,
    bearer_token: str,
    session_id: str,
    protocol_version: str | None,
    timeout_seconds: float,
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    """Attempt session teardown once, without waiting for a response body."""
    return _mcp_http(
        method="DELETE",
        mcp_url=mcp_url,
        bearer_token=bearer_token,
        session_id=session_id,
        protocol_version=protocol_version,
        connect_timeout_seconds=timeout_seconds,
        write_timeout_seconds=timeout_seconds,
        response_timeout_seconds=timeout_seconds,
        credential_role=CredentialRole.DATA,
        cancel=None,
        on_sse_payload=None,
        deadline=monotonic() + timeout_seconds,
    )


def _cancelled_error(
    phase: _HttpPhase, request_sent: bool | None
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    return Result(
        error=BridgeHttpError(
            phase,
            CANCELLED_MESSAGE,
            request_sent,
            cancelled=True,
        )
    )


def _mcp_http(
    *,
    method: Literal["POST", "GET", "DELETE"],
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
    protocol_version: str | None = None,
    deadline: float | None = None,
) -> Result[BridgeHttpResponse, BridgeHttpError]:
    if cancel is not None and cancel.is_cancelled:
        return _cancelled_error("connect", False)
    if deadline is not None and monotonic() >= deadline:
        return Result(
            error=BridgeHttpError("connect", ADMISSION_TIMEOUT_MESSAGE, False)
        )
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
                error=BridgeHttpError(
                    "write", "MCP_FORWARD_FAILED: empty request", False
                )
            )
        headers = dict(
            bridge_http_headers(
                bearer_token=bearer_token,
                payload_length=len(payload),
                session_id=session_id,
            )
        )
    elif method == "GET":
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "text/event-stream",
        }
        if session_id is not None:
            headers["mcp-session-id"] = session_id
        if last_event_id is not None:
            try:
                if any(char in last_event_id for char in "\0\r\n"):
                    raise ValueError
                headers["Last-Event-ID"] = last_event_id.encode("utf-8")
            except ValueError:
                return Result(
                    error=BridgeHttpError(
                        "connect",
                        "INVALID_LAST_EVENT_ID: expected a single SSE event ID",
                        False,
                    )
                )
    else:
        if session_id is None:
            raise ValueError("Session teardown requires a session ID")
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Mcp-Session-Id": session_id,
        }
        if protocol_version is not None:
            headers["MCP-Protocol-Version"] = protocol_version

    tls = parsed.scheme == "https"
    connection: http.client.HTTPConnection | None = None
    phase: _HttpPhase = "connect"
    request_sent: bool | None = False
    response: http.client.HTTPResponse | None = None
    sock: socket.socket | None = None
    timer: tuple[Thread, Event] | None = None

    def remaining_budget() -> float | None:
        if deadline is None:
            return None
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def phase_timeout(timeout: float | None) -> float | None:
        remaining = remaining_budget()
        if remaining is None:
            return timeout
        return remaining if timeout is None else min(timeout, remaining)

    def check_interrupted() -> None:
        if cancel is not None and cancel.is_cancelled:
            raise _RequestCancelled
        remaining_budget()

    def abort() -> None:
        # Keep the socket even when getresponse() transfers it to the response.
        # Only the I/O owner closes it. Shutdown wakes blocked I/O without
        # clearing TLS state or causing http.client to reconnect implicitly.
        if sock is not None:
            with suppress(OSError):
                if isinstance(sock, ssl.SSLSocket):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                else:
                    sock.shutdown(socket.SHUT_RDWR)

    def abort_at_deadline(done: Event, expires_at: float) -> None:
        # Native socket timeouts bound individual I/O operations, not a peer
        # that keeps sending bytes. Interrupt that socket at the absolute deadline.
        if not done.wait(max(0.0, expires_at - monotonic())):
            abort()

    try:
        check_interrupted()
        now = monotonic()
        connect_expires = now + connect_timeout_seconds
        if deadline is not None:
            connect_expires = min(connect_expires, deadline)
        connect_timeout = connect_expires - now
        context = ssl.create_default_context() if tls else None
        if context is not None:
            context.set_alpn_protocols(["http/1.1"])
            if context.post_handshake_auth is not None:
                context.post_handshake_auth = True
            connection = http.client.HTTPSConnection(
                parsed.hostname, parsed.port, timeout=connect_timeout, context=context
            )
        else:
            connection = http.client.HTTPConnection(
                parsed.hostname, parsed.port, timeout=connect_timeout
            )
        sock = _connect_socket(
            connection.host, connection.port, context, connect_expires, cancel
        )
        connection.sock = sock
        if cancel is not None:
            cancel._register_abort(abort)
        if deadline is not None:
            done = Event()
            watcher = Thread(target=abort_at_deadline, args=(done, deadline))
            watcher.start()
            timer = watcher, done

        check_interrupted()
        phase = "write"
        target = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        connection.putrequest(method, target)
        for name, value in headers.items():
            connection.putheader(name, value)
        sock.settimeout(phase_timeout(write_timeout_seconds))
        check_interrupted()
        if method != "POST":
            request_sent = None
        connection.endheaders()
        if payload is not None:
            if deadline is not None:
                sock.settimeout(phase_timeout(write_timeout_seconds))
            check_interrupted()
            request_sent = None
            connection.send(payload)
        request_sent = True

        phase = "response_headers"
        check_interrupted()
        sock.settimeout(phase_timeout(response_timeout_seconds))
        response = connection.getresponse()
        check_interrupted()

        if method == "DELETE" and 200 <= response.status <= 299:
            return Result(value=BridgeHttpResponse("", b"", None))

        phase = "response_body"
        if deadline is not None:
            # getresponse() can transfer the socket to the response.
            sock.settimeout(phase_timeout(response_timeout_seconds))
        content_type = response.getheader("Content-Type", "") or ""
        if not 200 <= response.status <= 299:
            warming = (
                method == "POST"
                and response.status == 503
                and (tls or trusted_local_gateway)
                and _has_warming_body(response, content_type)
            )
            check_interrupted()
            return Result(
                error=BridgeHttpError(
                    "http_status",
                    f"MCP_FORWARD_FAILED: http {response.status}",
                    True,
                    status_code=response.status,
                    authenticated_warming=warming,
                )
            )

        is_sse = content_type.partition(";")[0].strip().lower() == "text/event-stream"
        if method == "GET" and not is_sse:
            check_interrupted()
            return Result(
                error=BridgeHttpError(
                    phase, "MCP_FORWARD_FAILED: expected text/event-stream", True
                )
            )
        session_id = response.getheader("mcp-session-id")
        if not is_sse or on_sse_payload is None:
            body = response.read()
            check_interrupted()
            return Result(value=BridgeHttpResponse(content_type, body, session_id))

        _dispatch_sse(response.readline, on_sse_payload, on_event_id, check_interrupted)
        check_interrupted()
        return Result(value=BridgeHttpResponse(content_type, b"", session_id))
    except _RequestCancelled:
        return _cancelled_error(phase, request_sent)
    except _IO_ERRORS as exc:
        if cancel is not None and cancel.is_cancelled:
            return _cancelled_error(phase, request_sent)
        if deadline is not None and monotonic() >= deadline:
            return Result(
                error=BridgeHttpError(phase, ADMISSION_TIMEOUT_MESSAGE, request_sent)
            )
        return _io_error(phase, exc, request_sent)
    finally:
        if cancel is not None:
            cancel._clear_abort(abort)
        if timer is not None:
            watcher, done = timer
            done.set()
            watcher.join()
        if response is not None:
            with suppress(OSError):
                response.close()
        if connection is not None:
            with suppress(OSError):
                connection.close()


def _dispatch_sse(
    read_line: Callable[[], bytes],
    on_payload: Callable[[bytes], None],
    on_event_id: Callable[[str], None] | None,
    check_cancelled: Callable[[], None],
) -> None:
    data: list[bytes] = []
    event_id: bytes | None = None
    first_line = True
    while True:
        check_cancelled()
        line = read_line()
        check_cancelled()
        if not line:
            break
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
