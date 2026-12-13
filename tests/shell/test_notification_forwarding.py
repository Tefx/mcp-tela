"""Committed changes reach only the affected live grant/session epochs."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from mcp import types
from mcp.server.lowlevel import Server
from test_downstream_recovery import endpoints as endpoints

from tela.core.bearer import bind_connection
from tela.core.models import (
    CredentialRole,
    Posture,
    ProfileConfig,
    ServerConfig,
    TelaConfig,
    VerifiedGrant,
)
from tela.shell import downstream as pool, gateway_runtime as runtime
from tela.shell.audit import audit_close
from tela.shell.http_auth import GrantVerifier
from tela.shell.reload import on_config_changed


class Session:
    def __init__(self):
        self.events = []
        self.changed = asyncio.Event()
        self.invalidated = asyncio.Event()

    async def send_tool_list_changed(self):
        self.events.append("tools")
        self.changed.set()

    async def send_resource_list_changed(self):
        self.events.append("resources")
        self.changed.set()


@pytest.fixture
def authority():
    now = datetime.now(UTC)
    revoked = set()
    grants = {}
    verifier = GrantVerifier(
        audience="gateway", lookup=grants.get, is_revoked=revoked.__contains__
    )

    def register(key, profile="dev", *, docs=True, session=None):
        digest = sha256(key.encode()).hexdigest()
        grants[digest] = VerifiedGrant(
            grant_id=key,
            grant_digest=digest,
            subject="alice",
            audience="gateway",
            role=CredentialRole.DATA,
            profile_id=profile,
            expires_at=now + timedelta(minutes=10),
        )
        grant = verifier.verify(key, CredentialRole.DATA)
        connection = bind_connection(grant, connection_id=key, now=now)
        runtime.add_runtime_connection(connection)
        session = session or Session()
        assert runtime.capture_session(
            key,
            session,
            verifier=verifier,
            documentation=docs,
            on_gap=session.invalidated.set,
        ).is_ok
        return session

    yield register, verifier, revoked
    asyncio.run(audit_close())
    runtime.clear_runtime_connections()
    runtime.set_runtime_config(None)
    pool.set_change_callback(None)


def test_session_capture_is_one_to_one_idempotent_and_locked(authority):
    register, verifier, revoked = authority
    first, second = register("first"), register("second")
    options = dict(verifier=verifier, on_gap=first.invalidated.set)
    assert runtime.capture_session("first", first, **options).is_ok
    assert (
        "SESSION_ALREADY_BOUND"
        in runtime.capture_session("first", second, **options).error
    )
    assert runtime.capture_session("first", Session(), **options).is_err
    assert runtime.capture_session("", Session(), **options).is_err
    assert runtime.capture_session("unknown", Session(), **options).is_err
    assert runtime.get_connection_id_for_session(first).value == "first"
    assert runtime.get_connection_id_for_session(second).value == "second"
    runtime.get_session_registry_snapshot().clear()
    assert runtime.get_captured_session("first").value is first
    revoked.add("second")
    assert runtime.capture_session("second", second, **options).is_err
    runtime.release_session("second")
    runtime.release_session("second")
    assert runtime.capture_session("second", first, **options).is_err
    assert runtime.get_captured_session("second").is_err
    assert runtime.get_connection_id_for_session(second).is_err

    def cycle(index):
        key = f"client{index}"
        local = register(key)
        assert runtime.get_captured_session(key).value is local
        assert runtime.get_captured_session("first").value is first
        runtime.remove_runtime_connection(key)
        assert runtime.get_captured_session(key).is_err

    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(cycle, range(10)))
    assert runtime.get_session_registry_snapshot() == {"first": first}


def config():
    return TelaConfig(
        servers={
            "local": ServerConfig(
                name="local",
                command="local",
                family="fs",
                default_posture=Posture.READ_ONLY,
            )
        },
        profiles={
            "dev": ProfileConfig(name="dev", capabilities={"fs": Posture.READ_ONLY}),
            "other": ProfileConfig(name="other"),
        },
    )


def test_authorized_diffs_profile_prefix_resources_and_rejection(endpoints, authority):
    servers, opened, _ = endpoints
    register, _, revoked = authority
    current = config()

    def provider(number, stream):
        server = Server("local", instructions="original")

        @server.list_tools()
        async def tools():
            return [types.Tool(name=name, inputSchema={}) for name in ("read", "list")]

        return server

    servers.update(local=provider, peer=provider)

    async def run():
        try:
            assert (await on_config_changed(current)).is_ok
            reader, no_docs, denied = (
                register("alice"),
                register("bob", docs=False),
                register("carol", "other"),
            )
            released = register("released")
            runtime.release_session("released")
            failed = current.model_copy(deep=True)
            failed.servers["peer"] = ServerConfig(name="peer", command="peer")
            failed.profiles.clear()
            assert "TOOL_CONFLICT" in (await on_config_changed(failed)).error
            assert not reader.events and not no_docs.events
            assert (await on_config_changed(current)).is_ok
            assert not reader.events
            current.servers["local"].instructions = "replacement"
            assert (await on_config_changed(current)).is_ok
            assert reader.events == ["resources"] and not no_docs.events
            assert runtime.get_authorized_view("dev").resources == {}
            assert runtime.get_authorized_view("dev", documentation=True).resources == {
                "local": "replacement"
            }
            assert (
                runtime.get_authorized_view("other", documentation=True).resources == {}
            )
            current.servers["local"].tool_prefix = "p_"
            assert (await on_config_changed(current)).is_ok
            assert reader.events == ["resources", "tools"] and no_docs.events == [
                "tools"
            ]
            assert (
                pool.get_tool_server("read") is None
                and pool.get_tool_server("p_read") == "local"
            )
            current.profiles["dev"].capabilities.clear()
            assert (await on_config_changed(current)).is_ok
            assert reader.events[-2:] == ["tools", "resources"] and no_docs.events == [
                "tools",
                "tools",
            ]
            assert not runtime.get_authorized_view("dev", documentation=True).tools
            assert not runtime.get_authorized_view("dev", documentation=True).resources
            current.servers["local"].instructions = False
            current.profiles["other"].capabilities["fs"] = Posture.READ_ONLY
            assert (await on_config_changed(current)).is_ok
            assert denied.events == ["tools"] and not released.events
            assert (
                runtime.get_authorized_view("other", documentation=True).resources == {}
            )
            revoked.add("carol")
            current.servers["local"].instructions = None
            assert (await on_config_changed(current)).is_ok
            assert denied.invalidated.is_set() and denied.events == ["tools"]
            assert runtime.get_captured_session("carol").is_err
            assert opened == ["local", "peer"]
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_notification_definition_only_loss_and_reconnect_enumerate_once(
    endpoints, authority
):
    servers, opened, _ = endpoints
    register, _, _ = authority
    pages = []

    def provider(number, stream):
        server = Server("local", instructions=f"docs {number}")
        title = "initial"

        @server.list_tools()
        async def tools(request: types.ListToolsRequest):
            cursor = request.params.cursor if request.params else None
            pages.append((number, cursor))
            if cursor is None:
                return types.ListToolsResult(tools=[], nextCursor="last")
            return types.ListToolsResult(
                tools=[types.Tool(name="read", inputSchema={}, title=title)]
            )

        @server.call_tool()
        async def call(name, arguments):
            nonlocal title
            if arguments.get("lose"):
                await stream.aclose()
                await asyncio.Event().wait()
            title = "changed"
            await server.request_context.session.send_tool_list_changed()
            return [types.TextContent(type="text", text="done")]

        return server

    servers["local"] = provider

    async def run():
        try:
            assert (await on_config_changed(config())).is_ok
            session = register("alice")
            old = runtime.get_authorized_view("dev").tools["read"]
            async with asyncio.timeout(3):
                assert (await pool.call_tool("local", "read", {}, discovered=old)).is_ok
                await session.changed.wait()
                assert session.events == ["tools"]
                fact = runtime.get_authorized_view("dev").tools["read"]
                assert (
                    fact.title == "changed"
                    and fact.target_revision == old.target_revision
                )
                assert (
                    await pool.call_tool("local", "read", {}, discovered=old)
                ).is_err
                loss = await pool.call_tool(
                    "local", "read", {"lose": True}, discovered=fact
                )
            assert loss.error.details["dispatch"] == "unknown"
            assert session.events == [
                "tools",
                "tools",
                "resources",
                "tools",
                "resources",
            ]
            assert pages == [(1, None), (1, "last")] * 2 + [(2, None), (2, "last")]
            assert opened == ["local", "local"]
            fresh = runtime.get_authorized_view("dev", documentation=True)
            assert fresh.tools["read"].target_revision != fact.target_revision
            assert fresh.tools["read"].family == "fs" and fresh.resources == {
                "local": "docs 2"
            }
        finally:
            await pool.disconnect_all()

    asyncio.run(run())


def test_notification_fences_only_invalidated_inventory_until_latest_commit(
    endpoints, authority
):
    servers, _, _ = endpoints
    current = config()
    current.servers["peer"] = ServerConfig(
        name="peer", command="peer", family="fs", default_posture=Posture.READ_ONLY
    )
    started, finish = asyncio.Event(), asyncio.Event()
    stale, latest = asyncio.Event(), asyncio.Event()
    release_stale, release_latest = asyncio.Event(), asyncio.Event()
    calls, sessions = [], {}

    def provider(name):
        def create(number, stream):
            server = Server(name, instructions=name)
            revision = 0

            @server.list_tools()
            async def tools():
                nonlocal revision
                sessions[name] = server.request_context.session
                revision += 1
                title = str(revision)
                if revision == 2:
                    stale.set()
                    await release_stale.wait()
                elif revision == 3:
                    latest.set()
                    await release_latest.wait()
                return [types.Tool(name=name, inputSchema={}, title=title)]

            @server.call_tool()
            async def call(name, arguments):
                calls.append(name)
                if arguments.get("hold"):
                    started.set()
                    await finish.wait()
                return [types.TextContent(type="text", text=name)]

            return server

        return create

    servers.update(local=provider("local"), peer=provider("peer"))

    async def run():
        try:
            assert (await on_config_changed(current)).is_ok
            reader = authority[0]("reader")
            old = runtime.get_authorized_view("dev").tools["local"]
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                active = tasks.create_task(
                    pool.call_tool("local", "local", {"hold": True})
                )
                await started.wait()
                older = tasks.create_task(pool.re_enumerate("local"))
                await stale.wait()
                await sessions["local"].send_tool_list_changed()
                await latest.wait()
                release_stale.set()
                assert (await older).is_err
                for reload in (False, True):
                    if reload:
                        assert (await on_config_changed(current)).is_ok
                    view = runtime.get_authorized_view("dev", documentation=True)
                    assert set(view.tools) == set(view.resources) == {"peer"}
                    for discovery in (old, None):
                        denied = await pool.call_tool(
                            "local", "local", {}, discovered=discovery
                        )
                        assert denied.error.details["dispatch"] == "not_sent"
                    assert (await pool.call_tool("peer", "peer", {})).is_ok
                finish.set()
                assert (await active).value["content"][0]["text"] == "local"
                assert calls == ["local", "peer", "peer"]
                reader.changed.clear()
                release_latest.set()
                await reader.changed.wait()
                fresh = runtime.get_authorized_view("dev").tools["local"]
                assert fresh.title == "3"
                assert (
                    await pool.call_tool("local", "local", {}, discovered=old)
                ).is_err
                assert (
                    await pool.call_tool("local", "local", {}, discovered=fresh)
                ).is_ok
        finally:
            finish.set()
            release_stale.set()
            release_latest.set()
            await pool.disconnect_all()

    asyncio.run(run())


def test_late_same_handle_refresh_cannot_notify_or_undo_newer_inventory(
    endpoints, authority
):
    servers, _, _ = endpoints
    register, _, _ = authority
    waiting, resume = asyncio.Event(), asyncio.Event()
    requests = 0

    def provider(number, stream):
        server = Server("local")

        @server.list_tools()
        async def tools():
            nonlocal requests
            requests += 1
            revision = requests
            if revision == 2:
                waiting.set()
                await resume.wait()
            return [types.Tool(name=f"tool{revision}", inputSchema={})]

        return server

    servers["local"] = provider

    async def run():
        try:
            assert (await on_config_changed(config())).is_ok
            session = register("alice")
            async with asyncio.timeout(3):
                older = asyncio.create_task(pool.re_enumerate("local"))
                await waiting.wait()
                assert (await pool.re_enumerate("local")).is_ok
                resume.set()
                assert (await older).is_err
            assert session.events == ["tools"]
            assert set(runtime.get_authorized_view("dev").tools) == {"tool3"}
            assert (
                pool.get_tool_server("tool1") is pool.get_tool_server("tool2") is None
            )
        finally:
            resume.set()
            await pool.disconnect_all()

    asyncio.run(run())


def test_failed_second_page_never_publishes_or_rolls_back_live_refresh(
    endpoints, authority
):
    servers, _, closed = endpoints
    register, _, _ = authority
    started, release = asyncio.Event(), asyncio.Event()
    title = "before"

    def existing(number, stream):
        server = Server("existing", instructions="existing docs")

        @server.list_tools()
        async def tools():
            return [types.Tool(name="read", inputSchema={}, title=title)]

        @server.call_tool()
        async def call(name, arguments):
            return [types.TextContent(type="text", text=title)]

        return server

    def replacement(number, stream):
        server = Server("replacement", instructions="unpublished")

        @server.list_tools()
        async def tools(request: types.ListToolsRequest):
            if request.params is None:
                return types.ListToolsResult(
                    tools=[types.Tool(name="partial", inputSchema={})],
                    nextCursor="more",
                )
            started.set()
            await release.wait()
            raise ValueError("enumeration failed")

        return server

    servers.update(local=existing, replacement=replacement)

    async def run():
        nonlocal title
        try:
            assert (await on_config_changed(config())).is_ok
            session = register("alice")
            proposed = config()
            proposed.servers["local"].command = "replacement"
            proposed.profiles.clear()
            async with asyncio.timeout(3):
                change = asyncio.create_task(on_config_changed(proposed))
                await started.wait()
                assert runtime.get_runtime_config() == config()
                assert pool.get_tool_server("partial") is None
                assert pool.get_server_instructions() == {"local": "existing docs"}
                title = "live refresh"
                assert (await pool.re_enumerate("local")).is_ok
                assert session.events == ["tools"]
                live = runtime.get_authorized_view("dev", documentation=True)
                release.set()
                assert "provider_tools_list_failed:local" in (await change).error
            assert closed == ["replacement"]
            assert runtime.get_runtime_config() == config()
            assert runtime.get_authorized_view("dev", documentation=True) == live
            assert session.events == ["tools"] and not session.invalidated.is_set()
            reply = await pool.call_tool(
                "local", "read", {}, discovered=live.tools["read"]
            )
            assert reply.value["content"][0]["text"] == "live refresh"
        finally:
            release.set()
            await pool.disconnect_all()

    asyncio.run(run())


def test_failed_sender_invalidates_only_original_epoch(endpoints, authority):
    servers, _, _ = endpoints
    register, verifier, _ = authority
    resume = asyncio.Event()

    class Failing(Session):
        async def send_tool_list_changed(self):
            self.changed.set()
            await resume.wait()
            raise OSError("connection lost")

    def provider(number, stream):
        server = Server("local", instructions="docs")

        @server.list_tools()
        async def tools():
            return [types.Tool(name="read", inputSchema={})]

        return server

    servers["local"] = provider

    async def run():
        try:
            assert (await on_config_changed(TelaConfig())).is_ok
            live = register("live")
            failed = register("failed", session=Failing())
            stale = register("stale", session=Failing())
            async with asyncio.timeout(3):
                transition = asyncio.create_task(on_config_changed(config()))
                await stale.changed.wait()
                await failed.changed.wait()
                await live.changed.wait()
                assert live.events == ["tools", "resources"]
                runtime.release_session("stale")
                fresh = Session()
                assert runtime.capture_session(
                    "stale", fresh, verifier=verifier, on_gap=fresh.invalidated.set
                ).is_ok
                resume.set()
                assert (await transition).is_ok
            assert (
                failed.invalidated.is_set()
                and runtime.get_captured_session("failed").is_err
            )
            assert not stale.invalidated.is_set() and not fresh.invalidated.is_set()
            assert runtime.get_captured_session("stale").value is fresh
            assert not fresh.events
            assert runtime.get_runtime_config() == config()
        finally:
            resume.set()
            await pool.disconnect_all()

    asyncio.run(run())
