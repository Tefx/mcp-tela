"""End-to-end stdio lifecycle plus transport selection and header contracts."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import Tool

from tela.core.catalog import CatalogTool, verify_tool_binding
from tela.core.models import ServerConfig
from tela.shell import downstream as pool, downstream_clients, downstream_startup

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


def local(**env: str) -> ServerConfig:
    return ServerConfig(
        name="local",
        command=sys.executable,
        args=[str(FIXTURES / "fastmcp_stdio_server.py")],
        env=env,
    )


def test_real_stdio_discovery_call_refresh_reuse_and_restart(tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    config = local(
        TELA_TEST_EXPECT_CWD=str(cwd), TELA_TEST_INSTRUCTIONS="Untrusted text"
    )

    async def run():
        try:
            assert (await pool.connect_all({"local": config})).is_ok
            tool = pool.get_registry().get_tool("echo")
            assert isinstance(tool, CatalogTool) and tool.target_revision
            assert tool.mcp_definition()["outputSchema"] == tool.output_schema
            assert pool.get_server_instructions() == {"local": "Untrusted text"}
            args = {"value": "hello" * 4000}
            result = await pool.call_tool("local", "echo", args, discovered=tool)
            assert result.value["content"][0]["text"] == args["value"]
            assert result.value["structuredContent"] == {"result": args["value"]}
            meta = {"trace": "trace-1", "nested": {"hello": None}}
            observed = await pool.call_tool("local", "inspect_meta", {}, meta=meta)
            assert json.loads(observed.value["content"][0]["text"]) == meta
            assert (await pool.re_enumerate("local")).is_ok
            assert verify_tool_binding(tool, pool.get_registry().get_tool("echo"))
            assert (await pool.connect_all({"local": config})).is_ok
            assert verify_tool_binding(tool, pool.get_registry().get_tool("echo"))
            await pool.disconnect_all()
            await pool.disconnect_all()
            assert pool.get_all_tools() == {} and not pool.get_connected_server_names()
            assert (await pool.connect_all({"local": local()})).is_ok
            assert not verify_tool_binding(tool, pool.get_registry().get_tool("echo"))
            assert (await pool.call_tool("local", "echo", args, discovered=tool)).is_err
            assert pool.get_server_instructions() == {}
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


@pytest.mark.parametrize("phase,timeout", [("initialize", 2.0), ("tools_list", 0.2)])
def test_timeout_isolates_hung_provider_and_keeps_healthy_stdio(
    phase, timeout, monkeypatch
):
    monkeypatch.setattr(
        downstream_startup, f"PROVIDER_{phase.upper()}_TIMEOUT_SECONDS", timeout
    )
    hung = ServerConfig(
        name="hung",
        command=sys.executable,
        args=[str(FIXTURES / f"mcp_{phase}_hang_server.py")],
    )

    async def run():
        try:
            assert (await pool.connect_all({"local": local(), "hung": hung})).is_ok
            snapshot = pool.get_downstream_startup_snapshot()
            assert snapshot.degraded_reason == f"provider_{phase}_timeout:hung"
            assert snapshot.attempted_servers == ("hung", "local")
            assert snapshot.successful_servers == ("local",)
            assert pool.get_tool_server("ping") == "local"
            assert (await pool.call_tool("local", "ping", {})).value["content"][0][
                "text"
            ] == "pong"
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_equal_progress_tokens_cancel_only_one_request_then_reuse_session(tmp_path):
    effects = tmp_path / "effects"
    config = local(TELA_TEST_EFFECT_FILE=str(effects))

    async def run():
        try:
            assert (await pool.connect_all({"local": config})).is_ok
            original = pool.get_registry().get_tool("effect")
            progress = {"a": [], "b": []}
            seen = {key: asyncio.Event() for key in progress}
            meta = {"progressToken": 0}

            async def invoke(epoch):
                async def report(value, total, message):
                    progress[epoch].append((value, total, message))
                    seen[epoch].set()
                    if epoch == "a":
                        # A blocked sink must not stall the shared SDK receive loop.
                        await asyncio.Event().wait()

                return await pool.call_tool(
                    "local",
                    "effect",
                    {"value": f"hold-{epoch}"},
                    meta,
                    discovered=original,
                    progress_callback=report,
                )

            async with asyncio.timeout(5):
                a, b = (asyncio.create_task(invoke(key)) for key in progress)
                await asyncio.gather(*(event.wait() for event in seen.values()))
                a.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await a
                release = await pool.call_tool(
                    "local", "release", {"after_cancel": True}
                )
                assert release.is_ok and (await b).value["structuredContent"] == {
                    "result": "hold-b"
                }
            assert meta == {"progressToken": 0}
            assert progress == {
                "a": [(1, 2, "hold-a")],
                "b": [(1, 2, "hold-b"), (2, 2, "hold-b")],
            }
            assert sorted(effects.read_text().splitlines()) == [
                "cancelled:hold-a",
                "hold-a",
                "hold-b",
            ]
            assert verify_tool_binding(original, pool.get_registry().get_tool("effect"))
            assert (await pool.call_tool("local", "ping", {})).is_ok
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_real_receive_loop_remains_live_while_enumerating(tmp_path):
    async def run():
        changed = asyncio.Event()

        async def notify():
            changed.set()

        pool.set_change_callback(notify)
        try:
            config = local(TELA_TEST_EFFECT_FILE=str(tmp_path / "effects"))
            assert (await pool.connect_all({"local": config})).is_ok
            original = pool.get_registry().get_tool("effect")
            async with asyncio.timeout(3):
                result = await pool.call_tool("local", "effect", {"value": "changed"})
                assert result.value["structuredContent"] == {"result": "changed"}
                await changed.wait()
            assert verify_tool_binding(original, pool.get_registry().get_tool("effect"))
        finally:
            pool.set_change_callback(None)
            await pool.disconnect_all()

    asyncio.run(run())


@pytest.mark.parametrize("transport", [None, "http", "sse"])
@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer test-secret", "X-Extra": "value"}]
)
def test_remote_sdk_transport_headers_selection_and_task_owned_exit(
    transport, headers, monkeypatch
):
    observations = []
    auth = httpx.BasicAuth("alice", "test")
    timeout = httpx.Timeout(2.0, read=10.0)
    server = Server("remote")

    @server.list_tools()
    async def tools():
        return [Tool(name="fetch", inputSchema={})]

    @asynccontextmanager
    async def endpoint(url, **options):
        owner = asyncio.current_task()
        if transport == "sse":
            assert options["headers"] == (headers or None)
            assert options["timeout"] == 30.0
            client = options["httpx_client_factory"](
                headers=options["headers"], timeout=timeout, auth=auth
            )
        else:
            client = options["http_client"]
        observations.append((url, client))
        async with create_client_server_memory_streams() as (
            local_streams,
            remote_streams,
        ):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    server.run, *remote_streams, server.create_initialization_options()
                )
                try:
                    yield (
                        local_streams
                        if transport == "sse"
                        else (*local_streams, lambda: None)
                    )
                finally:
                    observations.append(asyncio.current_task() is owner)
                    if transport == "sse":
                        await client.aclose()
                    tg.cancel_scope.cancel()

    name = "sse_client" if transport == "sse" else "streamable_http_client"
    monkeypatch.setattr(downstream_clients, name, endpoint)
    config = ServerConfig(
        name="remote",
        url="https://example.invalid/mcp",
        transport=transport,
        headers=headers,
    )

    async def run():
        try:
            assert (await pool.connect_all({"remote": config})).is_ok
            assert pool.get_tool_server("fetch") == "remote"
        finally:
            await asyncio.create_task(pool.disconnect_all())

    asyncio.run(run())
    (url, client), same_owner = observations
    assert url == config.url and same_owner
    assert client.is_closed and client.follow_redirects
    assert all(client.headers[key] == value for key, value in headers.items())
    if transport == "sse":
        assert client.timeout == timeout and client.auth is auth
    else:
        assert client.timeout == httpx.Timeout(30.0, read=300.0)


@pytest.mark.parametrize("mode", ["http", "sse"])
def test_remote_failure_diagnostics_exclude_header_values(
    mode, tmp_path, monkeypatch, caplog
):
    @asynccontextmanager
    async def failing(*args, **kwargs):
        raise RuntimeError("connect failed with Bearer test-secret")
        yield

    monkeypatch.setattr(
        downstream_clients,
        "sse_client" if mode == "sse" else "streamable_http_client",
        failing,
    )
    config = ServerConfig(
        name="remote",
        transport=mode,
        url="https://example.invalid/mcp",
        headers={"Authorization": "Bearer test-secret"},
    )

    async def run():
        try:
            assert (await pool.connect_all({"remote": config})).is_ok
            snapshot = pool.get_downstream_startup_snapshot()
            assert snapshot.degraded_reason == "provider_initialize_failed:remote"
            assert (
                "test-secret"
                not in str(snapshot)
                + caplog.text
                + (tmp_path / ".tela/runtime-events.jsonl").read_text()
            )
        finally:
            await pool.disconnect_all()

    asyncio.run(run())
