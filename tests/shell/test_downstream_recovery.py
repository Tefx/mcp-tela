"""Transport loss, ordered catalog updates and call settlement on SDK sessions."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp import ClientSession, types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams

from tela.core.catalog import verify_tool_binding
from tela.core.models import ServerConfig
from tela.shell import downstream as pool, downstream_clients


@pytest.fixture
def endpoints(tmp_path, monkeypatch):
    """Create an SDK server for each connection and expose its transport to the test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    openings = []
    closed = []
    servers = {}

    @asynccontextmanager
    async def transport(params):
        name = params.command
        openings.append(name)
        async with create_client_server_memory_streams() as (local, remote):
            server = servers[name](openings.count(name), remote[1])
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(
                    server.run, *remote, server.create_initialization_options()
                )
                try:
                    yield local
                finally:
                    closed.append(name)
                    tasks.cancel_scope.cancel()

    monkeypatch.setattr(downstream_clients, "stdio_client", transport)
    return servers, openings, closed


@pytest.mark.parametrize("after_loss", ["success", "conflict", "cycle", "error"])
def test_recovery_and_notification_paginate_once_and_never_replay(
    endpoints, after_loss, caplog
):
    servers, openings, closed = endpoints
    calls, pages, notifications = [], [], []
    caplog.set_level("INFO")

    def peer(connection, stream):
        server = Server("peer")

        @server.list_tools()
        async def tools():
            return [types.Tool(name="reserved", inputSchema={})]

        return server

    def provider(connection, stream):
        server = Server("test", instructions="old" if connection == 1 else None)
        title = "original"

        @server.list_tools()
        async def listing(request: types.ListToolsRequest):
            cursor = request.params.cursor if request.params else None
            pages.append((connection, cursor))
            if cursor is None:
                return types.ListToolsResult(
                    tools=[types.Tool(name="first", inputSchema={})], nextCursor="next"
                )
            if connection > 1:
                if after_loss == "error":
                    raise ValueError("secret provider exception")
                if after_loss == "cycle":
                    return types.ListToolsResult(tools=[], nextCursor="next")
                if after_loss == "conflict":
                    return types.ListToolsResult(
                        tools=[types.Tool(name="reserved", inputSchema={})]
                    )
            return types.ListToolsResult(
                tools=[types.Tool(name="last", inputSchema={}, title=title)]
            )

        @server.call_tool()
        async def call(name, arguments):
            nonlocal title
            calls.append((connection, name))
            if arguments.get("change"):
                title = "updated"
                await server.request_context.session.send_tool_list_changed()
            if arguments.get("lose"):
                await stream.aclose()
                await asyncio.Event().wait()
            return [types.TextContent(type="text", text="done")]

        return server

    servers.update(test=provider, peer=peer)
    changed = asyncio.Event()

    async def observer():
        notifications.append(pool.get_registry().get_tool("last"))
        changed.set()
        raise OSError("observer unavailable")

    async def run():
        pool.set_change_callback(observer)
        try:
            configs = {name: ServerConfig(name=name, command=name) for name in servers}
            assert (await pool.connect_all(configs)).is_ok
            original = pool.get_registry().get_tool("last")
            assert original.title == "original" and pool.get_server_instructions() == {
                "test": "old"
            }
            async with asyncio.timeout(3):
                assert (await pool.call_tool("test", "last", {"change": True})).is_ok
                await changed.wait()
                updated = pool.get_registry().get_tool("last")
                assert (
                    updated.title == "updated"
                    and updated.target_revision == original.target_revision
                )
                assert not verify_tool_binding(original, updated)
                lost = await pool.call_tool(
                    "test", "last", {"lose": True}, discovered=updated
                )
            assert (
                lost.error.code == "DOWNSTREAM_UNAVAILABLE"
                and lost.error.details["dispatch"] == "unknown"
            )
            assert pages == [(1, None), (1, "next")] * 2 + [(2, None), (2, "next")]
            assert calls == [(1, "last"), (1, "last")]
            assert openings.count("test") == 2 and openings.count("peer") == 1
            assert (
                pool.get_tool_server("reserved") == "peer"
                and not pool.get_server_instructions()
            )
            assert notifications[:2] == [updated, None]
            if after_loss == "success":
                fresh = pool.get_registry().get_tool("last")
                assert fresh.target_revision != updated.target_revision
                assert notifications == [updated, None, fresh]
                assert lost.error.details["recovery_stage"] == "reconnect_succeeded"
                assert (
                    await pool.call_tool("test", "last", {}, discovered=fresh)
                ).is_ok
                assert calls[-1] == (2, "last")
                assert "downstream_recovery_succeeded" in caplog.text
            else:
                assert pool.get_connected_server_names() == {"peer"}
                assert not pool.get_tool_server("first") and not pool.get_tool_server(
                    "last"
                )
                assert (
                    pool.get_downstream_startup_snapshot().failed_servers["test"].phase
                    == "tools_list"
                )
                assert closed.count("test") == 2
                if after_loss == "conflict":
                    assert (
                        lost.error.details["recovery_stage"] == "convergence_rejected"
                    )
                    assert "downstream_recovery_rejected" in caplog.text
            assert "secret provider exception" not in str(lost.error)
        finally:
            pool.set_change_callback(None)
            await pool.disconnect_all()

    asyncio.run(run())


def test_application_error_and_tool_owned_metadata_survive_recovery_boundary(
    endpoints, monkeypatch
):
    servers, openings, _ = endpoints
    seen = []

    def provider(connection, stream):
        server = Server("test")

        @server.list_tools()
        async def tools():
            return [
                types.Tool(
                    name="effect",
                    inputSchema={},
                    outputSchema={"required": ["missing"]},
                )
            ]

        @server.call_tool()
        async def call(name, arguments):
            seen.append(
                (arguments, server.request_context.meta.model_dump(exclude_unset=True))
            )
            return types.CallToolResult.model_validate(
                {
                    "isError": True,
                    "content": [{"type": "text", "text": "provider validation failed"}],
                    "structuredContent": {"valid": False, "nestedNull": None},
                    "_meta": {"trace": "downstream", "metaNull": None},
                }
            )

        return server

    # SDK server serialization omits null model extras. Exercise the client
    # boundary for providers that explicitly return null extension fields too.
    class NullExtensions(ClientSession):
        async def send_request(self, request, *args, **kwargs):
            result = await super().send_request(request, *args, **kwargs)
            if isinstance(result, types.CallToolResult):
                result.vendorTop = None
                result.content[0].vendorNull = None
            return result

    monkeypatch.setattr(downstream_clients, "ClientSession", NullExtensions)
    servers["test"] = provider

    async def run():
        try:
            assert (
                await pool.connect_all(
                    {"test": ServerConfig(name="test", command="test")}
                )
            ).is_ok
            arguments = {"_meta": {"trace_id": "tool-owned", "extension": None}}
            meta = {"trace_id": "protocol-only", "progressToken": 1}
            result = await pool.call_tool("test", "effect", arguments, meta=meta)
            assert seen == [(arguments, {"trace_id": "protocol-only"})]
            assert openings == ["test"]
            assert result.value["isError"] is True
            assert result.value["content"][0]["text"] == "provider validation failed"
            assert result.value["structuredContent"] == {
                "valid": False,
                "nestedNull": None,
            }
            assert result.value["_meta"] == {"trace": "downstream", "metaNull": None}
            assert (
                result.value["vendorTop"]
                is result.value["content"][0]["vendorNull"]
                is None
            )
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


@pytest.mark.parametrize("payload", [None, {"value": "wrong type"}])
def test_output_contract_failure_reports_returned_without_reconnecting(
    endpoints, payload
):
    servers, openings, _ = endpoints

    def provider(connection, stream):
        server = Server("test")

        @server.list_tools()
        async def tools():
            return [
                types.Tool(
                    name="read",
                    inputSchema={},
                    outputSchema={
                        "type": "object",
                        "properties": {"value": {"type": "integer"}},
                    },
                )
            ]

        @server.call_tool()
        async def call(name, arguments):
            return types.CallToolResult(content=[], structuredContent=payload)

        return server

    servers["test"] = provider

    async def run():
        try:
            assert (
                await pool.connect_all(
                    {"test": ServerConfig(name="test", command="test")}
                )
            ).is_ok
            result = await pool.call_tool("test", "read", {})
            assert result.error.details["dispatch"] == "returned"
            assert not result.error.details["recovery_attempted"] and openings == [
                "test"
            ]
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_reused_connection_accepts_valid_events_but_retired_source_cannot_refresh_successor(
    endpoints,
):
    servers, openings, _ = endpoints
    gate, waiting, refreshed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    listings = []

    def create(source):
        def provider(connection, stream):
            server = Server(source)

            @server.list_tools()
            async def listing():
                listings.append(source)
                return [
                    types.Tool(
                        name="test",
                        inputSchema={},
                        title=f"{source}{listings.count(source)}",
                    )
                ]

            @server.call_tool()
            async def call(name, arguments):
                if arguments.get("hold"):
                    waiting.set()
                    await gate.wait()
                await server.request_context.session.send_tool_list_changed()
                return [types.TextContent(type="text", text=source)]

            return server

        return provider

    servers.update(old=create("old"), new=create("new"))

    async def notify():
        refreshed.set()

    async def run():
        pool.set_change_callback(notify)
        try:
            assert (
                await pool.connect_all({"p": ServerConfig(name="p", command="old")})
            ).is_ok
            assert (
                await pool.connect_all(
                    {"p": ServerConfig(name="p", command="old", tool_prefix="p_")}
                )
            ).is_ok
            async with asyncio.timeout(3):
                assert (await pool.call_tool("p", "test", {})).is_ok
                await refreshed.wait()
                assert pool.get_registry().get_tool("p_test").title == "old2"
                refreshed.clear()
                call = asyncio.create_task(pool.call_tool("p", "test", {"hold": True}))
                await waiting.wait()
                committed = asyncio.Event()
                swap = asyncio.create_task(
                    pool.connect_all(
                        {"p": ServerConfig(name="p", command="new")},
                        on_commit=committed.set,
                    )
                )
                await committed.wait()
                gate.set()
                assert (await call).value["content"][0]["text"] == "old"
                assert (await swap).is_ok
                assert pool.get_registry().get_tool("test").title == "new1"
                assert not refreshed.is_set() and openings == ["old", "new"]
                assert listings == ["old", "old", "new"]
        finally:
            pool.set_change_callback(None)
            await pool.disconnect_all()

    asyncio.run(run())
