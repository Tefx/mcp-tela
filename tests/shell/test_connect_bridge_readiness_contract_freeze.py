"""Loopback acceptance tests for the bridge's data-plane handshake."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from queue import Queue
import select
import socket
import subprocess
import sys
from threading import Event, Thread
import time

from mcp import types
from mcp.server.fastmcp import Context, FastMCP
import pytest
import uvicorn

TOKEN = "test-data-credential"
WAIT = 4.0


def rpc(method, identity=None, **params):
    result = {"jsonrpc": "2.0", "method": method}
    if identity is not None:
        result["id"] = identity
    if params:
        result["params"] = params
    return result


def reply(identity, result):
    return {"jsonrpc": "2.0", "id": identity, "result": result}


def configured_initialize(identity):
    result = types.InitializeResult(
        protocolVersion="2025-03-26",
        capabilities=types.ServerCapabilities(),
        serverInfo=types.Implementation(name="test gateway", version="0.3.0"),
    )
    return reply(identity, result.model_dump(by_alias=True, exclude_none=True))


class PeerRequest(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send_body(self, status, body=b"", session=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session is not None:
            self.send_header("Mcp-Session-Id", session)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, message, session=None):
        self.send_body(200, json.dumps(message).encode(), session)

    def start_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

    def event(self, message):
        self.wfile.write(b"data: " + json.dumps(message).encode() + b"\n\n")


@pytest.fixture
def peer():
    @contextmanager
    def launch(post=None, get=None):
        seen = Queue()

        class Handler(PeerRequest):
            def _gate(self, payload):
                seen.put((self.command, self.path, self.headers, payload))
                if (
                    self.path != "/mcp"
                    or self.headers.get("Authorization") != f"Bearer {TOKEN}"
                ):
                    self.send_body(401)
                    return False
                return True

            def do_POST(self):
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                if not self._gate(payload):
                    return
                message = json.loads(payload)
                if post is not None and post(self, message):
                    return
                if message.get("method") == "initialize":
                    self.send_json(configured_initialize(message["id"]), "session-1")
                elif "id" in message and "method" in message:
                    self.send_json(reply(message["id"], {}))
                else:
                    self.send_body(202)

            def do_GET(self):
                if self._gate(b""):
                    if get is None:
                        self.send_body(405)
                    else:
                        get(self)

            def do_DELETE(self):
                if self._gate(b""):
                    self.send_body(204)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            owner = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            owner.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}/mcp", seen
            finally:
                server.shutdown()
                owner.join()

    return launch


class Client:
    def __init__(self, process):
        self.process = process
        self.buffer = bytearray()

    def send(self, message):
        self.send_bytes(json.dumps(message).encode())

    def send_bytes(self, body):
        self.process.stdin.write(body + b"\n")

    def read(self, *, framed=False):
        deadline = time.monotonic() + WAIT

        def receive():
            remaining = max(0, deadline - time.monotonic())
            assert select.select([self.process.stdout], [], [], remaining)[0], (
                "No bridge output"
            )
            block = os.read(self.process.stdout.fileno(), 65536)
            assert block, "Bridge stdout closed"
            self.buffer.extend(block)

        delimiter = b"\r\n\r\n" if framed else b"\n"
        while delimiter not in self.buffer:
            receive()
        first, _, self.buffer = self.buffer.partition(delimiter)
        if not framed:
            return json.loads(first)
        assert first.startswith(b"Content-Length: ")
        size = int(first.partition(b":")[2])
        while len(self.buffer) < size:
            receive()
        body, self.buffer = self.buffer[:size], self.buffer[size:]
        return json.loads(body)

    def handshake(self, identity=1):
        self.send(
            rpc(
                "initialize",
                identity,
                protocolVersion="2025-03-26",
                capabilities={},
                clientInfo={"name": "test client", "version": "1"},
            )
        )
        assert self.read() == configured_initialize(identity)
        self.send(rpc("notifications/initialized"))

    def finish(self):
        self.process.stdin.close()
        assert self.process.wait(timeout=WAIT) == 0, self.process.stderr.read()


@pytest.fixture
def bridge_client(tmp_path):
    @contextmanager
    def launch(url, *, trusted=True, replacement=None, max_recovery=3):
        script = """
import sys
from tela.commands.connect_bridge import BridgeEndpoint, run_bridge
from tela.shell.result import Result
url, trusted, replacement, max_recovery = sys.argv[1:]
endpoint = BridgeEndpoint(url, 'test-data-credential', trusted == 'True')
def recover():
    return Result(value=BridgeEndpoint(replacement, 'test-data-credential', True))
result = run_bridge(endpoint=endpoint, recover_endpoint=recover if replacement else None,
                    client_id='test-bridge', max_recovery_attempts=int(max_recovery))
if result.error:
    print(result.error, file=sys.stderr)
    sys.exit(1)
"""
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                script,
                url,
                str(trusted),
                replacement or "",
                str(max_recovery),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "HOME": str(tmp_path)},
            bufsize=0,
        ) as process:
            try:
                yield Client(process)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=WAIT)

    return launch


def test_bridge_uses_initialize_to_admit_without_a_probe(peer, bridge_client):
    with peer() as (url, seen), bridge_client(url) as client:
        client.send(rpc("tools/list", 0))
        assert client.read()["error"]["data"]["code"] == "MCP_SESSION_REQUIRED"
        assert seen.empty()
        client.handshake()
        client.send(rpc("tools/list", 2))
        assert client.read() == reply(2, {})
        client.finish()
    entries = list(seen.queue)
    assert all(path == "/mcp" for _, path, _, _ in entries)
    posts = [
        (json.loads(body), headers)
        for verb, _, headers, body in entries
        if verb == "POST"
    ]
    assert [message["method"] for message, _ in posts] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    assert posts[0][0]["params"]["clientInfo"] == {
        "name": "test client",
        "version": "1",
    }
    assert posts[0][1].get("Mcp-Session-Id") is None
    assert all(headers.get("Mcp-Session-Id") == "session-1" for _, headers in posts[1:])
    assert [
        headers.get("Mcp-Session-Id")
        for verb, _, headers, _ in entries
        if verb == "DELETE"
    ] == ["session-1"]


def test_duplex_progress_origin_cancellation_external_notifications_and_large_results(
    peer, bridge_client
):
    release_get, call_closed = Event(), Event()
    external = rpc("notifications/tools/list_changed")
    big = "界" * 600_000

    def get(handler):
        handler.start_sse()
        # A GET has no originating POST even if a progress token matches.
        handler.event(rpc("notifications/progress", progressToken=7, progress=98))
        handler.event(external)
        release_get.wait(WAIT)

    def post(handler, message):
        if message["method"] == "tools/call":
            handler.start_sse()
            handler.event(rpc("notifications/progress", progressToken=8, progress=99))
            handler.event(rpc("notifications/progress", progressToken=7, progress=1))
            if select.select([handler.connection], [], [], WAIT)[
                0
            ] and not handler.connection.recv(1):
                call_closed.set()
            return True
        if message["method"] == "ping":
            handler.send_json(reply(message["id"], {"large": big}))
            return True
        return False

    with peer(post, get) as (url, seen), bridge_client(url) as client:
        try:
            client.handshake()
            assert client.read() == external
            client.send(rpc("tools/call", 2, name="echo", _meta={"progressToken": 7}))
            assert client.read() == rpc(
                "notifications/progress", progressToken=7, progress=1
            )
            client.send(rpc("ping", 3))
            assert client.read() == reply(3, {"large": big})
            client.send(rpc("notifications/cancelled", requestId=2))
            assert call_closed.wait(WAIT)
            client.send(rpc("ping", 4))
            assert client.read() == reply(4, {"large": big})
            client.finish()
        finally:
            release_get.set()
    cancelled = [
        (headers.get("Mcp-Session-Id"), json.loads(body))
        for verb, _, headers, body in seen.queue
        if verb == "POST"
        and json.loads(body).get("method") == "notifications/cancelled"
    ]
    assert cancelled == [("session-1", rpc("notifications/cancelled", requestId=2))]


def test_content_length_roundtrip_with_multiline_utf8(peer, bridge_client):
    arguments = {"text": "你好\nworld"}

    def post(handler, message):
        if message["method"] != "tools/call":
            return False
        handler.send_body(
            200,
            json.dumps(
                reply(message["id"], message["params"]["arguments"]),
                ensure_ascii=False,
                indent=2,
            ).encode(),
        )
        return True

    with peer(post) as (url, seen), bridge_client(url) as client:
        client.handshake()
        frame = json.dumps(
            rpc("tools/call", 2, name="echo", arguments=arguments),
            ensure_ascii=False,
            indent=2,
        ).encode()
        client.process.stdin.write(
            f"Content-Length: {len(frame)}\r\n\r\n".encode() + frame
        )
        assert client.read(framed=True) == reply(2, arguments)
        client.finish()
    assert [body for verb, _, _, body in seen.queue if verb == "POST"][-1] == frame


def test_bridge_calls_official_sdk_tool_over_chunked_sse(bridge_client):
    mcp = FastMCP("sdk peer")

    @mcp.tool()
    async def echo(value: str, ctx: Context) -> str:
        await ctx.report_progress(1, 1)
        return value * 100_000

    server = uvicorn.Server(
        uvicorn.Config(
            mcp.streamable_http_app(), log_level="error", timeout_graceful_shutdown=2
        )
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        owner = Thread(target=server.run, kwargs={"sockets": [listener]})
        owner.start()
        try:
            with bridge_client(url, trusted=False) as client:
                client.send(
                    rpc(
                        "initialize",
                        1,
                        protocolVersion="2025-03-26",
                        capabilities={},
                        clientInfo={"name": "test client", "version": "1"},
                    )
                )
                assert client.read()["result"]["serverInfo"]["name"] == "sdk peer"
                client.send(rpc("notifications/initialized"))
                value = "large result " * 100_000
                client.send(
                    rpc(
                        "tools/call",
                        2,
                        name="echo",
                        arguments={"value": "large result "},
                        _meta={"progressToken": "sdk-2"},
                    )
                )
                progress = client.read()
                assert progress["method"] == "notifications/progress"
                assert progress["params"]["progressToken"] == "sdk-2"
                response = client.read()
                assert response["id"] == 2
                assert response["result"]["content"] == [
                    {"type": "text", "text": value}
                ]
                client.finish()
        finally:
            server.should_exit = True
            owner.join(timeout=WAIT)
            assert not owner.is_alive()
