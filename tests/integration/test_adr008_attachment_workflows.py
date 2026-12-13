"""Real listener, subprocess and stdio workflow proofs for lifecycle handlers.

The operator-entry step owns argparse. Probe command handlers directly here;
when intercepting the launch argv, adapt only the still-pending parser seam.
"""

import json
import select
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
import pytest

from test_mcp_auth_wire import INIT
from tela import __version__
from tela.commands import connect_cmd, stop_cmd
from tela.commands.doctor_cmd import doctor_command
from tela.commands.status_cmd import status_command
from tela.core.classification import RuntimeEventKind, RuntimeState
from tela.core.models import LockfileData, VerifiedGrant
from tela.shell import lockfile, startup_coordinator
from tela.shell.adr008_registry_events import (
    read_attachment_registry,
    read_runtime_events,
)

WAIT = 5.0
SERVE = """
import sys
from pathlib import Path
from tela.commands.serve_cmd import serve_command
result = serve_command(sys.argv[1], grant_file=Path(sys.argv[2]), idle_timeout=int(sys.argv[3]), host='localhost')
if result.is_err:
    sys.exit(result.error)
"""
CONNECT = """
import sys
from pathlib import Path
from tela.commands.connect_cmd import connect_command
result = connect_command(sys.argv[1], credential_file=Path(sys.argv[2]), client_kind=sys.argv[3],
                         allow_local_launch=bool(sys.argv[4]), grant_file=Path(sys.argv[4]) if sys.argv[4] else None)
if result.is_err:
    sys.exit(result.error)
"""
OLD_GATEWAY = """
import json, os, sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from tela import __version__
from tela.core.models import LockfileData
from tela.shell.lockfile import write_lockfile
class OldGateway(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == '/health' and self.headers.get('Authorization') is None
        body = json.dumps({'ok': True, 'pid': os.getpid(), 'version': '0.2.0'}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass
with HTTPServer(('127.0.0.1', 0), OldGateway) as server:
    result = write_lockfile(LockfileData(pid=os.getpid(), host='127.0.0.1', port=server.server_port,
        version=__version__, started_at='2026-04-25T12:00:00Z', config_path=str(Path(sys.argv[1]).resolve())))
    if result.is_err:
        sys.exit(result.error)
    server.serve_forever()
"""


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / ".tela/gateway.lock")
    monkeypatch.setattr(startup_coordinator, "STARTUP_LOCK_DIR", tmp_path / ".tela")
    config = tmp_path / "tela.yaml"
    config.write_text(
        f"version: 0.3.0\nprofiles:\n  dev: {{}}\naudit:\n  output: {tmp_path / 'audit.jsonl'}\n"
    )
    credential = tmp_path / "data"
    credential.write_text("opaque-attachment-data\n")
    credential.chmod(0o600)
    grant = VerifiedGrant(
        grant_id="data",
        grant_digest=sha256(b"opaque-attachment-data").hexdigest(),
        subject="alice",
        audience="gateway",
        role="data",
        profile_id="dev",
        expires_at=datetime.now(UTC) + timedelta(minutes=2),
    )
    grants = tmp_path / "grants.json"
    grants.write_text(
        json.dumps({"audience": "gateway", "grants": [grant.model_dump(mode="json")]})
    )
    grants.chmod(0o600)
    return config.resolve(), credential, grants


@contextmanager
def process(script, *argv):
    optimize = ["-O"] if sys.flags.optimize else []
    with subprocess.Popen(
        [sys.executable, *optimize, "-c", script, *map(str, argv)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    ) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=WAIT)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=WAIT)


def publication(child):
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        current = lockfile.read_lockfile().value
        if current is not None and current.pid == child.pid:
            return current
        if child.poll() is not None:
            pytest.fail(child.stderr.read().decode())
        time.sleep(0.02)
    pytest.fail("gateway never published discovery")


def send(child, message):
    child.stdin.write(json.dumps(message).encode() + b"\n")


def receive(child):
    assert select.select([child.stdout], [], [], WAIT)[0], "no bridge response"
    line = child.stdout.readline()
    assert line, "bridge stdout closed"
    return json.loads(line)


def initialize(child):
    send(child, INIT)
    assert receive(child)["result"]["serverInfo"]["version"] == __version__
    send(child, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    send(child, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert receive(child) == {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}


def test_two_bridges_share_real_runtime_and_record_eof(state) -> None:
    config, credential, grants = state
    with process(SERVE, config, grants, 0) as server:
        discovery = publication(server)
        assert discovery.version == __version__
        assert discovery.port > 0
        assert set(json.loads(lockfile.LOCKFILE_PATH.read_bytes())) == {
            "pid",
            "host",
            "port",
            "started_at",
            "config_path",
            "version",
        }
        assert lockfile.LOCKFILE_PATH.stat().st_mode & 0o777 == 0o600
        with (
            process(CONNECT, config, credential, "cli", "") as first,
            process(CONNECT, config, credential, "editor", "") as second,
        ):
            for bridge in (first, second):
                initialize(bridge)
            assert lockfile.read_lockfile().value == discovery
            active = read_attachment_registry().value
            assert active is not None
            assert {
                item.client_kind
                for item in active.attachments
                if item.runtime_state is RuntimeState.ACTIVE
            } == {"cli", "editor"}
            first.stdin.close()
            assert first.wait(timeout=WAIT) == 0, first.stderr.read()
            send(second, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
            assert receive(second) == {"jsonrpc": "2.0", "id": 3, "result": {}}
            second.send_signal(signal.SIGINT)
            assert second.wait(timeout=WAIT) == 1
            assert b"ATTACH_INTERRUPTED" in second.stderr.read()

        registry = read_attachment_registry().value
        events = read_runtime_events().value
        assert registry is not None and events is not None
        assert len(registry.attachments) == 2
        assert all(
            item.runtime_state is RuntimeState.EXITED for item in registry.attachments
        )
        assert (
            sum(
                event.kind is RuntimeEventKind.HOST_TRANSPORT_CLOSED
                for event in events.events
            )
            == 2
        )
        assert stop_cmd.stop_command().is_ok
        assert server.wait(timeout=WAIT) == 0
        assert not lockfile.LOCKFILE_PATH.exists()
        assert credential.read_text().strip().encode() not in server.stderr.read()


def test_auth_failure_does_not_replace_or_clean_live_gateway(state) -> None:
    config, credential, grants = state
    with process(SERVE, config, grants, 0) as server:
        old = publication(server)
        previous = lockfile.LOCKFILE_PATH.read_bytes()
        credential.write_text("valid-spelling-but-unprovisioned\n")
        with process(CONNECT, config, credential, "cli", grants) as bridge:
            send(bridge, INIT)
            assert receive(bridge)["error"]["data"]["code"] == "MCP_ADMISSION_REJECTED"
            assert bridge.wait(timeout=WAIT) == 1
            assert b"valid-spelling-but-unprovisioned" not in bridge.stderr.read()
        assert server.poll() is None
        assert lockfile.LOCKFILE_PATH.read_bytes() == previous
        assert lockfile.read_lockfile().value == old
        assert not (startup_coordinator.STARTUP_LOCK_DIR / "startup.lock").exists()


@pytest.mark.parametrize(
    "handover", [False, True], ids=["cold-start", "version-handover"]
)
def test_authorized_launch_admits_data_and_handover_settles_old_pid(
    state, monkeypatch, handover
) -> None:
    config, credential, grants = state
    replacement = []
    popen = subprocess.Popen
    with process(OLD_GATEWAY, config) if handover else nullcontext() as old:
        if old is not None:
            stale_version = publication(old)
            assert (
                stale_version.version == __version__
            )  # The file is not the version authority.
            result = connect_cmd.connect_command(
                str(config), credential_file=credential
            )
            assert result.error and result.error.startswith("GATEWAY_VERSION_MISMATCH:")
            assert old.poll() is None

        def launch(command, *args, **kwargs):
            if command[:3] != [sys.executable, "-m", "tela"]:
                return popen(command, *args, **kwargs)
            if old is not None:
                assert old.wait(timeout=WAIT) == -signal.SIGTERM
            assert command[1:] == [
                "-m",
                "tela",
                "serve",
                "--config",
                str(config),
                "--grant-file",
                str(grants),
            ]
            # Exercise the real serve handler while the separate argparse step
            # still owns the legacy top-level dispatch.
            optimize = ["-O"] if sys.flags.optimize else []
            child = popen(
                [sys.executable, *optimize, "-c", SERVE, str(config), str(grants), "0"],
                **kwargs,
            )
            replacement.append(child)
            return child

        def bridge(**kwargs):
            current = lockfile.read_lockfile().value
            assert current is not None and current.pid == replacement[0].pid
            endpoint = kwargs["endpoint"]
            assert endpoint.trusted_local_gateway
            with httpx.Client(trust_env=False) as client:
                response = client.post(
                    endpoint.mcp_url,
                    headers={
                        "Authorization": f"Bearer {endpoint.bearer_token}",
                        "Accept": "application/json, text/event-stream",
                    },
                    json=INIT,
                )
            assert response.status_code == 200, response.text
            from tela.shell.result import Result

            return Result()

        monkeypatch.setattr(connect_cmd.subprocess, "Popen", launch)
        monkeypatch.setattr(connect_cmd, "run_bridge", bridge)
        try:
            result = connect_cmd.connect_command(
                str(config),
                credential_file=credential,
                grant_file=grants,
                allow_local_launch=True,
            )
            assert result.value == 0, result.error
        finally:
            for child in replacement:
                child.terminate()
                try:
                    child.wait(timeout=WAIT)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=WAIT)


def test_stop_refuses_mismatched_pid_without_killing_or_unlinking(state) -> None:
    config, _, grants = state
    with process(SERVE, config, grants, 0) as server:
        data = publication(server)
        with process("import time; time.sleep(60)") as unrelated:
            record = data.model_copy(update={"pid": unrelated.pid})
            lockfile.LOCKFILE_PATH.write_text(record.model_dump_json())
            result = stop_cmd.stop_command()
            assert result.error and result.error.startswith("HEALTH_OWNER_MISMATCH:")
            assert unrelated.poll() is None and server.poll() is None
            assert (
                LockfileData.model_validate_json(lockfile.LOCKFILE_PATH.read_bytes())
                == record
            )


def test_grant_revocation_is_independent_of_catalog_reload(state) -> None:
    config, credential, grants = state
    with process(SERVE, config, grants, 0) as server:
        data = publication(server)
        with httpx.Client(
            base_url=f"http://127.0.0.1:{data.port}", trust_env=False
        ) as client:
            headers = {
                "Authorization": f"Bearer {credential.read_text().strip()}",
                "Accept": "application/json, text/event-stream",
            }
            response = client.post("/mcp", headers=headers, json=INIT)
            assert response.status_code == 200
            headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            new_file = grants.with_name("next-grants.json")
            new_file.write_text('{"audience":"gateway","grants":[]}')
            new_file.chmod(0o600)
            new_file.replace(grants)
            deadline = time.monotonic() + WAIT
            while (
                rejected := client.post(
                    "/mcp",
                    headers={k: v for k, v in headers.items() if k != "Mcp-Session-Id"},
                    json=INIT,
                )
            ).status_code != 401:
                assert time.monotonic() < deadline, rejected.text
                time.sleep(0.02)
            assert client.delete("/mcp", headers=headers).status_code == 401
            assert client.get("/health").json() == {
                "ok": True,
                "pid": server.pid,
                "version": __version__,
            }
        assert lockfile.read_lockfile().value == data


def test_passive_diagnostics_and_absent_probe_do_not_cold_start(state, capsys) -> None:
    assert doctor_command(json_output=True).is_ok
    passive = json.loads(capsys.readouterr().out)
    assert passive["recover_performed"] is False
    assert passive["recovery"]["events_appended"] == []
    assert status_command(json_output=True, probe=True).is_ok
    status = json.loads(capsys.readouterr().out)
    assert status["probe_performed"] is True
    assert status["shared_runtime"]["state"] == "absent"
    assert not lockfile.LOCKFILE_PATH.parent.exists()
