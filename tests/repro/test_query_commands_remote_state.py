"""Live subprocess regression for coordinated doctor and operator queries.

The next step owns argparse. Adapt only the launch argv at that seam; real
serve, grant-file reload, TCP, status DTOs and discovery still run end to end.
"""

import asyncio
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx
import pytest
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client

from tela import __version__
from tela.commands import connect_cmd, stop_cmd
from tela.commands.doctor_cmd import doctor_command
from tela.commands.remote_state import (
    OperatorQueryError,
    query_operator_audit,
    query_operator_clients,
    query_operator_projection,
    query_remote_state,
)
from tela.commands.status_cmd import status_command
from tela.core.models import CredentialRole, LockfileData, VerifiedGrant
from tela.shell import lockfile, startup_coordinator
from tela.shell.adr008_registry_events import read_runtime_events

_SERVE_HANDLER = """
import sys
from pathlib import Path
from tela.commands.serve_cmd import serve_command
result = serve_command(sys.argv[1], grant_file=Path(sys.argv[2]), idle_timeout=0)
if result.is_err:
    sys.exit(result.error)
"""

# A process with compatible operator wire shapes but a different health version.
# The real stop helper must target this PID, not just trust the discovery version.
_PREDECESSOR = """
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from tela import __version__
from tela.core.models import LockfileData, HealthResponse
from tela.shell.http_routes import OperatorProbeSnapshot, operator_probe_payload
from tela.shell.lockfile import write_lockfile

class Peer(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/health':
            payload = HealthResponse(ok=True, pid=os.getpid(), version='0.3.0-old').model_dump()
        elif path == '/operator/probe' and self.headers.get('Authorization') == 'Bearer ' + Path(sys.argv[2]).read_text().strip():
            payload = operator_probe_payload(OperatorProbeSnapshot(True, 'ready', None, 0, [], {}, 0))
        else:
            self.send_error(401)
            return
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

with HTTPServer(('127.0.0.1', 0), Peer) as server:
    result = write_lockfile(LockfileData(pid=os.getpid(), host='127.0.0.1', port=server.server_port,
            version=__version__, started_at='2026-04-25T12:00:00Z', config_path=sys.argv[1]))
    if result.is_err:
        sys.exit(result.error)
    server.serve_forever()
"""


@pytest.mark.parametrize(
    "scenario",
    [
        "cold-start",
        "stale-cleanup",
        "guarded-stale",
        "unpublished",
        "interrupt",
        "version-handover",
    ],
)
def test_recover_and_query_live_gateway(tmp_path, monkeypatch, capsys, scenario):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / ".tela/gateway.lock")
    monkeypatch.setattr(
        startup_coordinator, "STARTUP_LOCK_DIR", lockfile.LOCKFILE_PATH.parent
    )
    config = tmp_path / "tela.yaml"
    degraded = scenario == "stale-cleanup"
    config.write_text(
        "version: 0.3.0\nprofiles:\n  dev: {}\n"
        + (
            f"servers:\n  reports:\n    command: {tmp_path / 'absent-provider'}\n"
            if degraded
            else ""
        )
    )
    credentials = {}
    grants = []
    for role in CredentialRole:
        token = f"unrelated-private-{role.value}-bearer"
        file = tmp_path / role.value
        file.write_text(token + "\n")
        file.chmod(0o600)
        credentials[role] = file
        grants.append(
            VerifiedGrant(
                grant_id=role.value,
                subject="repro",
                audience="gateway",
                role=role,
                grant_digest=sha256(token.encode()).hexdigest(),
                profile_id="dev" if role is CredentialRole.DATA else None,
                expires_at=datetime.now(UTC) + timedelta(minutes=2),
            ).model_dump(mode="json")
        )
    grant_file = tmp_path / "grants.json"
    grant_file.write_text(json.dumps({"audience": "gateway", "grants": grants}))
    grant_file.chmod(0o600)
    operator = credentials[CredentialRole.OPERATOR]
    data = credentials[CredentialRole.DATA]
    if scenario in {"stale-cleanup", "guarded-stale"}:
        dead = LockfileData(
            pid=2**70,
            host="127.0.0.1",
            port=9,
            started_at="2026-04-25T12:00:00Z",
            config_path=str(config),
            version=__version__,
        )
        assert lockfile.write_lockfile(dead).is_ok
        assert lockfile.read_lockfile().error.startswith(lockfile.LOCKFILE_STALE)

    children = []
    popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        if argv[:4] != [sys.executable, "-m", "tela", "serve"]:
            return popen(argv, *args, **kwargs)
        assert argv[4:] == ["--config", str(config), "--grant-file", str(grant_file)]
        for file in credentials.values():
            token = file.read_text().strip()
            assert token not in repr(argv)
            assert token not in repr(kwargs["env"])
        optimize = ["-O"] if sys.flags.optimize else []
        script = (
            "import time; time.sleep(30)"
            if scenario in {"unpublished", "interrupt"}
            else _SERVE_HANDLER
        )
        proc = popen(
            [sys.executable, *optimize, "-c", script, str(config), str(grant_file)],
            *args,
            **kwargs,
        )
        children.append(proc)
        if scenario == "interrupt":
            signal.raise_signal(signal.SIGINT)
        return proc

    monkeypatch.setattr(connect_cmd.subprocess, "Popen", launch)
    predecessor = None
    try:
        opts = dict(
            recover=True,
            json_output=True,
            data_credential_file=data,
            grant_file=grant_file,
            config_path=str(config),
        )
        if scenario == "guarded-stale":
            before = lockfile.LOCKFILE_PATH.read_bytes()
            fd = os.open(lockfile.LOCKFILE_PATH.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                assert doctor_command(credential_file=operator, **opts).is_ok
            finally:
                os.close(fd)
            doc = json.loads(capsys.readouterr().out)
            assert doc["recovery"]["error"].startswith("LOCKFILE_GUARD_ERROR:")
            assert doc["recovery"]["events_appended"] == ["recovery_failed"]
            assert not children
            assert lockfile.LOCKFILE_PATH.read_bytes() == before
            return
        if scenario in {"unpublished", "interrupt"}:
            previous = {
                sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)
            }
            assert doctor_command(
                credential_file=operator, recover_timeout=0.2, **opts
            ).is_ok
            assert {sig: signal.getsignal(sig) for sig in previous} == previous
            doc = json.loads(capsys.readouterr().out)
            expected = (
                "RECOVERY_INTERRUPTED:"
                if scenario == "interrupt"
                else "LOCKFILE_WAIT_TIMEOUT:"
            )
            assert doc["recovery"]["error"].startswith(expected)
            assert doc["recovery"]["settlement_error"] is None
            [child] = children
            assert child.poll() is not None
            assert not lockfile.LOCKFILE_PATH.exists()
            return
        if scenario == "version-handover":
            predecessor = popen(
                [
                    sys.executable,
                    *(["-O"] if sys.flags.optimize else []),
                    "-c",
                    _PREDECESSOR,
                    str(config),
                    str(operator),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 5
            while (old := lockfile.read_lockfile().value) is None:
                assert time.monotonic() < deadline and predecessor.poll() is None
                time.sleep(0.02)
            assert old.pid == predecessor.pid and old.version == __version__
            assert doctor_command(credential_file=data, **opts).is_ok
            rejected = json.loads(capsys.readouterr().out)
            assert rejected["observation"] == "unauthorized"
            assert predecessor.poll() is None and not children
            assert lockfile.read_lockfile().value == old
        assert doctor_command(credential_file=operator, **opts).is_ok
        doc = json.loads(capsys.readouterr().out)
        assert doc["recovery"]["recovery_succeeded"] is True, doc
        if predecessor is not None:
            assert predecessor.wait(timeout=5) < 0
            assert "version_handover" in doc["recovery"]["actions"]
        assert doc["recovery"]["cold_start_attempted"] is True
        state = "degraded" if degraded else "ready"
        assert doc["shared_runtime"]["state"] == state
        [child] = children
        record = lockfile.read_lockfile().value
        assert record is not None and record.pid == child.pid
        discovery = lockfile.LOCKFILE_PATH.read_bytes()
        assert set(json.loads(discovery)) == {
            "pid",
            "port",
            "host",
            "version",
            "started_at",
            "config_path",
        }
        assert read_runtime_events().value.events[-1].kind == "recovery_succeeded"

        assert doctor_command(credential_file=operator, **opts).is_ok
        ready = json.loads(capsys.readouterr().out)
        assert ready["recovery"]["already_ready"] == (not degraded)
        assert not ready["recovery"]["cold_start_attempted"]
        assert ready["recovery"]["events_appended"] == ["recovery_probe"]
        assert status_command(
            json_output=True, probe=True, credential_file=operator
        ).is_ok
        status = json.loads(capsys.readouterr().out)
        assert status["observation"] == "available"
        assert status["state"] == state
        assert status_command(probe=True, credential_file=operator).is_ok
        human = capsys.readouterr().out
        assert f"state: {state}" in human and "active connections: 0" in human
        if degraded:
            assert status["degraded_reason"] and status["degraded_reason"] in human
            assert "increase timeout" not in human.lower()
        assert status["active_connections"] == 0 and status["connections"] == []
        assert status["profile_count"] == 1
        assert query_operator_clients(credential_file=operator).value == []
        audit = query_operator_audit(credential_file=operator, limit=1).value
        assert (
            audit is not None
            and not audit.entries
            and not audit.has_more
            and audit.next_cursor is None
        )

        async def exercise_data_session():
            async with (
                asyncio.timeout(5),
                httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {data.read_text().strip()}"},
                    trust_env=False,
                ) as client,
            ):
                async with (
                    streamable_http_client(
                        f"http://127.0.0.1:{record.port}/mcp",
                        http_client=client,
                    ) as (incoming, outgoing, _),
                    ClientSession(incoming, outgoing) as session,
                ):
                    await session.initialize()
                    live = await asyncio.to_thread(
                        query_remote_state, credential_file=operator
                    )
                    assert live.value is not None and live.value.active_connections == 1
                    [session_row] = live.value.connections
                    assert session_row.profile_id == "dev"
                    assert session_row.grant_expires_at is not None
                    assert session_row.in_flight == 0
                    assert (
                        await asyncio.to_thread(
                            query_operator_clients, credential_file=operator
                        )
                        == empty_history
                    )
                    for _ in range(2):
                        with pytest.raises(McpError, match="Tool unavailable"):
                            await session.call_tool("not-configured", {})

        empty_history = query_operator_clients(credential_file=operator)
        asyncio.run(exercise_data_session())
        first = query_operator_audit(credential_file=operator, limit=1)
        assert first.value is not None, first.error
        assert first.value.has_more and first.value.next_cursor is not None
        second = query_operator_audit(
            credential_file=operator, limit=1, cursor=first.value.next_cursor
        )
        assert second.value is not None, second.error
        assert not second.value.has_more and second.value.next_cursor is None
        left, right = first.value.entries[0], second.value.entries[0]
        assert left.call_id != right.call_id
        assert left.outcome == right.outcome == "not_sent"
        projection = query_operator_projection(
            credential_file=operator, group_by="profile"
        ).value
        assert projection is not None
        assert projection.state == ("unavailable" if degraded else "empty")
        if degraded:
            assert projection.totals is None and projection.entries is None
        else:
            assert projection.totals is not None and projection.totals.count == 0
        assert (
            query_remote_state(credential_file=data).error == OperatorQueryError.DENIED
        )
        assert doctor_command(credential_file=data, **opts).is_ok
        denied = json.loads(capsys.readouterr().out)
        assert denied["observation"] == "unauthorized"
        assert not denied["recovery"]["cold_start_attempted"]
        other_config = config.with_name("other.yaml")
        other_config.write_bytes(config.read_bytes())
        assert doctor_command(
            recover=True,
            json_output=True,
            credential_file=operator,
            config_path=str(other_config),
        ).is_ok
        conflict = json.loads(capsys.readouterr().out)
        assert conflict["recovery"]["error"].startswith("LOCKFILE_CONFIG_MISMATCH:")
        assert not conflict["recovery"]["cold_start_attempted"]
        assert len(children) == 1 and child.poll() is None
        assert lockfile.LOCKFILE_PATH.read_bytes() == discovery
        assert all(
            file.read_text().strip().encode() not in discovery
            for file in credentials.values()
        )

        assert stop_cmd.stop_command().is_ok
        assert child.wait(timeout=5) == 0
        assert not lockfile.LOCKFILE_PATH.exists()
    finally:
        for child in children + ([predecessor] if predecessor is not None else []):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        assert all(child.poll() is not None for child in children)
