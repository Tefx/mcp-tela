"""The real admission signal, not status code alone, authorizes waiting."""

import asyncio
import json
from cProfile import Profile
from pathlib import Path

import pytest
from mcp import types
from test_gateway import configuration, mounted, request

from tela.shell import downstream, gateway_runtime, reload
from tela.shell.downstream_registry import DownstreamRegistry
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
            with Profile() as admission:
                warming = await client.post("/mcp")
            operator_reads = {
                read_lifecycle_status_facts.__code__,
                gateway_runtime.get_runtime_status_snapshot.__code__,
                gateway_runtime.get_runtime_config.__code__,
                gateway_runtime.get_runtime_connections_snapshot.__code__,
                DownstreamRegistry.get_all_tools.__code__,
            }
            assert operator_reads.isdisjoint(
                entry.code for entry in admission.getstats()
            )
            assert warming.status_code == 503 and is_warming_admission_body(
                warming.content
            )
            assert not read_lifecycle_status_facts().active_connections
            assert (await gateway_converge_startup()).is_ok
            facts = read_lifecycle_status_facts()
            assert facts.state == "degraded" and facts.degraded_reason
            assert "result" in await request(client, "initialize")

    asyncio.run(run())


@pytest.mark.parametrize("terminal", ["conflict", "shutdown"])
def test_terminal_gateway_teardown_never_authorizes_mcp_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal: str
) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        if terminal == "conflict":
            config.servers["two"] = config.servers["local"].model_copy(
                update={"name": "two"}
            )
        async with mounted(config, converge=terminal == "shutdown") as client:
            disconnect = downstream.disconnect_all
            audit_write = reload.audit_write
            observed = []

            async def observe_admission() -> None:
                assert read_lifecycle_status_facts().state == "warming"
                unauthenticated = await client.post(
                    "/mcp", headers={"Authorization": "Bearer invalid"}
                )
                assert unauthenticated.status_code == 401
                observed.append(
                    await client.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "method": "initialize",
                            "id": 1,
                            "params": {
                                "protocolVersion": types.LATEST_PROTOCOL_VERSION,
                                "capabilities": {},
                                "clientInfo": {"name": "client", "version": "1"},
                            },
                        },
                    )
                )
                assert not gateway_runtime.get_session_registry_snapshot()

            async def observe_disconnect() -> None:
                assert not read_lifecycle_status_facts().snapshot.running
                await observe_admission()
                await disconnect()

            async def observe_audit(entry):
                await observe_admission()
                return await audit_write(entry)

            with monkeypatch.context() as patch:
                patch.setattr(downstream, "disconnect_all", observe_disconnect)
                if terminal == "conflict":
                    patch.setattr(reload, "audit_write", observe_audit)
                    result = await gateway_converge_startup()
                    assert result.error and result.error.startswith("TOOL_CONFLICT:")
                else:
                    await gateway_shutdown()
            assert len(observed) == (2 if terminal == "conflict" else 1)
            for response in observed:
                assert response.status_code == 503, response.text
                assert not is_warming_admission_body(response.content), response.text
                assert response.json()["error"].startswith("GATEWAY_NOT_STARTED:")
                assert "Mcp-Session-Id" not in response.headers
            for method in ("POST", "GET", "DELETE"):
                refused = await client.request(method, "/mcp")
                assert (
                    refused.status_code == 503 and refused.json() == observed[-1].json()
                )

        config.servers.pop("two", None)
        async with mounted(config, converge=False) as client:
            warming = await client.post("/mcp")
            assert warming.status_code == 503 and is_warming_admission_body(
                warming.content
            )

    asyncio.run(run())


def test_shutdown_fences_an_opening_post_waiting_for_its_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        config.servers.clear()
        async with mounted(config) as client, asyncio.timeout(3):
            reading = asyncio.Event()
            release = asyncio.Event()

            async def body():
                reading.set()
                await release.wait()
                yield json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "initialize",
                        "id": 1,
                        "params": {
                            "protocolVersion": types.LATEST_PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {"name": "client", "version": "1"},
                        },
                    }
                ).encode()

            disconnect = downstream.disconnect_all
            async with asyncio.TaskGroup() as tasks:
                opening = tasks.create_task(
                    client.post(
                        "/mcp",
                        content=body(),
                        headers={"Content-Type": "application/json"},
                    )
                )
                await reading.wait()

                async def observe_disconnect() -> None:
                    release.set()
                    refused = await opening
                    assert refused.status_code == 503, refused.text
                    assert refused.json()["error"].startswith("GATEWAY_NOT_STARTED:")
                    assert not gateway_runtime.get_session_registry_snapshot()
                    await disconnect()

                with monkeypatch.context() as patch:
                    patch.setattr(downstream, "disconnect_all", observe_disconnect)
                    await gateway_shutdown()

    asyncio.run(run())


def test_ready_without_providers_and_failed_opening_cleanup(tmp_path: Path) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        config.servers.clear()
        async with mounted(config) as client:
            assert read_lifecycle_status_facts().state == "ready"
            assert (
                await gateway_prepare_startup(config)
            ).error == "Gateway already running"
            duplicate = await gateway_converge_startup()
            assert duplicate.error and duplicate.error.startswith(
                "STARTUP_NOT_PREPARED:"
            )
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
