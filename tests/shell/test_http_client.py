"""Control-plane retry, client credential boundaries, and HTTP settlement."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from email.message import Message
import errno
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from tela.commands import bridge_http, http_client
from tela.core.models import CredentialRole


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (ConnectionRefusedError("Connection refused"), True),
        (ConnectionResetError("Connection reset"), True),
        (TimeoutError("timed out"), True),
        (BrokenPipeError("broken pipe"), True),
        (OSError(errno.ECONNREFUSED, "Connection refused"), True),
        (OSError(errno.ETIMEDOUT, "Operation timed out"), True),
        (OSError(9999, "Unknown error"), False),
        ("Connection refused", True),
        ("Timed out", True),
        ("SSL: CERTIFICATE_VERIFY_FAILED", False),
        (42, False),
    ],
)
def test_transient_observation_classification(
    reason: str | OSError, expected: bool
) -> None:
    assert http_client._is_transient_url_error(URLError(reason)) is expected


class _Transport:
    def __init__(self) -> None:
        self.calls: list[tuple[Request, float]] = []
        self.delays: list[float] = []
        self.responses: deque[Exception | io.BytesIO] = deque()

    def open(self, request: Request, timeout: float) -> io.BytesIO:
        self.calls.append((request, timeout))
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> _Transport:
    transport = _Transport()
    monkeypatch.setattr(http_client._opener, "open", transport.open)
    monkeypatch.setattr(http_client.time, "sleep", transport.delays.append)
    return transport


def _http_error(status: int) -> HTTPError:
    return HTTPError(
        "http://127.0.0.1:8123/status?secret=token",
        status,
        "private reason",
        Message(),
        io.BytesIO(b"private body"),
    )


@pytest.mark.parametrize("failure", [503, ConnectionRefusedError("secret reason")])
def test_observations_retry_with_linear_bounded_backoff_and_settle_errors(
    transport: _Transport,
    failure: int | OSError,
) -> None:
    failures = [
        _http_error(failure) if isinstance(failure, int) else URLError(failure)
        for _ in range(3)
    ]
    response = io.BytesIO(b"{}")
    transport.responses.extend([*failures, response])
    result = http_client.retry_http_request(
        url="http://127.0.0.1:8123/status",
        method="GET",
        credential_role=CredentialRole.OPERATOR,
        headers={"Authorization": "Bearer operator"},
        max_retries=3,
        timeout_seconds=5.0,
    )
    assert result.value is response and not response.closed
    with result.value as body:
        assert body.read() == b"{}"
    assert response.closed
    assert len(transport.calls) == 4
    assert transport.delays == [0.5, 1.0, 1.5]
    assert all(exc.fp.closed for exc in failures if isinstance(exc, HTTPError))
    assert all(
        req.get_method() == "GET" and timeout == 5.0 for req, timeout in transport.calls
    )
    assert all(
        req.get_header("Authorization") == "Bearer operator"
        for req, _ in transport.calls
    )


@pytest.mark.parametrize(
    ("status", "max_retries", "on_503", "on_transient", "calls"),
    [
        (503, 2, True, True, 3),
        (503, 2, False, True, 1),
        (404, 2, True, True, 1),
        (401, 2, True, True, 1),
        (503, 0, True, True, 1),
        (None, 2, True, True, 3),
        (None, 2, True, False, 1),
        (None, 0, True, True, 1),
    ],
)
def test_exhaustion_and_opt_out_return_only_stable_error_codes(
    transport: _Transport,
    status: int | None,
    max_retries: int,
    on_503: bool,
    on_transient: bool,
    calls: int,
) -> None:
    transport.responses.extend(
        _http_error(status)
        if status is not None
        else URLError(TimeoutError("secret reason"))
        for _ in range(calls)
    )
    result = http_client.retry_http_request(
        url="http://127.0.0.1:8123/status?client=secret",
        method="GET",
        credential_role=CredentialRole.OPERATOR,
        headers={"Authorization": "Bearer token"},
        max_retries=max_retries,
        retry_on_503=on_503,
        retry_on_transient=on_transient,
    )
    assert result.error is not None
    assert result.error.startswith(
        f"HTTP_{status}:" if status is not None else "HTTP_CONNECT_ERROR:"
    )
    assert all(
        value not in result.error
        for value in ("secret", "token", "reason", "127.0.0.1")
    )
    assert len(transport.calls) == calls
    assert len(transport.delays) == calls - 1


@pytest.mark.parametrize("allow", [False, True])
def test_optional_503_predicate_only_filters_observation_retries(
    transport: _Transport, allow: bool
) -> None:
    failure = _http_error(503)
    transport.responses.extend([failure, io.BytesIO(b"{}")])

    def predicate(exc: HTTPError) -> bool:
        assert exc.read() == b"private body"
        return allow

    result = http_client.retry_http_request(
        url="http://127.0.0.1:8123/status",
        method="GET",
        max_retries=1,
        credential_role=CredentialRole.OPERATOR,
        headers={"Authorization": "Bearer operator"},
        is_503_retryable=predicate,
    )
    assert result.is_ok is allow
    assert len(transport.calls) == (2 if allow else 1)
    assert failure.fp.closed
    if result.value is not None:
        result.value.close()


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (URLError(ConnectionResetError("secret")), "HTTP_CONNECT_ERROR"),
        (_http_error(503), "HTTP_503"),
    ],
)
def test_control_plane_post_does_not_replay_ambiguous_failure(
    transport: _Transport, failure: Exception, error: str
) -> None:
    transport.responses.append(failure)
    result = http_client.retry_http_request(
        url="http://127.0.0.1:8123/operator/test",
        method="POST",
        credential_role=CredentialRole.OPERATOR,
        headers={"Authorization": "Bearer operator", "Content-Type": "application/json"},
        data=b'{"sample": true}',
        max_retries=3,
    )
    assert result.error is not None and result.error.startswith(f"{error}:")
    assert len(transport.calls) == 1
    assert not transport.delays


def test_control_plane_post_preserves_request_and_returns_open_response(
    transport: _Transport,
) -> None:
    response = io.BytesIO(b"{}")
    transport.responses.append(response)
    result = http_client.retry_http_request(
        url="http://127.0.0.1:8123/operator/test",
        method="POST",
        credential_role=CredentialRole.OPERATOR,
        headers={"Authorization": "Bearer operator", "Content-Type": "application/json"},
        data=b'{"sample": true}',
        timeout_seconds=1,
    )
    assert result.value is response and not response.closed
    with result.value as body:
        assert body.read() == b"{}"
    assert response.closed
    [(request, timeout)] = transport.calls
    assert timeout == 1 and request.get_method() == "POST"
    assert request.data == b'{"sample": true}'
    assert request.get_header("Authorization") == "Bearer operator"
    assert request.get_header("Content-type") == "application/json"


@pytest.mark.parametrize(
    ("path", "role"),
    [
        ("/status", None),
        ("/connect", None),
        ("/disconnect", None),
        ("/status", CredentialRole.DATA),
        ("/operator/audit", CredentialRole.DATA),
        ("/mcp", CredentialRole.OPERATOR),
        ("/mcp", CredentialRole.DATA),
        ("/%6dcp", CredentialRole.OPERATOR),
    ],
)
def test_control_plane_rejects_wrong_or_unknown_credential_role_before_io(
    transport: _Transport,
    path: str,
    role: CredentialRole | None,
) -> None:
    result = http_client.retry_http_request(
        url=f"http://127.0.0.1:8123{path}",
        method="GET",
        credential_role=role,
        headers={"Authorization": "Bearer token"},
    )
    assert result.error is not None and result.error.startswith("HTTP_CREDENTIAL_ROLE:")
    assert not transport.calls


def test_health_does_not_send_bearer(transport: _Transport) -> None:
    transport.responses.append(io.BytesIO())
    result = http_client.retry_http_request(
        url="http://127.0.0.1:8123/health",
        method="GET",
        headers={"authorization": "Bearer operator", "Accept": "application/json"},
    )
    assert result.value is not None
    result.value.close()
    [(request, _)] = transport.calls
    assert request.get_header("Authorization") is None
    assert request.get_header("Accept") == "application/json"


@contextmanager
def _local_gateway(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def test_real_redirect_is_not_followed_with_operator_credential() -> None:
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(307 if self.path == "/status" else 200)
            self.send_header("Location", "/mcp")
            self.end_headers()

    with _local_gateway(Handler) as url:
        result = http_client.retry_http_request(
            url=f"{url}/status",
            method="GET",
            timeout_seconds=1,
            credential_role=CredentialRole.OPERATOR,
            headers={"Authorization": "Bearer operator"},
        )
    assert result.error == "HTTP_307: gateway request failed"
    assert seen == [("/status", "Bearer operator")]


def test_real_mcp_response_loss_does_not_repeat_an_effect() -> None:
    effects: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            effects.append(self.rfile.read(int(self.headers["Content-Length"])))
            # The server commits its work, then drops the connection without replying.
            self.close_connection = True

    payload = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"write"}}'
    )
    with _local_gateway(Handler) as url:
        result = bridge_http.post_mcp_http(
            mcp_url=f"{url}/mcp",
            bearer_token="data-token",
            payload=payload,
            session_id=None,
            connect_timeout_seconds=1,
            write_timeout_seconds=1,
            response_timeout_seconds=1,
        )
    assert result.error == bridge_http.BridgeHttpError(
        "response_headers", "MCP_FORWARD_FAILED: response_headers failed", True
    )
    assert effects == [payload]
