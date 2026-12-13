"""Passive status and client history must not observe or mutate a gateway."""

import json
import os
import socket
import stat
import subprocess
from pathlib import Path

import pytest

from tela import __version__
from tela.cli import main
from tela.commands.status_cmd import status_command
from tela.core.classification import (
    AttachmentDisplayState,
    AttachmentRegistry,
    ClientAttachment,
    Recoverability,
    RuntimeState,
)
from tela.core.models import LockfileData
from tela.shell import lockfile
from tela.shell.adr008_registry_events import (
    attachment_registry_path,
    read_attachment_registry,
    read_runtime_events,
    write_attachment_registry,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / ".tela/gateway.lock")
    return tmp_path


def _publish():
    record = LockfileData(
        pid=os.getpid(),
        host="127.0.0.1",
        port=49152,
        version=__version__,
        started_at="2026-04-25T12:00:00Z",
        config_path="/tmp/tela.yaml",
    )
    result = lockfile.write_lockfile(record)
    assert result.is_ok, result.error


def _attachment():
    return ClientAttachment(
        client_id="client-1",
        client_kind="editor",
        display_state=AttachmentDisplayState.HEALTHY,
        runtime_state=RuntimeState.IDLE,
        recoverability=Recoverability.STALE,
        connected_at="2026-04-25T12:00:00Z",
        last_heartbeat="2026-04-25T12:01:00Z",
    )


def _tree(root: Path):
    return {
        path.relative_to(root): (
            stat.S_IMODE(path.stat().st_mode),
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("command", [["status"], ["status", "--clients"], ["doctor"]])
@pytest.mark.parametrize("seeded", [False, True])
@pytest.mark.parametrize("machine", [False, True])
def test_passive_cli_is_read_only(home, monkeypatch, capsys, command, seeded, machine):
    if seeded:
        _publish()
        assert write_attachment_registry(
            AttachmentRegistry(attachments=[_attachment()])
        ).is_ok
        # Make a would-be chmod observable as well as writes or creation.
        attachment_registry_path().chmod(0o640)
    before = _tree(home)

    def forbidden_connect(*_args, **_kwargs):
        pytest.fail("passive diagnostics attempted a network connection")

    run = subprocess.Popen

    def only_pid_observation(argv, *args, **kwargs):
        assert argv[:2] == ["ps", "-p"], f"unexpected process launch: {argv}"
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", forbidden_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden_connect)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden_connect)
    monkeypatch.setattr(subprocess, "Popen", only_pid_observation)
    assert main([*command, *(["--json"] if machine else [])]) == 0
    assert _tree(home) == before
    output = capsys.readouterr().out
    expected_runtime = "unknown" if seeded else "absent"
    if machine:
        payload = json.loads(output)
        assert payload["schema_version"] == 1
        assert payload["observation"] == "not_probed"
        assert payload["probe_performed"] is False
        assert payload["shared_runtime"] == {
            "state": expected_runtime,
            "lockfile": "present" if seeded else "missing",
            "pid": os.getpid() if seeded else None,
            "endpoint": "http://127.0.0.1:49152" if seeded else None,
            "degraded_reason": None,
            **(
                {"discovery_error": None if seeded else lockfile.LOCKFILE_MISSING}
                if command[0] == "doctor"
                else {}
            ),
        }
        if command[0] == "status":
            assert "connections" not in payload
            assert "active_connections" not in payload
            assert (
                "state" in payload["recoverability"]
                and payload["recoverability"]["recommendation"]
            )
            if "--clients" in command:
                assert payload["client_attachments_state"] == (
                    "available" if seeded else "empty"
                )
                assert len(payload["client_attachments"]) == int(seeded)
                if seeded:
                    [row] = payload["client_attachments"]
                    assert (
                        row["client_id"],
                        row["client_kind"],
                        row["display_state"],
                    ) == (
                        "client-1",
                        "editor",
                        "stale_candidate",
                    )
    else:
        assert (
            "cached runtime state only" in output
            and "No active probe was performed" in output
        )
        assert f"state: {expected_runtime}" in output
        if "--clients" in command:
            assert ("stale_candidate" if seeded else "empty") in output


def test_passive_cli_does_not_repair_or_trust_public_discovery(home, capsys):
    _publish()
    lockfile.LOCKFILE_PATH.parent.chmod(0o750)
    before = _tree(home)
    for command in (["status"], ["status", "--clients"], ["doctor"]):
        assert main([*command, "--json"]) == 0
        runtime = json.loads(capsys.readouterr().out)["shared_runtime"]
        assert runtime["lockfile"] == "unavailable"
        assert runtime["pid"] is runtime["endpoint"] is None
        assert _tree(home) == before


def test_legacy_diagnostics_are_not_current_history(home, capsys):
    state = home / ".tela"
    state.mkdir(mode=0o700)
    # 0.2.0 persisted bare model dumps, including these still-valid enum values.
    attachment = _attachment().model_dump(mode="json")
    (state / "client-attachments.json").write_text(
        json.dumps({"attachments": [attachment]})
    )
    event = {
        "kind": "provider_tools_list_completed",
        "client_id": "provider:legacy",
        "client_kind": "downstream_provider",
        "timestamp": "2026-04-25T12:01:00Z",
        "details": {"provider_name": "legacy", "phase": "tools_list", "tool_count": 1},
    }
    (state / "runtime-events.jsonl").write_text(json.dumps(event) + "\n")
    before = _tree(home)
    assert main(["status", "--clients", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert not status["client_attachments"]
    assert main(["doctor", "--json"]) == 0
    doctor = json.loads(capsys.readouterr().out)
    assert not doctor["client_attachments"]["count"]
    assert doctor["runtime_events"]["last_provider_startup_event"] is None
    assert not read_attachment_registry().value.attachments
    assert not read_runtime_events().value.events
    assert _tree(home) == before


def test_status_probe_and_clients_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["status", "--probe", "--clients"])
    assert exc.value.code == 2
    assert "--clients: not allowed with argument --probe" in capsys.readouterr().err


def test_status_probe_timeout_requires_probe(capsys):
    assert main(["status", "--probe-timeout", "10"]) == 1
    error = capsys.readouterr().err
    assert "INVALID_ARGUMENT: --probe-timeout" in error
    assert "require --probe" in error


def test_corrupt_client_registry_is_unavailable_not_empty(home, capsys):
    path = attachment_registry_path()
    path.parent.mkdir()
    path.write_bytes(b"invalid json")
    assert status_command(json_output=True, clients=True).is_ok
    payload = json.loads(capsys.readouterr().out)
    assert payload["client_attachments_state"] == "unavailable"
    assert "ATTACHMENT_REGISTRY_PARSE_ERROR" in payload["registry_parse_error"]
    assert status_command(clients=True).is_ok
    assert "unavailable" in capsys.readouterr().out
    assert path.read_bytes() == b"invalid json"


def test_stale_discovery_is_not_removed_by_explicit_probe(home, capsys):
    _publish()
    data = lockfile.read_lockfile().value
    assert data is not None
    # An unrepresentable OS PID cannot name a live local process.
    dead_record = data.model_copy(update={"pid": 2**70}).model_dump_json()
    lockfile.LOCKFILE_PATH.write_text(dead_record)
    assert status_command(json_output=True, probe=True).is_ok
    payload = json.loads(capsys.readouterr().out)
    assert (
        payload["shared_runtime"]["state"]
        == payload["shared_runtime"]["lockfile"]
        == "stale"
    )
    assert payload["observation"] == "unavailable"
    assert lockfile.LOCKFILE_PATH.read_text() == dead_record
    assert not (home / ".tela/startup.lock").exists()
