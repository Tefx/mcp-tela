"""Publication, projection, and rollback against SDK servers on memory streams."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp import ClientSession, types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import ValidationError

from tela.core.catalog import CatalogTool, verify_tool_binding
from tela.core.config import validate_config
from tela.core.models import (
    Posture,
    ResolvedTool,
    ServerConfig,
    TelaConfig,
    ToolOverride,
)
from tela.shell import downstream as pool, downstream_clients
from tela.shell.config_loader import load_config
from tela.shell.downstream_registry import DownstreamRegistry


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
def hosts(monkeypatch):
    servers: dict[str, Server] = {}
    opened = []
    closed = []

    @asynccontextmanager
    async def endpoint(params):
        owner = asyncio.current_task()
        opened.append((params, owner))
        server = servers[params.command]
        async with create_client_server_memory_streams() as (client, remote):
            async with anyio.create_task_group() as group:
                group.start_soon(
                    server.run, *remote, server.create_initialization_options()
                )
                try:
                    yield client
                finally:
                    closed.append((params.command, asyncio.current_task() is owner))
                    group.cancel_scope.cancel()

    monkeypatch.setattr(downstream_clients, "stdio_client", endpoint)
    return servers, opened, closed


def provider(*names: str) -> Server:
    server = Server("local")

    @server.list_tools()
    async def tools():
        return [types.Tool(name=name, inputSchema={}) for name in names]

    @server.call_tool()
    async def call(name, arguments):
        return [types.TextContent(type="text", text=name)]

    return server


@pytest.mark.parametrize("posture", list(Posture))
def test_server_and_tool_model_shapes(posture):
    config = ServerConfig(name="disk", command="cmd", default_posture=posture)
    assert config.url is None and config.args == [] and config.env == {}
    assert config.default_posture is posture
    assert ServerConfig(name="disk", command="cmd").default_posture is Posture.NONE
    tool = ResolvedTool(name="read", server_name="disk", family="storage")
    assert tool.posture is None and tool.schema_ == {}
    with pytest.raises(ValidationError):
        ServerConfig(name="disk", transport="ftp", url="https://example.com")


@pytest.mark.parametrize(
    "options,code",
    [
        (
            {"url": "http://localhost/mcp", "command": "cmd"},
            "SERVER_AMBIGUOUS_TRANSPORT",
        ),
        ({}, "SERVER_MISSING_TRANSPORT"),
        ({"command": "cmd", "transport": "sse"}, "SERVER_REMOTE_TRANSPORT_WITH_STDIO"),
        (
            {"command": "cmd", "headers": {"X-Key": "value"}},
            "SERVER_HEADERS_WITH_STDIO",
        ),
    ],
)
def test_reject_transport_before_open(options, code, hosts):
    servers = {
        "ok": ServerConfig(name="ok", command="ok"),
        "bad": ServerConfig(name="bad", **options),
    }
    (error,) = validate_config(TelaConfig(servers=servers))
    assert error.code == code and "'bad'" in error.message
    result = asyncio.run(pool.connect_all(servers))
    assert code in result.error and not hosts[1]


def test_transport_validation_via_load_config_path(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text('version: "0.3.0"\nservers:\n  bad: {}\nprofiles:\n  dev: {}\n')
    assert "SERVER_MISSING_TRANSPORT" in load_config(path).error


@pytest.mark.parametrize("unlink", [False, True])
def test_stdio_cwd_args_env_and_empty_inventory(unlink, monkeypatch, tmp_path, hosts):
    servers, opened, closed = hosts
    servers["./server"] = provider()
    config = ServerConfig(
        name="local", command="./server", args=["./data"], env={"MODE": "prod"}
    )
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    if unlink:
        cwd.rmdir()

    async def run():
        try:
            assert (await pool.connect_all({"local": config})).is_ok
            assert pool.get_all_tools() == {"local": []}
            assert pool.get_connected_server_names() == {"local"}
            params, _ = opened[0]
            assert params.args == config.args and params.env == config.env
            assert params.cwd == (str(tmp_path.resolve()) if unlink else None)
            assert (await pool.connect_all({})).is_ok
            assert not pool.get_all_tools()
            assert closed == [("./server", True)]
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_paginated_catalog_refresh_projection_and_registry_snapshot(hosts):
    servers, opened, closed = hosts
    server = servers["local"] = Server("local")
    cursors = []
    raw = {
        "name": "read",
        "inputSchema": {"type": "object"},
        "title": "Read",
        "description": "Use `write`",
        "outputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
        "_meta": {"labels": ["one"]},
        "icons": [{"src": "https://example.com/icon"}],
        "x-extra": {"flag": True},
    }

    @server.list_tools()
    async def tools(request: types.ListToolsRequest):
        cursor = request.params.cursor if request.params else None
        cursors.append(cursor)
        if cursor is None:
            return types.ListToolsResult(
                tools=[types.Tool.model_validate(raw)], nextCursor="opaque"
            )
        return types.ListToolsResult(
            tools=[
                types.Tool(name="write", inputSchema={}),
                types.Tool(name="blocked", inputSchema={}),
                types.Tool(name="unknown", inputSchema={}),
                types.Tool(
                    name="erase",
                    inputSchema={},
                    annotations=types.ToolAnnotations(destructiveHint=True),
                ),
            ]
        )

    config = ServerConfig(
        name="fs",
        command="local",
        tool_prefix="f_",
        rewrite_descriptions=True,
        family="storage",
        exclude_tools=["blocked"],
        tool_overrides={
            "write": ToolOverride(family="special", posture=Posture.READ_WRITE)
        },
    )

    async def run():
        try:
            assert (await pool.connect_all({"fs": config})).is_ok
            registry = pool.get_registry()
            read = registry.get_tool("f_read")
            assert isinstance(read, CatalogTool) and read.target_revision
            assert read.mcp_definition() == {
                **raw,
                "name": "f_read",
                "description": "Use `f_write`",
            }
            assert read.raw_name == "read" and read.family == "storage"
            assert read.posture == Posture.READ_ONLY
            assert registry.get_tool("f_write").family == "special"
            assert registry.get_tool("f_write").posture == Posture.READ_WRITE
            assert registry.get_tool("f_unknown").posture is None
            assert registry.get_tool("f_erase").posture == Posture.DESTRUCTIVE
            assert pool.get_tool_server("f_blocked") is None
            assert pool.get_tool_server("read") is None
            snap = registry.snapshot()
            raw["title"] = "Updated"
            result = await pool.re_enumerate("fs")
            assert result.is_ok and len(result.value) == 4
            updated = registry.get_tool("f_read")
            assert updated.target_revision == read.target_revision
            assert not verify_tool_binding(read, updated)
            assert registry.get_tool("f_blocked") is None
            assert (
                await pool.call_tool("fs", "read", {}, discovered=read)
            ).error.details["dispatch"] == "not_sent"
            assert (
                await pool.connect_all({"fs": ServerConfig(name="fs", command="local")})
            ).is_ok
            assert registry.get_tool("read").target_revision == read.target_revision
            assert (
                pool.get_tool_server("f_read") is None
                and pool.get_tool_server("blocked") == "fs"
            )
            assert len(opened) == 1 and cursors == [None, "opaque"] * 2
            detached = DownstreamRegistry()
            detached.restore(snap)
            snap["fs"][0].meta["labels"].append("later")
            assert detached.get_tool("f_read").mcp_definition() == read.mcp_definition()
            assert detached.get_tool_server("blocked") is None
            detached.register("fs", [])
            assert detached.get_tool_server("f_read") is None
        finally:
            await pool.disconnect_all()
        assert closed == [("local", True)]

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["collision", "duplicate", "invalid_name"])
def test_invalid_candidate_never_publishes_or_leaks_parallel_handles(hosts, invalid):
    servers, opened, closed = hosts
    servers["a"] = provider("read")
    servers["b"] = provider(
        *{"collision": ["read"], "duplicate": ["dup", "dup"], "invalid_name": ["a.b"]}[
            invalid
        ]
    )
    configs = {name: ServerConfig(name=name, command=name) for name in servers}

    async def run():
        try:
            result = await pool.connect_all(configs)
            assert result.is_err
            if invalid == "collision":
                assert "TOOL_CONFLICT" in result.error and "read" in result.error
            assert pool.get_all_tools() == {} and not pool.get_connected_server_names()
            assert len(opened) == 2 and sorted(closed) == [("a", True), ("b", True)]
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["initialize", "tools_list"])
def test_provider_local_cancellation_does_not_cancel_peer(phase, hosts, monkeypatch):
    servers, _, closed = hosts
    servers.update(a=provider("bad"), b=provider("healthy"))
    sessions = []

    class LocallyCancelled(ClientSession):
        async def send_request(self, request, *args, **kwargs):
            if self not in sessions:
                sessions.append(self)
            method = "initialize" if phase == "initialize" else "tools/list"
            if self is sessions[0] and request.root.method == method:
                raise asyncio.CancelledError
            return await super().send_request(request, *args, **kwargs)

    monkeypatch.setattr(downstream_clients, "ClientSession", LocallyCancelled)

    async def run():
        try:
            configs = {name: ServerConfig(name=name, command=name) for name in servers}
            assert (await pool.connect_all(configs)).is_ok
            snapshot = pool.get_downstream_startup_snapshot()
            assert snapshot.degraded_reason == f"provider_{phase}_failed:a"
            assert pool.get_attempted_servers() == {"a", "b"}
            assert pool.get_connected_server_names() == {"b"}
            assert closed == [("a", True)]
            assert (await pool.call_tool("b", "healthy", {})).is_ok
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_parallel_startup_and_cancellation_cleanup(hosts):
    servers, _, closed = hosts
    both = asyncio.Barrier(2)
    ready = asyncio.Event()

    def slow(name):
        server = Server(name)

        @server.list_tools()
        async def tools():
            await both.wait()
            if name == "a":
                ready.set()
                await asyncio.Event().wait()
            return [types.Tool(name=name, inputSchema={})]

        return server

    async def run():
        servers.update({name: slow(name) for name in ("a", "b")})
        configs = {name: ServerConfig(name=name, command=name) for name in servers}
        task = asyncio.create_task(pool.connect_all(configs))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            snapshot = pool.get_downstream_startup_snapshot()
            assert not snapshot.complete and snapshot.in_progress_servers == ("a", "b")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert sorted(closed) == [("a", True), ("b", True)]
            assert (
                pool.get_downstream_startup_snapshot().complete
                and not pool.get_all_tools()
            )
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_failed_reload_preserves_removed_and_replaced_targets_and_manual_conflict_rolls_back(
    hosts,
):
    servers, _, closed = hosts
    servers.update(
        left=provider("left"), right=provider("right"), replacement=provider("right")
    )
    originals = {
        name: ServerConfig(name=name, command=name) for name in ("left", "right")
    }
    commits = []

    async def run():
        try:
            assert (await pool.connect_all(originals)).is_ok
            old = pool.get_registry().get_tool("left")
            for candidate in [
                {"left": ServerConfig(name="left", command="unavailable")},
                {
                    "left": originals["left"],
                    "new": ServerConfig(name="new", command="unavailable"),
                },
                {**originals, "left": ServerConfig(name="left", command="replacement")},
            ]:
                result = await pool.connect_all(
                    candidate, on_commit=lambda: commits.append(candidate)
                )
                assert result.is_err and commits == []
                assert pool.get_connected_server_names() == {"left", "right"}
                response = await pool.call_tool("left", "left", {}, discovered=old)
                assert response.value["content"][0]["text"] == "left"
                assert (await pool.call_tool("right", "right", {})).is_ok
            assert closed == [("replacement", True)]

            @servers["left"].list_tools()
            async def changed():
                return [types.Tool(name="right", inputSchema={})]

            conflict = await pool.re_enumerate("left")
            assert "TOOL_CONFLICT" in conflict.error
            assert (
                pool.get_tool_server("right") == "right"
                and pool.get_tool_server("left") == "left"
            )
            assert (await pool.call_tool("left", "left", {}, discovered=old)).is_ok
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_late_refresh_is_rejected_after_newer_request_and_after_replacement(hosts):
    servers, _, _ = hosts
    server = servers["old"] = Server("old")
    servers["new"] = provider("fresh")
    waiting = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    @server.list_tools()
    async def tools():
        nonlocal calls
        calls += 1
        number = calls
        if number in (2, 4):
            waiting.set()
            await release.wait()
        return [types.Tool(name=f"tool{number}", inputSchema={})]

    async def run():
        try:
            assert (
                await pool.connect_all({"p": ServerConfig(name="p", command="old")})
            ).is_ok
            async with asyncio.timeout(3):
                first = asyncio.create_task(pool.re_enumerate("p"))
                await waiting.wait()
                assert (await pool.re_enumerate("p")).is_ok
                release.set()
                assert (await first).is_err and pool.get_tool_server("tool3") == "p"
                waiting.clear()
                release.clear()
                late = asyncio.create_task(pool.re_enumerate("p"))
                await waiting.wait()
                swapped = asyncio.Event()
                replacement = asyncio.create_task(
                    pool.connect_all(
                        {"p": ServerConfig(name="p", command="new")},
                        on_commit=swapped.set,
                    )
                )
                await swapped.wait()
                release.set()
                assert (await late).is_err and (await replacement).is_ok
                assert (
                    pool.get_tool_server("fresh") == "p"
                    and pool.get_tool_server("tool4") is None
                )
        finally:
            await pool.disconnect_all()
        assert (await pool.re_enumerate("p")).is_err

    asyncio.run(run())


@pytest.mark.parametrize("started", [False, True], ids=["queued", "between-pages"])
def test_disconnect_fences_notification_refresh_leases(hosts, started):
    servers, _, closed = hosts
    server = servers["local"] = Server("local")
    pages = []
    entered, release = asyncio.Event(), asyncio.Event()
    session = None

    @server.list_tools()
    async def tools(request: types.ListToolsRequest):
        nonlocal session
        session = server.request_context.session
        pages.append(request.params.cursor if request.params else None)
        if len(pages) > 1:
            entered.set()
            await release.wait()
            return types.ListToolsResult(tools=[], nextCursor="more")
        return types.ListToolsResult(tools=[types.Tool(name="read", inputSchema={})])

    async def run():
        try:
            config = ServerConfig(name="p", command="local")
            assert (await pool.connect_all({"p": config})).is_ok
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                tasks.create_task(session.send_tool_list_changed())
                while not pool._refreshes:
                    await asyncio.sleep(0)
                (refresh,) = pool._refreshes.values()
                if started:
                    await entered.wait()
                    shutdown = tasks.create_task(pool.disconnect_all())
                    while pool.get_connected_server_names():
                        await asyncio.sleep(0)
                    assert not shutdown.done() and not refresh.done()
                    release.set()
                    await shutdown
                else:
                    # Unpublish in this turn, before the queued task can acquire a lease.
                    await pool.disconnect_all()
                assert refresh.done() and not refresh.cancelled()
                assert refresh.result() is None and not pool._refreshes
                assert pages == ([None, None] if started else [None])
                assert not pool.get_all_tools() and closed == [("local", True)]
        finally:
            release.set()
            await pool.disconnect_all()

    asyncio.run(run())


@pytest.mark.parametrize("replace", [False, True])
def test_drain_inflight_call_and_pin_output_schema_across_refresh_and_retirement(
    hosts, replace
):
    servers, _, closed = hosts
    server = servers["old"] = Server("old")
    servers["new"] = provider("fetch")
    entered, release = asyncio.Event(), asyncio.Event()
    schema = {"type": "object", "required": ["old"]}

    @server.list_tools()
    async def tools():
        return [types.Tool(name="fetch", inputSchema={}, outputSchema=schema)]

    @server.call_tool()
    async def call(name, arguments):
        entered.set()
        await release.wait()
        return types.CallToolResult(content=[], structuredContent={"old": True})

    async def run():
        try:
            assert (
                await pool.connect_all({"p": ServerConfig(name="p", command="old")})
            ).is_ok
            fact = pool.get_registry().get_tool("fetch")
            async with asyncio.timeout(3):
                task = asyncio.create_task(
                    pool.call_tool("p", "fetch", {}, discovered=fact)
                )
                await entered.wait()
                schema["required"] = ["new"]
                assert (await pool.re_enumerate("p")).is_ok
                assert not verify_tool_binding(
                    fact, pool.get_registry().get_tool("fetch")
                )
                if replace:
                    swapped = asyncio.Event()
                    transition = asyncio.create_task(
                        pool.connect_all(
                            {"p": ServerConfig(name="p", command="new")},
                            on_commit=swapped.set,
                        )
                    )
                    await swapped.wait()
                    assert (
                        await pool.call_tool("p", "fetch", {}, discovered=fact)
                    ).is_err
                    assert (await pool.call_tool("p", "fetch", {})).value["content"][0][
                        "text"
                    ] == "fetch"
                else:
                    transition = asyncio.create_task(pool.disconnect_all())
                    await asyncio.sleep(0)
                    assert not pool.get_all_tools()
                assert not transition.done() and not closed
                release.set()
                assert (await task).value["structuredContent"] == {"old": True}
                await transition
                assert closed == [("old", True)]
        finally:
            await pool.disconnect_all()

    asyncio.run(run())
