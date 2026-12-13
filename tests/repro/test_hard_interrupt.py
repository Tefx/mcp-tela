"""Hard interrupts settle the real stdio subprocess and its HTTP streams."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import select
import signal
import subprocess
import sys
from threading import Event, Thread

import pytest

WAIT = 4


@pytest.mark.parametrize("interrupt", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("phase", ["initialize", "active", "stdout_backpressure"])
def test_hard_interrupt_closes_http_and_records_local_exit(tmp_path, interrupt, phase):
    get_open, get_closed = Event(), Event()
    post_open, post_closed = Event(), Event()
    session_deleted = Event()
    release = Event()
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send_body(self, status, body=b"", session=None):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/json")
            if session is not None:
                self.send_header("Mcp-Session-Id", session)
            self.end_headers()
            self.wfile.write(body)

        def observe_close(self, opened, closed):
            opened.set()
            if select.select([self.connection], [], [], WAIT)[
                0
            ] and not self.connection.recv(1):
                closed.set()
            release.wait(WAIT)

        def do_POST(self):
            paths.append(self.path)
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if phase == "stdout_backpressure" and payload["method"] == "tools/call":
                self.send_body(
                    200,
                    json.dumps(
                        {"jsonrpc": "2.0", "id": 2, "result": {"text": "x" * 4_000_000}}
                    ).encode(),
                )
                post_open.set()
            elif phase == "initialize" or payload["method"] == "tools/call":
                self.observe_close(post_open, post_closed)
            elif payload["method"] == "initialize":
                self.send_body(
                    200,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": payload["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "test", "version": "1"},
                            },
                        }
                    ).encode(),
                    "session-1",
                )
            else:
                self.send_body(202)

        def do_GET(self):
            paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.observe_close(get_open, get_closed)

        def do_DELETE(self):
            paths.append(self.path)
            assert self.headers["Mcp-Session-Id"] == "session-1"
            self.send_body(204)
            session_deleted.set()

    script = """
import sys
from tela.commands.connect_bridge import BridgeEndpoint, run_bridge
result = run_bridge(endpoint=BridgeEndpoint(sys.argv[1], 'data-credential'), client_id='interrupt-test')
sys.exit(0 if result.error == 'ATTACH_INTERRUPTED: bridge shutdown requested' else 1)
"""
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as peer:
        owner = Thread(target=peer.serve_forever, kwargs={"poll_interval": 0.02})
        owner.start()
        try:
            with subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    script,
                    f"http://127.0.0.1:{peer.server_port}/mcp",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, "HOME": str(tmp_path)},
                bufsize=0,
            ) as process:
                try:
                    process.stdin.write(
                        b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
                    )
                    if phase != "initialize":
                        assert select.select([process.stdout], [], [], WAIT)[0]
                        assert json.loads(process.stdout.readline())["id"] == 1
                        process.stdin.write(
                            b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                        )
                        assert get_open.wait(WAIT)
                        process.stdin.write(
                            b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"echo"}}\n'
                        )
                    assert post_open.wait(WAIT)
                    if phase == "stdout_backpressure":
                        assert select.select([process.stdout], [], [], WAIT)[0]
                        # Leave stdout unread until after the bridge has exited.
                    process.send_signal(interrupt)
                    assert process.wait(timeout=WAIT) == 0, process.stderr.read()
                    if phase != "stdout_backpressure":
                        assert post_closed.wait(WAIT)
                    if phase != "initialize":
                        assert get_closed.wait(WAIT)
                        assert session_deleted.wait(WAIT)
                    else:
                        assert not session_deleted.is_set()
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=WAIT)
        finally:
            release.set()
            peer.shutdown()
            owner.join()
    assert set(paths) == {"/mcp"}
    registry = json.loads((tmp_path / ".tela" / "client-attachments.json").read_text())
    assert len(registry["attachments"]) == 1
    attachment = registry["attachments"][0]
    assert attachment["client_id"] == "interrupt-test"
    assert attachment["runtime_state"] == "exited"
