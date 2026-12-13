"""Operator transport failures and explicit-target isolation."""

import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread

import pytest

from tela import __version__
from tela.commands.remote_state import OperatorQueryError, query_remote_state
from tela.commands.status_cmd import status_command
from tela.core.models import LockfileData
from tela.shell import lockfile


@contextmanager
def _endpoint(code, body, *, block=False):
    requests = []
    release = Event()

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            if block:
                release.wait(timeout=5)
                return
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            if code == 302:
                self.send_header("Location", "/redirected")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_port, requests
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / ".tela/gateway.lock")
    operator = tmp_path / "operator"
    operator.write_text("private-operator-credential\n")
    operator.chmod(0o600)
    return operator


def _publish(port, host="127.0.0.1"):
    result = lockfile.write_lockfile(
        LockfileData(
            pid=os.getpid(),
            host=host,
            port=port,
            started_at="2026-04-25T12:00:00Z",
            config_path="/tmp/tela.yaml",
            version=__version__,
        )
    )
    assert result.is_ok, result.error


@pytest.mark.parametrize(
    "code,body,error",
    [
        (401, b"private-operator-credential", OperatorQueryError.DENIED),
        (403, b"private-operator-credential", OperatorQueryError.DENIED),
        (503, b"temporarily down", OperatorQueryError.UNAVAILABLE),
        (302, b"", OperatorQueryError.UNAVAILABLE),
        (200, b"[]", OperatorQueryError.INVALID_RESPONSE),
        (200, b'{"connections": []}', OperatorQueryError.INVALID_RESPONSE),
    ],
)
def test_probe_failure_never_looks_empty_or_changes_discovery(
    state, capsys, code, body, error
):
    with _endpoint(code, body) as (port, requests):
        _publish(port)
        before = lockfile.LOCKFILE_PATH.read_bytes()
        assert status_command(probe=True, credential_file=state, json_output=True).is_ok
        output = capsys.readouterr().out
        assert state.read_text().strip() not in output
        payload = json.loads(output)
        assert payload["observation"] == error.observation
        assert payload["recoverability"]["last_error"] == error
        assert payload["shared_runtime"]["state"] == "unknown"
        assert "active_connections" not in payload and "connections" not in payload
        assert requests == [("/status", "Bearer private-operator-credential")]
        assert lockfile.LOCKFILE_PATH.read_bytes() == before
        assert not lockfile.LOCKFILE_PATH.with_name("startup.lock").exists()


def test_probe_timeout_is_used_for_live_request(state):
    with _endpoint(200, b"{}", block=True) as (port, requests):
        _publish(port)
        result = query_remote_state(credential_file=state, timeout=0.25)
        assert result.error == OperatorQueryError.UNAVAILABLE
        assert len(requests) == 1


def test_missing_stale_and_insecure_targets_do_not_connect(state):
    assert (
        query_remote_state(credential_file=state).error
        == OperatorQueryError.NO_DISCOVERY
    )
    with _endpoint(401, b"") as (port, requests):
        _publish(port)
        assert query_remote_state().error == OperatorQueryError.CREDENTIAL_REQUIRED
        state.chmod(0o644)
        assert (
            query_remote_state(credential_file=state).error
            == OperatorQueryError.CREDENTIAL_INVALID
        )
        state.chmod(0o600)
        assert (
            query_remote_state(
                server=f"http://127.0.0.1:{port}",
                credential_file=state,
            ).error
            == OperatorQueryError.CREDENTIAL_INVALID
        )
        record = lockfile.read_lockfile().value
        assert record is not None
        lockfile.LOCKFILE_PATH.write_text(
            record.model_copy(update={"pid": 2**70}).model_dump_json()
        )
        assert (
            query_remote_state(credential_file=state).error
            == OperatorQueryError.NO_DISCOVERY
        )
        assert not requests


def test_explicit_remote_skips_local_discovery(state, monkeypatch):
    def forbidden():
        pytest.fail("an explicit remote operator query inspected local discovery")

    monkeypatch.setattr(lockfile, "read_lockfile", forbidden)
    # Rejection of a non-origin HTTPS selection must not fall back to local.
    result = query_remote_state(
        server="https://id.example.com/mcp", credential_file=state
    )
    assert result.error == OperatorQueryError.INVALID_ENDPOINT


def test_non_loopback_discovery_is_unavailable(state):
    _publish(443, host="id.example.com")
    assert (
        query_remote_state(credential_file=state).error
        == OperatorQueryError.INVALID_ENDPOINT
    )
