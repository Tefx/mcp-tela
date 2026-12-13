from __future__ import annotations

import http.client
import json
import socket
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event
from typing import Any, BinaryIO

import pytest

from tela.commands import bridge_http
from tela.core.models import CredentialRole


_REAL_HTTP_CONNECTION = http.client.HTTPConnection


class _FakeSock:
    def __init__(self) -> None:
        self.timeouts: list[float | None] = []

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int,
        body: bytes,
        reason: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.reason = reason
        self._body = body
        self._headers = headers or {}
        self.closed = False

    def read(self, size: int | None = None) -> bytes:
        return self._body[:size]

    def close(self) -> None:
        self.closed = True

    def getheader(self, name: str, default: str | None = None) -> str | None:
        for key, value in self._headers.items():
            if key.lower() == name.lower():
                return value
        return default


class _FakeConnection:
    response = _FakeResponse(status=204, body=b"")
    connect_exc: Exception | None = None
    endheaders_exc: Exception | None = None
    send_exc: Exception | None = None
    getresponse_exc: Exception | None = None
    instances: list[_FakeConnection] = []

    def __init__(self, host: str, port: int | None, timeout: float) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = _FakeSock()
        self.closed = False
        self.requests: list[tuple[str, str]] = []
        self.headers: dict[str, str] = {}
        self.body = b""
        type(self).instances.append(self)

    def connect(self) -> None:
        if self.connect_exc is not None:
            raise self.connect_exc

    def putrequest(self, method: str, target: str) -> None:
        self.requests.append((method, target))

    def putheader(self, name: str, value: str) -> None:
        self.headers[name] = value

    def endheaders(self) -> None:
        if self.endheaders_exc is not None:
            raise self.endheaders_exc

    def send(self, payload: bytes) -> None:
        if self.send_exc is not None:
            raise self.send_exc
        self.body += payload

    def getresponse(self) -> _FakeResponse:
        if self.getresponse_exc is not None:
            raise self.getresponse_exc
        return self.response

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_fake_connection(monkeypatch: pytest.MonkeyPatch) -> type[_FakeConnection]:
    _FakeConnection.response = _FakeResponse(status=204, body=b"")
    _FakeConnection.connect_exc = None
    _FakeConnection.endheaders_exc = None
    _FakeConnection.send_exc = None
    _FakeConnection.getresponse_exc = None
    _FakeConnection.instances = []
    monkeypatch.setattr(bridge_http.http.client, "HTTPConnection", _FakeConnection)
    return _FakeConnection


def _post(**overrides: Any) -> Any:
    args = {
        "mcp_url": "http://127.0.0.1/mcp?x=1",
        "bearer_token": "token",
        "payload": b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        "session_id": "session-in",
        "connect_timeout_seconds": 1.0,
        "write_timeout_seconds": 2.0,
        "response_timeout_seconds": None,
    }
    args.update(overrides)
    return bridge_http.post_mcp_http(**args)


def test_post_mcp_http_success_allows_empty_2xx_and_unbounded_response_timeout() -> (
    None
):
    _FakeConnection.response = _FakeResponse(
        status=204,
        body=b"",
        headers={"Content-Type": "application/json", "mcp-session-id": "session-out"},
    )

    result = _post()

    assert result.is_ok
    assert result.value == bridge_http.BridgeHttpResponse(
        content_type="application/json", body=b"", session_id="session-out"
    )
    connection = _FakeConnection.instances[0]
    assert connection.timeout == 1.0
    assert connection.sock.timeouts == [2.0, None]
    assert connection.requests == [("POST", "/mcp?x=1")]
    assert connection.headers["Authorization"] == "Bearer token"
    assert connection.headers["Content-Type"] == "application/json"
    assert connection.headers["Accept"] == "application/json, text/event-stream"
    assert connection.headers["Content-Length"] == "40"
    assert connection.headers["mcp-session-id"] == "session-in"
    assert connection.body == b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    assert connection.closed is True


def test_post_mcp_http_connect_failure_is_definitely_not_sent() -> None:
    _FakeConnection.connect_exc = ConnectionRefusedError("refused")

    result = _post()

    assert result.is_err
    assert result.error.phase == "connect"
    assert result.error.request_sent is False
    assert _FakeConnection.instances[0].closed is True


def test_post_mcp_http_header_write_failure_is_before_body_send() -> None:
    _FakeConnection.endheaders_exc = BrokenPipeError("headers failed")

    result = _post()

    assert result.is_err
    assert result.error.phase == "write"
    assert result.error.request_sent is False


def test_post_mcp_http_body_write_failure_is_unknown_partial_send() -> None:
    _FakeConnection.send_exc = BrokenPipeError("body failed")

    result = _post()
    assert result.is_err
    assert result.error.phase == "write"
    assert result.error.request_sent is None


def test_post_mcp_http_explicit_response_deadline_maps_to_request_timeout() -> None:
    _FakeConnection.getresponse_exc = socket.timeout("timed out")

    result = _post(response_timeout_seconds=3.0)
    assert result.is_err
    assert result.error.phase == "response_headers"
    assert result.error.request_sent is True
    assert result.error.message == "MCP_REQUEST_TIMEOUT: response deadline expired"
    assert _FakeConnection.instances[0].sock.timeouts == [2.0, 3.0]


def test_post_mcp_http_response_timeout_none_keeps_unbounded_response_wait() -> None:
    _FakeConnection.getresponse_exc = socket.timeout("unexpected socket timeout")

    result = _post(response_timeout_seconds=None)
    assert result.is_err
    assert result.error.phase == "response_headers"
    assert result.error.request_sent is True
    assert result.error.message == "MCP_REQUEST_TIMEOUT: response deadline expired"
    assert _FakeConnection.instances[0].sock.timeouts == [2.0, None]


def test_post_mcp_http_response_body_failure_reports_body_phase_after_send() -> None:
    class _FailingBodyResponse(_FakeResponse):
        def read(self, size: int | None = None) -> bytes:
            raise ConnectionResetError("body reset with private token")

    _FakeConnection.response = _FailingBodyResponse(status=200, body=b"")

    result = _post()
    assert result.is_err
    assert result.error.phase == "response_body"
    assert result.error.request_sent is True
    assert result.error.message == "MCP_FORWARD_FAILED: response_body failed"
    assert _FakeConnection.response.closed


@pytest.mark.parametrize(
    "overrides",
    [
        {"connect_timeout_seconds": 0.0},
        {"connect_timeout_seconds": -1.0},
        {"connect_timeout_seconds": float("inf")},
        {"write_timeout_seconds": False},
        {"response_timeout_seconds": "1"},
    ],
)
def test_post_mcp_http_invalid_timeout_inputs_return_error_before_network(
    overrides: dict[str, Any],
) -> None:
    result = _post(**overrides)
    assert result.is_err
    assert result.error.phase == "connect"
    assert result.error.request_sent is False
    assert result.error.message == bridge_http.INVALID_TIMEOUT_MESSAGE
    assert _FakeConnection.instances == []


@pytest.mark.parametrize("session_id", [None, "", "session-in"])
def test_post_mcp_http_404_never_proves_non_admission(
    session_id: str | None,
) -> None:
    _FakeConnection.response = _FakeResponse(
        status=404,
        body=b'{"error":{"message":"Session not found"}}',
        reason="Not Found",
    )

    result = _post(session_id=session_id)

    assert result.is_err
    assert result.error.phase == "http_status"
    assert result.error.request_sent is True
    assert result.error.status_code == 404
    assert result.error.authenticated_warming is False
    assert _FakeConnection.instances[0].headers.get("mcp-session-id") == session_id


@pytest.mark.parametrize("status", [400, 401, 403, 500, 503])
def test_post_mcp_http_other_statuses_do_not_prove_non_admission(status: int) -> None:
    _FakeConnection.response = _FakeResponse(status=status, body=b"error")

    result = _post()

    assert result.is_err
    assert result.error.request_sent is True
    assert result.error.status_code == status
    assert result.error.authenticated_warming is False


@pytest.mark.parametrize(
    ("trusted", "complete", "status", "valid", "expected"),
    [
        (True, True, 503, True, True),
        (False, True, 503, True, False),
        (True, False, 503, True, False),
        (True, True, 404, True, False),
        (True, True, 503, False, False),
    ],
)
def test_warming_requires_authenticated_complete_contract_for_this_attempt(
    trusted: bool,
    complete: bool,
    status: int,
    valid: bool,
    expected: bool,
) -> None:
    body = (
        json.dumps(
            {
                "error": "ADMISSION_REJECTED_WARMING: not ready",
                "code": "ADMISSION_REJECTED_WARMING",
                "transient": True,
                "retry": {
                    "authorized": True,
                    "basis": "gateway_signal",
                    "expectation": "bounded",
                },
                "gateway_state": "warming",
            }
        ).encode()
        if valid
        else b"warming"
    )
    _FakeConnection.response = _FakeResponse(
        status=status,
        body=body,
        reason="secret from server",
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(len(body) + (not complete)),
        },
    )

    result = _post(trusted_local_gateway=trusted)
    assert result.is_err
    assert result.error.phase == "http_status"
    assert result.error.request_sent is True
    assert result.error.status_code == status
    assert result.error.authenticated_warming is expected
    assert "secret" not in result.error.message
    assert len(_FakeConnection.instances) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"mcp_url": "http://127.0.0.1/status"},
        {"mcp_url": "http://example.test/mcp"},
        {"mcp_url": "https://user:secret@example.test/mcp"},
        {"credential_role": CredentialRole.OPERATOR},
    ],
)
def test_bridge_rejects_wrong_route_role_or_insecure_remote_before_network(
    overrides: dict,
) -> None:
    result = _post(**overrides)
    assert result.is_err
    assert result.error.request_sent is False
    assert "secret" not in result.error.message
    assert _FakeConnection.instances == []


def test_tool_business_error_is_returned_without_replay_or_rewrite() -> None:
    body = b'{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[]}}'
    _FakeConnection.response = _FakeResponse(status=200, body=body)
    result = _post()
    assert result.is_ok
    assert result.value.body == body
    assert len(_FakeConnection.instances) == 1


def _get(**overrides: Any) -> Any:
    args = {
        "mcp_url": "http://127.0.0.1/mcp?x=1",
        "bearer_token": "token",
        "session_id": "session-in",
        "connect_timeout_seconds": 1.0,
        "write_timeout_seconds": 2.0,
        "response_timeout_seconds": None,
        "on_sse_payload": lambda _: None,
    }
    args.update(overrides)
    return bridge_http.stream_mcp_sse_get(**args)


@pytest.mark.parametrize("request_http", [_post, _get])
def test_cancel_before_connect_does_not_open_connection(
    request_http: Callable[..., Any],
) -> None:
    cancel = bridge_http.BridgeCancelHandle()
    assert not cancel.is_cancelled
    cancel.cancel()
    cancel.cancel()

    assert cancel.is_cancelled
    assert request_http(cancel=cancel).error == bridge_http.BridgeHttpError(
        "connect", "MCP_REQUEST_CANCELLED: request aborted", False, cancelled=True
    )
    assert _FakeConnection.instances == []


def test_post_cancel_after_headers_does_not_send_body(monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = bridge_http.BridgeCancelHandle()
    headers_sent = Event()
    socket_aborted = Event()

    class AbortableSocket(_FakeSock):
        def shutdown(self, how: int) -> None:
            assert how == socket.SHUT_RDWR
            socket_aborted.set()

    class PausedConnection(_FakeConnection):
        def __init__(self, host: str, port: int | None, timeout: float) -> None:
            super().__init__(host, port, timeout)
            self.sock = AbortableSocket()

        def endheaders(self) -> None:
            super().endheaders()
            headers_sent.set()
            assert socket_aborted.wait(2)

    def abort_after_headers() -> None:
        assert headers_sent.wait(2)
        cancel.cancel()

    monkeypatch.setattr(bridge_http.http.client, "HTTPConnection", PausedConnection)
    with ThreadPoolExecutor(max_workers=1) as executor:
        aborter = executor.submit(abort_after_headers)
        result = _post(cancel=cancel)
        aborter.result(timeout=2)

    assert result.error == bridge_http.BridgeHttpError(
        "write", "MCP_REQUEST_CANCELLED: request aborted", False, cancelled=True
    )
    assert _FakeConnection.instances[0].body == b""
    assert _FakeConnection.instances[0].closed


def test_post_without_callback_preserves_sse_body() -> None:
    body = b"data: response\r\n\r\n"
    _FakeConnection.response = _FakeResponse(
        status=200, body=body, headers={"Content-Type": "text/event-stream"}
    )
    assert _post().value == bridge_http.BridgeHttpResponse("text/event-stream", body, None)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"mcp_url": "http://127.0.0.1/status"}, "INVALID_MCP_URL"),
        ({"mcp_url": "http://example.test/mcp"}, "INVALID_MCP_URL"),
        ({"mcp_url": "https://user:secret@example.test/mcp"}, "INVALID_MCP_URL"),
        ({"credential_role": CredentialRole.OPERATOR}, "HTTP_CREDENTIAL_ROLE"),
        ({"bearer_token": "token\r\nX-Test: secret"}, "HTTP_CREDENTIAL_ROLE"),
        ({"last_event_id": "cursor\r\nX-Test: secret"}, "INVALID_LAST_EVENT_ID"),
    ],
)
def test_get_rejects_invalid_requests_before_network(
    overrides: dict[str, Any], message: str
) -> None:
    result = _get(**overrides)
    assert result.error.phase == "connect"
    assert result.error.request_sent is False
    assert result.error.message.startswith(message + ":")
    assert "secret" not in result.error.message
    assert _FakeConnection.instances == []


def test_get_reports_http_status_without_redirect_or_warming() -> None:
    _FakeConnection.response = _FakeResponse(
        status=307, body=b"", headers={"Location": "https://example.test/mcp"}
    )
    result = _get()
    assert result.error == bridge_http.BridgeHttpError(
        "http_status", "MCP_FORWARD_FAILED: http 307", True, status_code=307
    )
    assert len(_FakeConnection.instances) == 1
    assert _FakeConnection.response.closed
    assert _FakeConnection.instances[0].closed


@pytest.fixture
def _real_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_http.http.client, "HTTPConnection", _REAL_HTTP_CONNECTION)


@pytest.mark.parametrize("status", [307, 308])
def test_post_redirect_is_sent_once_without_following(
    _real_http: None, status: int
) -> None:
    hits = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            hits.append((self.command, self.path))
            self.send_response(status if self.path == "/mcp" else 200)
            self.send_header("Location", "/location")
            self.end_headers()

        def do_GET(self):
            hits.append((self.command, self.path))
            self.send_error(405)

    with HTTPServer(("127.0.0.1", 0), Gateway) as gateway, ThreadPoolExecutor(1) as pool:
        server = pool.submit(gateway.serve_forever, 0.01)
        try:
            result = _post(
                mcp_url=f"http://127.0.0.1:{gateway.server_port}/mcp",
                payload=b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"effect"}}',
                response_timeout_seconds=2.0,
            )
        finally:
            gateway.shutdown()
            server.result()

    assert hits == [("POST", "/mcp")]
    assert result.error == bridge_http.BridgeHttpError(
        "http_status", f"MCP_FORWARD_FAILED: http {status}", True, status_code=status
    )


@contextmanager
def _loopback(exchange: Callable[[socket.socket], None]) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)

        def serve() -> None:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(5)
                exchange(connection)

        with ThreadPoolExecutor(max_workers=1) as executor:
            server = executor.submit(serve)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp?x=1"
            server.result(timeout=5)


def _read_request(connection: socket.socket, method: bytes) -> dict[bytes, bytes]:
    with connection.makefile("rb") as reader:
        assert reader.readline() == method + b" /mcp?x=1 HTTP/1.1\r\n"
        headers = _read_headers(reader)
        if method == b"POST":
            assert reader.read(int(headers[b"content-length"])) == (
                b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
            )
        return headers


def _read_headers(reader: BinaryIO) -> dict[bytes, bytes]:
    headers = {}
    for line in reader:
        if line == b"\r\n":
            return headers
        name, value = line.split(b":", 1)
        headers[name.lower()] = value.strip()
    raise AssertionError("request headers ended before their terminator")


def _chunk(connection: socket.socket, data: bytes) -> None:
    connection.sendall(f"{len(data):x}\r\n".encode() + data + b"\r\n")


def test_post_streams_chunked_sse_before_eof(_real_http: None) -> None:
    delivered = Event()
    payloads: list[bytes] = []

    def receive(payload: bytes) -> None:
        payloads.append(payload)
        delivered.set()

    def serve(connection: socket.socket) -> None:
        _read_request(connection, b"POST")
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: Text/Event-Stream; charset=utf-8\r\n"
            b"mcp-session-id: session-out\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        _chunk(connection, b": comment\r\nda")
        _chunk(connection, b"ta: first\r\ndata:  second \r\n\r")
        _chunk(connection, b"\n")
        assert delivered.wait(2), "POST must deliver a complete event before EOF"
        _chunk(connection, b"data: next\n\ndata: unfinished\n")
        _chunk(connection, b"")

    with _loopback(serve) as url:
        result = _post(mcp_url=url, on_sse_payload=receive, response_timeout_seconds=4)

    assert result.value == bridge_http.BridgeHttpResponse(
        "Text/Event-Stream; charset=utf-8", b"", "session-out"
    )
    assert payloads == [b"first\n second ", b"next"]


def test_get_sse_sends_cursor_and_delivers_events(_real_http: None) -> None:
    payloads: list[bytes] = []
    event_ids: list[str] = []

    def serve(connection: socket.socket) -> None:
        headers = _read_request(connection, b"GET")
        assert headers[b"authorization"] == b"Bearer token"
        assert headers[b"accept"] == b"text/event-stream"
        assert headers[b"mcp-session-id"] == b"session-in"
        assert headers[b"last-event-id"] == "cursor-☃".encode()
        body = b"id: next\ndata: message\n\nid: ignored\x00\n\nid:\n\n"
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

    with _loopback(serve) as url:
        result = _get(
            mcp_url=url,
            last_event_id="cursor-☃",
            on_sse_payload=payloads.append,
            on_event_id=event_ids.append,
            response_timeout_seconds=4,
        )

    assert result.value == bridge_http.BridgeHttpResponse("text/event-stream", b"", None)
    assert payloads == [b"message"]
    assert event_ids == ["next", ""]


@pytest.mark.parametrize(
    ("method", "wait_for_body", "will_close"),
    [(b"POST", False, False), (b"POST", True, True), (b"GET", True, False)],
)
def test_cancel_unblocks_socket_without_waiting_for_peer_eof(
    _real_http: None,
    monkeypatch: pytest.MonkeyPatch,
    method: bytes,
    wait_for_body: bool,
    will_close: bool,
) -> None:
    cancel = bridge_http.BridgeCancelHandle()
    delivered = Event()
    reading = Event()
    finished = Event()

    class ObservedResponse(http.client.HTTPResponse):
        def begin(self) -> None:
            if not wait_for_body:
                reading.set()
            super().begin()

        def readline(self, limit: int = -1) -> bytes:
            if delivered.is_set():
                reading.set()
            return super().readline(limit)

    class ObservedConnection(_REAL_HTTP_CONNECTION):
        response_class = ObservedResponse

    monkeypatch.setattr(bridge_http.http.client, "HTTPConnection", ObservedConnection)

    def serve(connection: socket.socket) -> None:
        _read_request(connection, method)
        if wait_for_body:
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                + (b"Connection: close\r\n" if will_close else b"")
                + b"Content-Length: 1000\r\n\r\ndata: first\n\n"
            )
        assert reading.wait(2), "client must enter the blocking read"
        with ThreadPoolExecutor(max_workers=1) as executor:
            aborter = executor.submit(cancel.cancel)
            assert finished.wait(2), "cancel must interrupt the read before its timeout"
            aborter.result(timeout=2)
        assert connection.recv(1) == b""

    with _loopback(serve) as url:
        request_http = _post if method == b"POST" else _get
        result = request_http(
            mcp_url=url,
            cancel=cancel,
            on_sse_payload=lambda _: delivered.set(),
            response_timeout_seconds=4,
        )
        finished.set()

    assert result.error == bridge_http.BridgeHttpError(
        "response_body" if wait_for_body else "response_headers",
        "MCP_REQUEST_CANCELLED: request aborted",
        True,
        cancelled=True,
    )
