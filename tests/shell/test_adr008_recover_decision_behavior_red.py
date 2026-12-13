"""Recovery is a local command, not an HTTP operation."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tela.cli import main
from tela.commands.doctor_cmd import doctor_command
from tela.commands.status_cmd import status_command
from tela.core.models import VerifiedGrant
from tela.shell import lockfile
from tela.shell.gateway import GatewayStartupConfig, create_gateway_app
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier


def test_remote_recovery_has_no_http_route():
    digest = sha256(b"operator").hexdigest()
    grant = VerifiedGrant(
        role="operator",
        grant_digest=digest,
        grant_id="operator",
        subject="alice",
        audience="gateway",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    verifier = GrantVerifier(
        audience="gateway", lookup={digest: grant}.get, is_revoked=lambda _: False
    )
    with TestClient(
        BearerAuthMiddleware(
            create_gateway_app(GatewayStartupConfig(), verifier),
            verifier=verifier,
        ),
        headers={"Authorization": "Bearer operator"},
    ) as client:
        assert client.post("/operator/recover").status_code == 404
        assert client.get("/operator/recover").status_code == 404
        assert client.post("/operator/probe").status_code == 405


def test_doctor_declines_explicit_remote_selection_before_discovery(monkeypatch, capsys):
    def forbidden():
        pytest.fail("remote recovery reached local discovery")

    monkeypatch.setattr(lockfile, "read_lockfile", forbidden)
    assert doctor_command(
        recover=True, server="https://id.example.com"
    ).error.startswith("LOCAL_ONLY:")
    assert main(["doctor", "--recover", "--server", "https://id.example.com"]) == 1
    assert "LOCAL_ONLY:" in capsys.readouterr().err


def test_absent_status_probe_does_not_create_discovery_or_attempt_recovery(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / ".tela/gateway.lock")
    assert status_command(probe=True, json_output=True).is_ok
    payload = json.loads(capsys.readouterr().out)
    assert payload["shared_runtime"]["state"] == "absent"
    assert payload["observation"] == "unavailable"
    assert not lockfile.LOCKFILE_PATH.parent.exists()


def test_doctor_parser_exposes_recover_flag(capsys):
    with pytest.raises(SystemExit, match="0"):
        main(["doctor", "--help"])
    assert "--recover" in capsys.readouterr().out


@pytest.mark.parametrize(
    "name,expected",
    [
        ("INTERFACES.md", "CLI-only recovery"),
        ("ADR-008-operator-recovery-exposure.md", "Branch B: CLI-only recovery"),
    ],
)
def test_docs_state_cli_only_recovery(name, expected):
    path = Path(__file__).resolve().parents[2] / "docs" / name
    assert expected in path.read_text(encoding="utf-8")
