"""Own the stdio side of a data-plane MCP session and its HTTP workers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
import io
from queue import Empty, SimpleQueue
import signal
import sys
from threading import Event, Thread
import time
from types import FrameType
from typing import BinaryIO, Literal
from uuid import uuid4

from mcp.types import InitializeResult
from pydantic import ValidationError

from tela.commands.bridge_http import (
    ADMISSION_TIMEOUT_MESSAGE,
    CANCELLED_MESSAGE,
    BridgeCancelHandle,
    BridgeHttpError,
    BridgeHttpResponse,
    delete_mcp_session,
    post_mcp_http,
    stream_mcp_sse_get,
)
from tela.commands.connect_transport import (
    BridgeMessage,
    InterruptibleStdin,
    RequestId,
    read_framed_message,
    request_id,
    rpc_error,
    rpc_object,
    write_framed_message,
)
from tela.commands.http_client import gateway_http_url
from tela.core.bearer import is_bearer_token
from tela.core.classification import (
    AttachmentDisplayState,
    ClientAttachment,
    Recoverability,
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeState,
)
from tela.shell.adr008_registry_events import append_runtime_event, upsert_attachment
from tela.shell.result import Result

HTTP_TIMEOUT_SECONDS = 10.0
ADMISSION_WAIT_SECONDS = 45.0
ADMISSION_POLL_SECONDS = 0.25
HEARTBEAT_INTERVAL_SECONDS = 30.0
HEARTBEAT_LEASE_SECONDS = 90.0
SESSION_DELETE_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True)
class BridgeEndpoint:
    """A resolved data endpoint. Only the local launcher/discovery owner may vouch for HTTP."""

    mcp_url: str
    bearer_token: str = field(repr=False)
    trusted_local_gateway: bool = False


RecoverEndpoint = Callable[[], Result[BridgeEndpoint, str]]
RuntimeObserver = Callable[[RuntimeEventKind], None]


class _Phase(Enum):
    INITIALIZING = auto()
    AWAITING_INITIALIZED = auto()
    ACKNOWLEDGING = auto()
    ACTIVE = auto()


@dataclass(eq=False)
class _Session:
    endpoint: BridgeEndpoint
    framed: bool
    phase: _Phase = _Phase.INITIALIZING
    session_id: str | None = None
    protocol_version: str | None = None
    listing_pending: bool = False
    deferred: list[BridgeMessage] = field(default_factory=list)


@dataclass(eq=False)
class _Attempt:
    session: _Session
    kind: Literal[
        "initialize", "initialized", "post", "get", "tools/list", "tools/call"
    ]
    frame: BridgeMessage | None = None
    identity: RequestId | None = None
    progress: RequestId | None = None
    cancel: BridgeCancelHandle = field(default_factory=BridgeCancelHandle)
    response: bytes | None = None


@dataclass(frozen=True)
class _Delivery:
    attempt: _Attempt
    payload: bytes


@dataclass(frozen=True)
class _Finished:
    attempt: _Attempt
    result: Result[BridgeHttpResponse, BridgeHttpError]


@dataclass(frozen=True)
class _InputClosed:
    error: str | None = None


_Event = BridgeMessage | _Delivery | _Finished | _InputClosed


def _diagnostic(message: str) -> None:
    try:
        print(f"tela connect: {message}", file=sys.stderr, flush=True)
    except OSError:
        pass


def _delete_session(session: _Session) -> None:
    if session.session_id is None:
        return
    # DELETE is best effort; e.g. a stateless server may refuse it. Its
    # separate cleanup budget also bounds establishment before close joins it.
    result = delete_mcp_session(
        mcp_url=session.endpoint.mcp_url,
        bearer_token=session.endpoint.bearer_token,
        session_id=session.session_id,
        protocol_version=session.protocol_version,
        timeout_seconds=SESSION_DELETE_TIMEOUT_SECONDS,
    )
    if result.error is not None and result.error.status_code not in {404, 405}:
        _diagnostic("MCP session teardown could not be confirmed")


class _Bridge:
    """Serialize session transitions and stdout; workers never mutate session state."""

    def __init__(
        self,
        endpoint: BridgeEndpoint,
        stdout: BinaryIO,
        should_stop: Callable[[], bool],
        recover_endpoint: RecoverEndpoint | None,
        max_recovery_attempts: int,
        observe: RuntimeObserver | None,
        *,
        exit_on_session_loss: bool = False,
    ) -> None:
        self.endpoint = endpoint
        self.stdout = stdout
        self.should_stop = should_stop
        self.recover_endpoint = recover_endpoint
        self.max_recovery_attempts = max_recovery_attempts
        self.observe = observe
        self.exit_on_session_loss = exit_on_session_loss
        self.recovery_attempts = 0
        self.needs_recovery = False
        self.events: SimpleQueue[_Event] = SimpleQueue()
        self.stop = Event()
        self.session: _Session | None = None
        self.workers: dict[_Attempt, Thread] = {}
        self.pending: dict[RequestId, _Attempt] = {}
        self.teardown: Thread | None = None

    def read(self, stdin: BinaryIO) -> None:
        try:
            try:
                fd = stdin.fileno()
            except io.UnsupportedOperation:
                self._read_frames(stdin)
            else:
                with io.BufferedReader(InterruptibleStdin(fd, self.stop)) as pipe:
                    self._read_frames(pipe)
        except (OSError, ValueError):
            if not self.stop.is_set():
                self.events.put(
                    _InputClosed(
                        "MCP_FORWARD_FAILED: invalid or unreadable stdio frame"
                    )
                )

    def _read_frames(self, stdin: BinaryIO) -> None:
        while not self.stop.is_set():
            frame = read_framed_message(stdin)
            if frame is None:
                self.events.put(_InputClosed())
                return
            self.events.put(frame)

    def _execute(self, attempt: _Attempt, session_id: str | None) -> None:
        endpoint = attempt.session.endpoint

        def receive(payload: bytes) -> None:
            self.events.put(_Delivery(attempt, payload))

        frame = attempt.frame
        if frame is None:
            result = stream_mcp_sse_get(
                mcp_url=endpoint.mcp_url,
                bearer_token=endpoint.bearer_token,
                session_id=session_id,
                connect_timeout_seconds=HTTP_TIMEOUT_SECONDS,
                write_timeout_seconds=HTTP_TIMEOUT_SECONDS,
                response_timeout_seconds=None,
                cancel=attempt.cancel,
                on_sse_payload=receive,
            )
        else:
            overall_deadline = (
                time.monotonic() + ADMISSION_WAIT_SECONDS
                if attempt.kind == "initialize"
                else None
            )
            while True:
                if self.stop.is_set() or attempt.cancel.is_cancelled:
                    result = Result(
                        error=BridgeHttpError(
                            "connect", CANCELLED_MESSAGE, False, cancelled=True
                        )
                    )
                    break
                timeout = HTTP_TIMEOUT_SECONDS
                attempt_deadline = None
                if overall_deadline is not None:
                    now = time.monotonic()
                    remaining = overall_deadline - now
                    if remaining <= 0:
                        result = Result(
                            error=BridgeHttpError(
                                "connect", ADMISSION_TIMEOUT_MESSAGE, False
                            )
                        )
                        break
                    attempt_deadline = min(overall_deadline, now + HTTP_TIMEOUT_SECONDS)
                    timeout = min(timeout, remaining)
                elif attempt.kind == "initialized":
                    # The host sends ACK separately. Its budget excludes host idle time.
                    attempt_deadline = time.monotonic() + HTTP_TIMEOUT_SECONDS
                result = post_mcp_http(
                    mcp_url=endpoint.mcp_url,
                    bearer_token=endpoint.bearer_token,
                    session_id=session_id,
                    payload=frame.payload,
                    connect_timeout_seconds=timeout,
                    write_timeout_seconds=timeout,
                    response_timeout_seconds=timeout
                    if attempt_deadline is not None
                    else None,
                    trusted_local_gateway=endpoint.trusted_local_gateway,
                    cancel=attempt.cancel,
                    on_sse_payload=receive,
                    deadline=attempt_deadline,
                )
                error = result.error
                # Only bootstrap can wait here: this exact initialize was
                # rejected before dispatch, and no tool binding is involved.
                if (
                    overall_deadline is None
                    or error is None
                    or not error.authenticated_warming
                ):
                    break
                remaining = overall_deadline - time.monotonic()
                if remaining > 0 and not attempt.cancel.is_cancelled:
                    self.stop.wait(min(ADMISSION_POLL_SECONDS, remaining))
        self.events.put(_Finished(attempt, result))

    def _launch(self, attempt: _Attempt) -> None:
        if attempt.identity is not None:
            self.pending[attempt.identity] = attempt
        worker = Thread(
            target=self._execute, args=(attempt, attempt.session.session_id)
        )
        self.workers[attempt] = worker
        worker.start()

    def _record(self, kind: RuntimeEventKind) -> None:
        if self.observe is not None:
            self.observe(kind)

    def _send(self, payload: bytes, *, framed: bool) -> None:
        write_framed_message(
            self.stdout, payload, framed=framed, should_stop=self.should_stop
        )

    def _reject(
        self, frame: BridgeMessage, identity: RequestId | None, code: str, text: str
    ) -> None:
        if identity is not None:
            self._send(
                rpc_error(identity, code, text), framed=frame.is_content_length_framed
            )

    def _initialize(self, frame: BridgeMessage, identity: RequestId) -> None:
        if self.session is not None:
            self._reject(
                frame, identity, "MCP_SESSION_ACTIVE", "An MCP session already exists"
            )
            return
        if self.teardown is not None:
            self.teardown.join()
            self.teardown = None
        if self.needs_recovery:
            if self.recovery_attempts >= self.max_recovery_attempts:
                self._record(RuntimeEventKind.RECOVERY_FAILED)
                self._reject(
                    frame,
                    identity,
                    "BRIDGE_RECOVERY_EXHAUSTED",
                    "Session recovery budget exhausted",
                )
                return
            self.recovery_attempts += 1
            self._record(RuntimeEventKind.RECOVERY_PROBE)
            if self.recover_endpoint is not None:
                recovered = self.recover_endpoint()
                if recovered.value is None or not _valid_endpoint(recovered.value):
                    self._record(RuntimeEventKind.RECOVERY_FAILED)
                    self._reject(
                        frame,
                        identity,
                        "MCP_RECOVERY_FAILED",
                        "Cannot resolve the data endpoint",
                    )
                    return
                self.endpoint = recovered.value
        session = _Session(self.endpoint, frame.is_content_length_framed)
        self.session = session
        self._launch(_Attempt(session, "initialize", frame, identity))

    def input(self, frame: BridgeMessage) -> None:
        message = rpc_object(frame.payload)
        if message is None:
            self._send(
                rpc_error(None, "MCP_INVALID_FRAME", "Expected a JSON-RPC object"),
                framed=frame.is_content_length_framed,
            )
            return
        method = message.get("method")
        identity = request_id(message.get("id"))
        if method == "initialize":
            if identity is not None and identity not in self.pending:
                self._initialize(frame, identity)
            return
        session = self.session
        if session is None:
            self._reject(
                frame,
                identity,
                "MCP_SESSION_REQUIRED",
                "Initialize a fresh MCP session",
            )
            return
        params = message.get("params")
        if (
            method == "notifications/cancelled"
            and identity is None
            and isinstance(params, dict)
        ):
            cancelled_id = request_id(params.get("requestId"))
            target = (
                self.pending.get(cancelled_id) if cancelled_id is not None else None
            )
            if (
                cancelled_id is not None
                and target is not None
                and target.kind in {"post", "tools/list", "tools/call"}
                and target.session is session
            ):
                del self.pending[cancelled_id]
                target.cancel.cancel()
                if target.kind == "tools/list":
                    # The gateway may have updated discovery before cancellation.
                    self._end_epoch()
                    return
                self._launch(_Attempt(session, "post", frame))
                return
            if session.phase is not _Phase.ACKNOWLEDGING:
                return
        if session.phase is _Phase.ACKNOWLEDGING:
            session.deferred.append(frame)
            return
        if (
            session.phase is _Phase.AWAITING_INITIALIZED
            and method == "notifications/initialized"
            and identity is None
        ):
            session.phase = _Phase.ACKNOWLEDGING
            self._launch(_Attempt(session, "initialized", frame))
            return
        if session.phase is not _Phase.ACTIVE:
            self._reject(
                frame,
                identity,
                "MCP_HANDSHAKE_REQUIRED",
                "Complete MCP initialization first",
            )
            return
        if method == "notifications/initialized" or (
            "id" in message and identity is None
        ):
            return
        if isinstance(method, str) and identity is not None:
            if identity in self.pending:
                return  # An error with this ID would settle the original request.
            meta = params.get("_meta") if isinstance(params, dict) else None
            progress = (
                request_id(meta.get("progressToken"))
                if isinstance(meta, dict)
                else None
            )
            attempt = _Attempt(session, "post", frame, identity, progress)
            if method in ("tools/list", "tools/call"):
                # The gateway rebinds each page before stdout delivery, but the
                # host replaces its catalog only after the last page. Between
                # pages allow continuation or restart, never a by-name call.
                if (method == "tools/call" and session.listing_pending) or any(
                    pending.kind == "tools/list"
                    or (method == "tools/list" and pending.kind == "tools/call")
                    for pending in self.pending.values()
                ):
                    self._reject(
                        frame,
                        identity,
                        "MCP_NOT_DISPATCHED",
                        "Tool discovery overlaps another request",
                    )
                    return
                attempt.kind = "tools/list" if method == "tools/list" else "tools/call"
            self._launch(attempt)
        else:
            # Includes responses to server-initiated requests. Their IDs are
            # in the opposite JSON-RPC namespace from client request IDs.
            self._launch(_Attempt(session, "post", frame))

    def delivery(self, delivery: _Delivery) -> None:
        attempt, payload = delivery.attempt, delivery.payload
        session = attempt.session
        if self.session is not session or attempt.cancel.is_cancelled:
            return
        message = rpc_object(payload)
        if message is None:
            return
        method = message.get("method")
        framed = (
            session.framed
            if attempt.frame is None
            else attempt.frame.is_content_length_framed
        )
        if method is None:
            identity = request_id(message.get("id"))
            if (
                identity is None
                or type(identity) is not type(attempt.identity)
                or self.pending.get(identity) is not attempt
                or attempt.response is not None
                or ("result" in message) == ("error" in message)
            ):
                return
            attempt.response = payload
            if attempt.kind == "initialize":
                return  # The HTTP completion also carries the assigned session ID.
            del self.pending[identity]
            if attempt.kind == "tools/list":
                result = message.get("result")
                if isinstance(result, dict):
                    session.listing_pending = result.get("nextCursor") is not None
                else:
                    # Preserve the original response, but retire any partial bindings.
                    self._end_epoch(final_response=BridgeMessage(payload, framed))
                    return
        elif session.phase is not _Phase.ACTIVE or not isinstance(method, str):
            return
        elif method == "notifications/progress":
            params = message.get("params")
            progress = (
                request_id(params.get("progressToken"))
                if isinstance(params, dict)
                else None
            )
            # The originating POST is the only request proof. A token on the
            # independent GET stream does not identify an originating request.
            if (
                attempt.identity is None
                or self.pending.get(attempt.identity) is not attempt
                or progress is None
                or type(progress) is not type(attempt.progress)
                or progress != attempt.progress
            ):
                return
        self._send(payload, framed=framed)

    def _finish_initialize(
        self,
        attempt: _Attempt,
        response: BridgeHttpResponse | None,
        error: BridgeHttpError | None,
    ) -> str | None:
        session = attempt.session
        frame = attempt.frame
        if frame is None:
            raise RuntimeError("initialize attempt without a frame")
        payload = attempt.response
        message = rpc_object(payload) if payload is not None else None
        session_id = response.session_id if response is not None else None
        detail = error.message if error is not None else "Invalid initialize response"
        if session_id is not None and (
            not session_id or not all("!" <= ch <= "~" for ch in session_id)
        ):
            detail = "Invalid MCP session ID"
        else:
            session.session_id = session_id
            if response is not None and payload is not None and message is not None:
                if "error" in message:
                    self._send(payload, framed=frame.is_content_length_framed)
                    return "MCP_ADMISSION_REJECTED: data-plane initialization failed"
                try:
                    initialization = InitializeResult.model_validate(
                        message.get("result"), strict=True
                    )
                except ValidationError:
                    pass
                else:
                    version = initialization.protocolVersion
                    if (
                        isinstance(version, str)
                        and version.isascii()
                        and version.isprintable()
                    ):
                        session.protocol_version = version
                        session.phase = _Phase.AWAITING_INITIALIZED
                        self._send(payload, framed=frame.is_content_length_framed)
                        return None
        self._reject(frame, attempt.identity, "MCP_ADMISSION_REJECTED", detail)
        return "MCP_ADMISSION_REJECTED: data-plane initialization failed"

    def finished(self, event: _Finished) -> str | None:
        attempt = event.attempt
        self.workers.pop(attempt).join()
        session = attempt.session
        if self.session is not session or attempt.cancel.is_cancelled:
            return None
        response, error = event.result.value, event.result.error
        if response is not None and response.body:
            self.delivery(_Delivery(attempt, response.body))
            if self.session is not session:
                return None  # The discovery reply already settled this epoch.
        if (
            attempt.identity is not None
            and self.pending.get(attempt.identity) is attempt
        ):
            del self.pending[attempt.identity]
        if attempt.kind == "initialize":
            failure = self._finish_initialize(attempt, response, error)
            if failure is not None and self.needs_recovery:
                self._record(RuntimeEventKind.RECOVERY_FAILED)
            return failure
        if attempt.kind == "initialized":
            if error is not None or response is None or response.body:
                if self.needs_recovery:
                    self._record(RuntimeEventKind.RECOVERY_FAILED)
                failure = "MCP_ADMISSION_REJECTED: initialized notification failed"
                return f"{failure}: {error.message}" if error is not None else failure
            session.phase = _Phase.ACTIVE
            self._record(RuntimeEventKind.HEARTBEAT)
            if self.needs_recovery:
                self._record(RuntimeEventKind.RECOVERY_SUCCEEDED)
            self.needs_recovery = False
            self.recovery_attempts = 0
            self._launch(_Attempt(session, "get"))
            queued, session.deferred = session.deferred, []
            for frame in queued:
                self.input(frame)
            return None
        # GET SSE is optional. Other disconnects may have lost catalog notifications.
        if attempt.kind == "get" and error is not None and error.status_code == 405:
            return None
        if attempt.response is None and attempt.frame is not None:
            if error is None:
                code, text = "MCP_RESPONSE_INTERRUPTED", "No matching MCP response"
            elif error.request_sent is False or error.authenticated_warming:
                code, text = "MCP_NOT_DISPATCHED", error.message
            else:
                code, text = "MCP_RESPONSE_INTERRUPTED", error.message
            self._reject(attempt.frame, attempt.identity, code, text)
            if error is not None and attempt.identity is None:
                _diagnostic(f"notification delivery failed: {text}")
        if (
            attempt.kind == "get"
            or (attempt.kind == "tools/list" and attempt.response is None)
            or (
                error is not None
                and (
                    error.phase != "http_status"
                    or error.status_code in {401, 403, 404}
                    or error.authenticated_warming
                )
            )
        ):
            # A lost notification stream, unknown catalog binding, or fatal
            # POST invalidates the epoch. No business request is replayed.
            self._end_epoch(error)
        return None

    def _retire_session(self) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        for attempt in self.workers:
            if attempt.session is session:
                attempt.cancel.cancel()
        if session.session_id is not None:
            self.teardown = Thread(target=_delete_session, args=(session,))
            self.teardown.start()

    def _end_epoch(
        self,
        error: BridgeHttpError | None = None,
        *,
        final_response: BridgeMessage | None = None,
    ) -> None:
        session = self.session
        if session is None:
            return
        exiting = self.exit_on_session_loss and session.phase is _Phase.ACTIVE
        if exiting and final_response is not None:
            self._send(
                final_response.payload, framed=final_response.is_content_length_framed
            )
        self._retire_session()
        self.needs_recovery = not exiting and (
            error is None or error.status_code not in {401, 403}
        )
        _diagnostic(
            "MCP session ended; closing stdio"
            if exiting
            else "MCP session ended; a fresh initialize is required"
        )
        for attempt in self.pending.values():
            if attempt.frame is not None:
                self._reject(
                    attempt.frame,
                    attempt.identity,
                    "MCP_RESPONSE_INTERRUPTED",
                    "MCP session ended before the response",
                )
        self.pending.clear()
        if exiting:
            self.stop.set()
        elif final_response is not None:
            # Preserve the default mode's wire order.
            self._send(
                final_response.payload, framed=final_response.is_content_length_framed
            )

    def close(self) -> None:
        self.stop.set()
        self._retire_session()
        # Each HTTP worker settles its deadline timer before it returns.
        for worker in self.workers.values():
            worker.join()
        if self.teardown is not None:
            self.teardown.join()


def _valid_endpoint(endpoint: BridgeEndpoint) -> bool:
    parsed = gateway_http_url(endpoint.mcp_url)
    return (
        parsed is not None
        and parsed.path == "/mcp"
        and is_bearer_token(endpoint.bearer_token)
    )


def forward_stdio_http(
    *,
    endpoint: BridgeEndpoint,
    stdin_buffer: BinaryIO,
    stdout_buffer: BinaryIO,
    should_stop: Callable[[], bool],
    max_recovery_attempts: int = 3,
    recover_endpoint: RecoverEndpoint | None = None,
    observe: RuntimeObserver | None = None,
    exit_on_session_loss: bool = False,
) -> Result[None, str]:
    """Run one stdio connection, with explicit session boundaries on transport loss."""
    if not _valid_endpoint(endpoint):
        return Result(
            error="MCP_ENDPOINT_INVALID: expected a data Bearer and an HTTPS or loopback MCP URL"
        )
    if max_recovery_attempts < 0:
        return Result(error="INVALID_MAX_RECOVERY_ATTEMPTS: must be >= 0")
    bridge = _Bridge(
        endpoint,
        stdout_buffer,
        should_stop,
        recover_endpoint,
        max_recovery_attempts,
        observe,
        exit_on_session_loss=exit_on_session_loss,
    )
    reader = Thread(target=bridge.read, args=(stdin_buffer,))
    reader.start()
    try:
        next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL_SECONDS
        while not should_stop():
            if (
                observe is not None
                and bridge.session is not None
                and bridge.session.phase is _Phase.ACTIVE
                and time.monotonic() >= next_heartbeat
            ):
                observe(RuntimeEventKind.HEARTBEAT)
                next_heartbeat = time.monotonic() + HEARTBEAT_INTERVAL_SECONDS
            try:
                event = bridge.events.get(timeout=0.05)
            except Empty:
                continue
            if isinstance(event, _InputClosed):
                return Result(error=event.error)
            if isinstance(event, BridgeMessage):
                bridge.input(event)
            elif isinstance(event, _Delivery):
                bridge.delivery(event)
            elif (error := bridge.finished(event)) is not None:
                return Result(error=error)
            if bridge.stop.is_set():
                # The triggering event is settled; don't consume another frame.
                return Result()
        return Result(error="ATTACH_INTERRUPTED: bridge shutdown requested")
    except InterruptedError:
        return Result(error="ATTACH_INTERRUPTED: bridge shutdown requested")
    except (OSError, ValueError):
        return Result(error="BRIDGE_WRITE_FAILED: upstream transport closed")
    finally:
        bridge.close()
        reader.join()


def run_bridge(
    *,
    endpoint: BridgeEndpoint,
    max_recovery_attempts: int = 3,
    recover_endpoint: RecoverEndpoint | None = None,
    client_id: str | None = None,
    client_kind: str = "unknown",
    exit_on_session_loss: bool = False,
) -> Result[None, str]:
    """Run the bridge and record one local attachment across session epochs."""
    identity = client_id if client_id is not None else f"client_{uuid4().hex}"

    def timestamp() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")

    connected_at = timestamp()
    stopping = False

    def handle_stop(_signum: int, _frame: FrameType | None) -> None:
        # Signal handlers must not take Event or queue locks on the main thread.
        nonlocal stopping
        stopping = True

    def record(kind: RuntimeEventKind) -> None:
        details: dict[str, object] = {}
        if kind is RuntimeEventKind.HEARTBEAT:
            attachment(
                RuntimeState.ACTIVE,
                AttachmentDisplayState.HEALTHY,
                Recoverability.RECOVERABLE,
            )
            details["lease_seconds"] = HEARTBEAT_LEASE_SECONDS
        append_runtime_event(
            RuntimeEvent(
                kind=kind,
                client_id=identity,
                client_kind=client_kind,
                timestamp=timestamp(),
                details=details,
            )
        )

    def attachment(
        state: RuntimeState,
        display: AttachmentDisplayState,
        recoverability: Recoverability,
    ) -> None:
        upsert_attachment(
            ClientAttachment(
                client_id=identity,
                client_kind=client_kind,
                connected_at=connected_at,
                last_heartbeat=timestamp(),
                runtime_state=state,
                display_state=display,
                recoverability=recoverability,
            )
        )

    previous_int = signal.signal(signal.SIGINT, handle_stop)
    previous_term = signal.signal(signal.SIGTERM, handle_stop)
    try:
        record(RuntimeEventKind.CLIENT_ATTACHMENT_STARTED)
        attachment(
            RuntimeState.INITIALIZING,
            AttachmentDisplayState.STARTED,
            Recoverability.RECOVERABLE,
        )
        return forward_stdio_http(
            endpoint=endpoint,
            max_recovery_attempts=max_recovery_attempts,
            recover_endpoint=recover_endpoint,
            stdin_buffer=sys.stdin.buffer,
            stdout_buffer=sys.stdout.buffer,
            should_stop=lambda: stopping,
            observe=record,
            exit_on_session_loss=exit_on_session_loss,
        )
    finally:
        try:
            record(RuntimeEventKind.HOST_TRANSPORT_CLOSED)
            attachment(
                RuntimeState.EXITED,
                AttachmentDisplayState.EXITED,
                Recoverability.NOT_RECOVERABLE,
            )
            record(RuntimeEventKind.CLIENT_PROVIDER_EXIT)
        finally:
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGTERM, previous_term)
