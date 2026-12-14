"""The admission and HTTP status adapters share the live lifecycle facts."""

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_gateway import configuration, mounted

from tela.core.models import CredentialRole, VerifiedGrant
from tela.shell import (
    downstream,
    gateway_lifecycle as lifecycle,
    gateway_runtime as runtime,
)
from tela.shell.http_routes import handle_operator_probe, handle_status


@pytest.mark.parametrize(
    ("provider", "state", "reason", "observation"),
    [
        ("published", "ready", None, "available"),
        ("empty", "ready", None, "available"),
        ("failed", "degraded", "provider_initialize_failed:local", "unavailable"),
        (
            "unpublished",
            "degraded",
            "startup_convergence_no_connected_providers",
            "unavailable",
        ),
        ("starting", "warming", None, "not_probed"),
    ],
)
def test_lifecycle_authority(
    tmp_path: Path, provider: str, state: str, reason: str | None, observation: str
) -> None:
    operator = VerifiedGrant(
        role=CredentialRole.OPERATOR,
        grant_id="operator",
        grant_digest="digest",
        subject="alice",
        audience="gateway",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )

    async def run() -> None:
        config = configuration(tmp_path)
        if provider == "failed":
            config.servers["local"].command = str(tmp_path / "absent")
        async with mounted(config, converge=provider != "starting"):
            runtime.set_runtime_total_tool_calls(7)
            if provider == "empty":
                downstream.get_registry().register("local", [])
            elif provider == "unpublished":
                # The transport still exists, but its inventory is no longer published.
                downstream.get_registry().unregister("local")
                assert downstream.get_connected_server_names() == {"local"}

            facts = lifecycle.read_lifecycle_status_facts()
            status = handle_status(grant=operator).value
            probe = handle_operator_probe(grant=operator).value
            assert status is not None and probe is not None
            assert status.state == probe.state == facts.state == state
            assert lifecycle.get_mcp_admission_state() == state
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
                == {"local": observation}
            )
            assert (
                status.connected_servers
                == list(facts.connected_servers)
                == (["local"] if observation == "available" else [])
            )
            assert status.server_count == facts.server_count == 1
            assert status.total_tool_calls == facts.total_tool_calls == 7
            assert (
                status.active_connections
                == probe.active_connections
                == facts.active_connections
            )
            assert asdict(probe)["connections"] == status.model_dump()["connections"]

    asyncio.run(run())
