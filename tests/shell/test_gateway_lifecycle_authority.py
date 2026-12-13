"""The admission and HTTP status adapters share the live lifecycle facts."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest

from tela.core.models import CredentialRole, ServerConfig, TelaConfig, VerifiedGrant
from tela.shell.downstream import DownstreamStartupSnapshot, ProviderStartupFailure
from tela.shell import gateway_lifecycle as lifecycle, gateway_runtime as runtime
from tela.shell.http_routes import handle_operator_probe, handle_status


@pytest.mark.parametrize(
    ("connected", "failed", "starting", "state", "reason", "observation"),
    [
        (True, False, False, "ready", None, "available"),
        (
            False,
            True,
            False,
            "degraded",
            "provider_tools_list_timeout:fs",
            "unavailable",
        ),
        (False, False, True, "warming", None, "not_probed"),
    ],
)
def test_lifecycle_authority(
    monkeypatch, connected, failed, starting, state, reason, observation
):
    provider = ServerConfig(name="fs", command="unused")
    saved = runtime.get_runtime_status_snapshot()
    runtime.set_runtime_config(TelaConfig(servers={"fs": provider}))
    runtime.set_runtime_running(True)
    runtime.set_runtime_total_tool_calls(7)
    monkeypatch.setattr(
        lifecycle, "get_all_tools", lambda: {"fs": []} if connected else {}
    )
    startup = DownstreamStartupSnapshot(
        attempted_servers=("fs",),
        successful_servers=("fs",) if connected else (),
        failed_servers={
            "fs": ProviderStartupFailure("fs", "tools_list", "timeout", True)
        }
        if failed
        else {},
        in_progress_servers=("fs",) if starting else (),
        complete=not starting,
        degraded_reason=reason,
    )
    monkeypatch.setattr(lifecycle, "get_downstream_startup_snapshot", lambda: startup)
    operator = VerifiedGrant(
        role=CredentialRole.OPERATOR,
        grant_id="operator",
        grant_digest="digest",
        subject="alice",
        audience="gateway",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    try:
        facts = lifecycle.get_lifecycle_status_facts().value
        status = handle_status(grant=operator).value
        probe = handle_operator_probe(grant=operator).value
        assert status.state == probe.state == facts.state == state
        assert (
            status.degraded_reason
            == probe.degraded_reason
            == facts.degraded_reason
            == reason
        )
        assert (
            status.inventory
            == probe.inventory
            == facts.inventory
            == {"fs": observation}
        )
        assert (
            status.connected_servers
            == list(facts.connected_servers)
            == (["fs"] if connected else [])
        )
        assert status.server_count == facts.server_count == 1
        assert status.total_tool_calls == facts.total_tool_calls == 7
        assert (
            status.active_connections
            == probe.active_connections
            == facts.active_connections
        )
        assert asdict(probe)["connections"] == status.model_dump()["connections"]
    finally:
        runtime.set_runtime_config(saved.config)
        runtime.set_runtime_running(saved.running)
        runtime.set_runtime_total_tool_calls(saved.total_tool_calls)
