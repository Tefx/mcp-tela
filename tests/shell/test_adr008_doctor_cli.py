"""Doctor diagnostics keep cached observations and recovery outcomes separate."""

import json
import os
from datetime import UTC, datetime

import pytest

from tela.cli import main
from tela.commands.doctor_cmd import doctor_command
from tela.core.classification import (
    AttachmentDisplayState,
    ClientAttachment,
    Recoverability,
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeState,
)
from tela.shell import lockfile, startup_coordinator
from tela.shell.adr008_registry_events import (
    append_runtime_event,
    attachment_registry_path,
    runtime_events_path,
    upsert_client_attachment,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / ".tela/gateway.lock")
    monkeypatch.setattr(
        startup_coordinator, "STARTUP_LOCK_DIR", lockfile.LOCKFILE_PATH.parent
    )
    return tmp_path


@pytest.mark.parametrize("flag", ["--probe-timeout", "--recover-timeout"])
def test_doctor_timeout_requires_recover(capsys, flag):
    assert main(["doctor", flag, "1"]) == 1
    assert "require --recover" in capsys.readouterr().err


def test_doctor_absence_is_not_launch_authority(home, capsys):
    assert doctor_command(json_output=True, recover=True).is_ok
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["shared_runtime"]["state"] == "absent"
    assert parsed["observation"] == "unauthorized"
    assert parsed["probe_performed"] is False
    assert parsed["recovery"]["cold_start_attempted"] is False
    assert parsed["recovery"]["events_appended"] == ["recovery_failed"]
    assert not lockfile.LOCKFILE_PATH.exists()
    assert not (home / ".tela/startup.lock").exists()


def test_doctor_corrupt_discovery_is_preserved(home, capsys):
    lockfile.LOCKFILE_PATH.parent.mkdir()
    body = b'{"token":"retired-secret"}'
    lockfile.LOCKFILE_PATH.write_bytes(body)
    assert doctor_command(json_output=True, recover=True).is_ok
    output = capsys.readouterr().out
    assert "retired-secret" not in output
    parsed = json.loads(output)
    assert parsed["shared_runtime"]["lockfile"] == "unavailable"
    assert parsed["observation"] == "unavailable"
    assert not parsed["recovery"]["cold_start_attempted"]
    assert lockfile.LOCKFILE_PATH.read_bytes() == body
    assert not (home / ".tela/startup.lock").exists()


def test_doctor_json_reports_malformed_registry_and_last_events(home, capsys):
    registry = attachment_registry_path()
    registry.parent.mkdir()
    registry.write_text("{ broken")
    for kind, details in (
        (RuntimeEventKind.CLIENT_PROVIDER_EXIT, {"exit_code": 1}),
        (
            RuntimeEventKind.PROVIDER_TIMEOUT,
            {"provider_name": "slow", "phase": "tools_list"},
        ),
    ):
        assert append_runtime_event(
            RuntimeEvent(
                kind=kind,
                client_id="client-1",
                client_kind="editor",
                timestamp="2026-04-25T12:00:00Z",
                details=details,
            )
        ).is_ok
    with runtime_events_path().open("a") as journal:
        journal.write("not-json\n")
    assert doctor_command(json_output=True).is_ok
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["client_attachments"]["state"] == "unavailable"
    assert parsed["client_attachments"]["count"] is None
    assert (
        "ATTACHMENT_REGISTRY_PARSE_ERROR"
        in parsed["client_attachments"]["registry_parse_error"]
    )
    assert (
        parsed["runtime_events"]["last_provider_exit"]["kind"] == "client_provider_exit"
    )
    assert (
        parsed["runtime_events"]["last_provider_startup_event"]["kind"]
        == "provider_timeout"
    )
    assert (
        parsed["runtime_events"]["last_provider_startup_event"]["details"][
            "provider_name"
        ]
        == "slow"
    )
    assert parsed["runtime_events"]["malformed_line_count"] == 1
    assert doctor_command().is_ok
    output = capsys.readouterr().out
    assert "provider_timeout" in output and "unavailable" in output


@pytest.mark.parametrize("recent", [False, True])
def test_doctor_never_treats_attachment_heartbeat_as_live_process(home, capsys, recent):
    assert upsert_client_attachment(
        ClientAttachment(
            client_id="client-active-history",
            client_kind="editor",
            display_state=AttachmentDisplayState.HEALTHY,
            runtime_state=RuntimeState.ACTIVE,
            recoverability=Recoverability.RECOVERABLE,
            connected_at="2020-01-01T00:00:00Z",
            last_heartbeat=datetime.now(UTC).isoformat()
            if recent
            else "2020-01-01T00:00:00Z",
        )
    ).is_ok
    path = attachment_registry_path()
    before = path.read_bytes()
    assert doctor_command(json_output=True).is_ok
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["shared_runtime"]["state"] == "absent"
    assert parsed["client_attachments"] == {
        "source": "cached_history",
        "state": "available",
        "count": 1,
        "registry_parse_error": None,
    }
    assert parsed["recovery"]["actions"] == []
    assert not runtime_events_path().exists()
    assert path.read_bytes() == before
    assert os.stat(path).st_mode & 0o777 == 0o600
