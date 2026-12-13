"""Discovery is not lifecycle authority, even with a live local PID."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from starlette.testclient import TestClient

from tela import __version__
from tela.commands.status_cmd import status_command
from tela.core.models import LockfileData, ServerConfig, TelaConfig, VerifiedGrant
from tela.shell import lockfile
from tela.shell.gateway import (
    GatewayStartupConfig,
    create_gateway_app,
    gateway_converge_startup,
    gateway_prepare_startup,
    gateway_shutdown,
)
from tela.shell.gateway_lifecycle import read_lifecycle_status_facts
from tela.shell.http_auth import BearerAuthMiddleware, GrantVerifier
from tela.shell.http_routes import OperatorStatusResponse


@pytest.mark.parametrize("phase", ["warming", "ready", "degraded"])
def test_discovery_and_operator_readiness_have_distinct_authorities(
    tmp_path, monkeypatch, capsys, phase
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lockfile, "LOCKFILE_PATH", tmp_path / "gateway.lock")
    owner = LockfileData(
        pid=os.getpid(),
        port=49152,
        host="127.0.0.1",
        version=__version__,
        started_at="2026-04-25T12:00:00Z",
        config_path="/tmp/tela.yaml",
    )
    assert lockfile.write_lockfile(owner).is_ok
    stored = lockfile.LOCKFILE_PATH.read_bytes()
    assert set(json.loads(stored)) == {
        "pid",
        "port",
        "host",
        "version",
        "started_at",
        "config_path",
    }
    assert lockfile.read_lockfile().value == owner
    token = "truth-operator"
    grant = VerifiedGrant(
        grant_id="operator",
        grant_digest=sha256(token.encode()).hexdigest(),
        role="operator",
        audience="gateway",
        subject="alice",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    verifier = GrantVerifier(
        audience="gateway",
        lookup={grant.grant_digest: grant}.get,
        is_revoked=lambda _: False,
    )
    provider = ServerConfig(name="reports", command=str(tmp_path / "absent-provider"))
    config = TelaConfig(servers={"reports": provider} if phase != "ready" else {})

    async def prepare():
        prepared = await gateway_prepare_startup(config)
        assert prepared.is_ok, prepared.error
        if phase != "warming":
            converged = await gateway_converge_startup()
            assert converged.is_ok, converged.error

    try:
        asyncio.run(prepare())
        with TestClient(
            BearerAuthMiddleware(
                create_gateway_app(GatewayStartupConfig(), verifier),
                verifier=verifier,
            )
        ) as client:
            headers = {"Authorization": f"Bearer {token}"}
            status = client.get("/status", headers=headers)
            probe = client.get("/operator/probe", headers=headers)
            assert status.status_code == probe.status_code == 200
            model = OperatorStatusResponse.model_validate_json(
                status.content, strict=True
            )
            facts = read_lifecycle_status_facts()
            assert facts.state == model.state == probe.json()["state"] == phase
            assert model.inventory == probe.json()["inventory"] == facts.inventory
            expected = {
                "warming": {"reports": "not_probed"},
                "degraded": {"reports": "unavailable"},
                "ready": {},
            }
            assert model.inventory == expected[phase]
            assert (
                model.degraded_reason
                == probe.json()["degraded_reason"]
                == facts.degraded_reason
            )
            assert model.connected_servers == list(facts.connected_servers)
            assert set(status.json()).isdisjoint(
                {"pid", "host", "port", "started_at", "token"}
            )
            assert status_command(json_output=True).is_ok
            passive = json.loads(capsys.readouterr().out)
            assert passive["shared_runtime"]["state"] == "unknown"
            assert passive["shared_runtime"]["pid"] == os.getpid()
            assert passive["observation"] == "not_probed"
            assert "inventory" not in passive
            assert lockfile.LOCKFILE_PATH.read_bytes() == stored
    finally:
        asyncio.run(gateway_shutdown())
