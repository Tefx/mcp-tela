"""The real admission signal, not status code alone, authorizes waiting."""

import asyncio
from pathlib import Path

from test_gateway import configuration, mounted, request

from tela.shell.gateway import (
    gateway_converge_startup,
    gateway_prepare_startup,
    gateway_shutdown,
)
from tela.shell.gateway_lifecycle import read_lifecycle_status_facts
from tela.shell.mcp_admission_contract import is_warming_admission_body


def test_audit_init_failure_never_publishes_ready_or_admits_mcp(tmp_path: Path) -> None:
    config = configuration(tmp_path)
    config.servers.clear()
    invalid = tmp_path / "file"
    invalid.touch()
    config.audit.output = str(invalid / "audit.jsonl")
    try:
        result = asyncio.run(gateway_prepare_startup(config))
        assert result.error and result.error.startswith("AUDIT_INIT_ERROR:")
        assert not read_lifecycle_status_facts().snapshot.running
    finally:
        asyncio.run(gateway_shutdown())


def test_authenticated_warming_then_degraded_admission(tmp_path: Path) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        config.servers["local"].command = str(tmp_path / "absent")
        async with mounted(config, converge=False) as client:
            assert read_lifecycle_status_facts().state == "warming"
            assert (
                await client.post("/mcp", headers={"Authorization": "Bearer invalid"})
            ).status_code == 401
            warming = await client.post("/mcp")
            assert warming.status_code == 503 and is_warming_admission_body(
                warming.content
            )
            assert not read_lifecycle_status_facts().active_connections
            assert (await gateway_converge_startup()).is_ok
            facts = read_lifecycle_status_facts()
            assert facts.state == "degraded" and facts.degraded_reason
            assert "result" in await request(client, "initialize")

    asyncio.run(run())


def test_ready_without_providers_and_failed_opening_cleanup(tmp_path: Path) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        config.servers.clear()
        async with mounted(config) as client:
            assert read_lifecycle_status_facts().state == "ready"
            rejected = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert rejected.status_code == 400
            malformed = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            assert malformed.status_code == 400
            assert not read_lifecycle_status_facts().active_connections
            assert "result" in await request(client, "initialize")

    asyncio.run(run())
