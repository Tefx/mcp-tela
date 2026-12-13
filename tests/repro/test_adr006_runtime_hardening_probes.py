"""R42/R13, config removal, healthy-neighbor liveness, and installed SDK proofs."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from importlib.metadata import distribution
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams

from tela.core.models import ServerConfig
from tela.shell import (
    _downstream_recovery as recovery,
    downstream as pool,
    downstream_clients,
)


def test_installed_mcp_sdk_authority_and_stdio_behavior():
    sdk = distribution("mcp")
    assert sdk.metadata["Name"] == "mcp"
    assert Path(sdk.locate_file("mcp/client/session.py")).samefile(
        sys.modules[ClientSession.__module__].__file__
    )
    fixture = (
        Path(__file__).resolve().parents[1] / "fixtures" / "fastmcp_stdio_server.py"
    )

    async def run():
        async with stdio_client(
            StdioServerParameters(command=sys.executable, args=[str(fixture)])
        ) as streams:
            async with ClientSession(*streams) as session:
                initialized = await session.initialize()
                assert initialized.serverInfo.name == "tela-test-stdio"
                assert "ping" in {
                    tool.name for tool in (await session.list_tools()).tools
                }
                result = await session.call_tool("ping", {})
                assert not result.isError and result.structuredContent == {
                    "result": "pong"
                }

    asyncio.run(run())


@pytest.mark.parametrize(
    "action", ["remove", "replace", "disconnect", "complete", "timeout"]
)
def test_r42_r13_lock_scope_and_healthy_neighbor_during_recovery(
    tmp_path, monkeypatch, action
):
    """Use real SDK requests; observe before/after an actual blocked tools/list.

    One shared recovery task per provider replaces the old lock + waiter map.
    R42 requires that entry and its candidate to be gone on removal/shutdown.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    opens = []
    exits = []
    requests = []
    lock_states = []
    if action == "timeout":
        monkeypatch.setattr(recovery, "_RECOVERY_TIMEOUT_SECONDS", 0.25)

    @asynccontextmanager
    async def transport(params):
        name = params.command
        opens.append(name)
        lock_states.append(pool._registry_lock.locked())
        if name == "bad" and opens.count(name) == 1:
            raise ConnectionError("initially unavailable")
        server = Server(name)

        @server.list_tools()
        async def tools():
            lock_states.append(pool._registry_lock.locked())
            if name == "bad":
                entered.set()
                await release.wait()
            return [types.Tool(name=name, inputSchema={})]

        @server.call_tool()
        async def call(tool, arguments):
            requests.append(tool)
            return [types.TextContent(type="text", text=name)]

        async with create_client_server_memory_streams() as (local, remote):
            async with anyio.create_task_group() as group:
                group.start_soon(
                    server.run, *remote, server.create_initialization_options()
                )
                try:
                    yield local
                finally:
                    exits.append(name)
                    lock_states.append(pool._registry_lock.locked())
                    group.cancel_scope.cancel()

    monkeypatch.setattr(downstream_clients, "stdio_client", transport)
    configs = {name: ServerConfig(name=name, command=name) for name in ("good", "bad")}

    async def run():
        try:
            assert (await pool.connect_all(configs)).is_ok
            assert pool.get_connected_server_names() == {"good"}
            async with asyncio.timeout(3):
                first = asyncio.create_task(pool.call_tool("bad", "bad", {}))
                await entered.wait()
                waiter = asyncio.create_task(pool.call_tool("bad", "bad", {}))
                await asyncio.sleep(0)
                assert len(recovery._recoveries) == 1 and opens.count("bad") == 2
                assert not pool._registry_lock.locked()
                async with pool._registry_lock:
                    assert pool.get_tool_server("good") == "good"
                healthy = await pool.call_tool("good", "good", {})
                assert healthy.value["content"][0]["text"] == "good"
                assert not first.done() and not waiter.done()
                assert (await pool.re_enumerate("good")).is_ok
                if action == "disconnect":
                    await pool.disconnect_all()
                elif action == "remove":
                    assert (await pool.connect_all({"good": configs["good"]})).is_ok
                elif action == "replace":
                    assert (
                        await pool.connect_all(
                            {**configs, "bad": ServerConfig(name="bad", command="new")}
                        )
                    ).is_ok
                elif action == "complete":
                    release.set()
                if action == "timeout":
                    await asyncio.gather(*recovery._recoveries.values())
                results = await asyncio.gather(first, waiter)
                assert not recovery._recoveries
                assert requests == ["good"]
                assert not any(lock_states)
                for result in results:
                    assert result.error.code == "DOWNSTREAM_UNAVAILABLE"
                    details = result.error.details
                    assert (
                        details["server_name"] == "bad"
                        and details["dispatch"] == "not_sent"
                    )
                    assert (
                        details["recovery_attempted"] and details["recovery_eligible"]
                    )
                    assert details["config_missing"] is (
                        action in {"remove", "disconnect"}
                    )
                    if action == "timeout":
                        assert details["recovery_stage"] == "recovery_timeout"
                assert opens.count("bad") == 2
                assert (pool.get_tool_server("bad") == "bad") is (action == "complete")
                if action != "complete":
                    assert exits.count("bad") == 1
                if action == "replace":
                    assert pool.get_tool_server("new") == "bad"
                    assert (await pool.call_tool("bad", "new", {})).is_ok
                if action == "disconnect":
                    assert (
                        not pool.get_all_tools()
                        and not pool.get_connected_server_names()
                    )
        finally:
            release.set()
            await pool.disconnect_all()

    asyncio.run(run())
