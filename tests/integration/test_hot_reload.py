"""Observe publication through a real SDK client and a separate stdio process."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session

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
from tela.shell.credential_store import resolve_local_credential
from tela.shell.http_auth import GrantVerifier
from tela.shell.audit import audit_close, get_audit_entries
from tela.shell.reload import ConfigWatcher, on_config_changed
from test_mcp_auth_wire import Authority, initialize, rpc


def test_live_notifications_and_publication_precede_retired_call_drain(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / "credential"
    path.write_text("local-test\n")
    path.chmod(0o600)
    token = resolve_local_credential(path).get_secret_value()
    now = datetime.now(UTC)
    grant = VerifiedGrant(
        grant_id="grant",
        grant_digest=sha256(token.encode()).hexdigest(),
        subject="alice",
        audience="gateway",
        role=CredentialRole.DATA,
        profile_id="dev",
        expires_at=now + timedelta(minutes=5),
    )
    verifier = GrantVerifier(
        audience="gateway",
        lookup={grant.grant_digest: grant}.get,
        is_revoked=set().__contains__,
    )
    connection = bind_connection(
        verifier.verify(token, CredentialRole.DATA), connection_id="one", now=now
    )
    server = Server("gateway")
    notifications = asyncio.Queue()
    gap = asyncio.Event()
    effects = tmp_path / "effects"
    fixture = Path(__file__).parents[1] / "fixtures/fastmcp_stdio_server.py"
    config = TelaConfig(
        servers={
            "local": ServerConfig(
                name="local",
                command=sys.executable,
                args=[str(fixture)],
                family="storage",
                default_posture=Posture.READ_ONLY,
                env={
                    "TELA_TEST_EFFECT_FILE": str(effects),
                    "TELA_TEST_INSTRUCTIONS": "first",
                },
            )
        },
        profiles={
            "dev": ProfileConfig(
                name="dev", capabilities={"storage": Posture.READ_ONLY}
            )
        },
    )

    @server.list_tools()
    async def listing():
        captured = runtime.capture_session(
            "one",
            server.request_context.session,
            verifier=verifier,
            documentation=True,
            on_gap=gap.set,
        )
        if captured.is_err:
            raise ValueError(captured.error)
        view = runtime.get_authorized_view("dev")
        return [
            types.Tool.model_validate(tool.mcp_definition())
            for tool in view.tools.values()
        ]

    async def receive(message):
        if isinstance(message, types.ServerNotification):
            notifications.put_nowait(message.root.method)

    async def run():
        held = None
        try:
            assert (await on_config_changed(config)).is_ok
            runtime.add_runtime_connection(connection)
            async with create_connected_server_and_client_session(
                server, message_handler=receive
            ) as client:
                initial = await client.list_tools()
                assert {tool.name for tool in initial.tools} >= {"ping", "effect"}
                original = runtime.get_authorized_view("dev", documentation=True)
                assert original.resources == {"local": "first"}
                old = original.tools["ping"]
                old.schema_["corrupt"] = True
                assert "corrupt" not in pool.get_registry().get_tool("ping").schema_
                started = asyncio.Event()

                async def progress(*args):
                    started.set()

                async with asyncio.timeout(10):
                    held = asyncio.create_task(
                        pool.call_tool(
                            "local",
                            "effect",
                            {"value": "hold-old"},
                            progress_callback=progress,
                        )
                    )
                    await started.wait()
                    candidate = config.model_copy(deep=True)
                    provider = candidate.servers["local"]
                    provider.env = {"TELA_TEST_INSTRUCTIONS": "second"}
                    provider.tool_prefix = "new_"
                    replacement = asyncio.create_task(on_config_changed(candidate))
                    assert (
                        await notifications.get() == "notifications/tools/list_changed"
                    )
                    assert (
                        await notifications.get()
                        == "notifications/resources/list_changed"
                    )
                    assert not held.done() and not replacement.done()
                    assert runtime.get_runtime_config() == candidate
                    current = runtime.get_authorized_view("dev", documentation=True)
                    assert current.resources == {"local": "second"}
                    assert current.tools["new_ping"].family == "storage"
                    assert (
                        current.tools["new_ping"].target_revision != old.target_revision
                    )
                    assert (
                        pool.get_tool_server("ping") is None
                        and pool.get_tool_server("new_ping") == "local"
                    )
                    assert (
                        await pool.call_tool("local", "ping", {}, discovered=old)
                    ).is_err
                    reply = await pool.call_tool(
                        "local", "ping", {}, discovered=current.tools["new_ping"]
                    )
                    assert reply.value["content"][0]["text"] == "pong"
                    held.cancel()
                    await asyncio.gather(held, return_exceptions=True)
                    assert (await replacement).is_ok
                    assert {
                        tool.name for tool in (await client.list_tools()).tools
                    } == set(current.tools)
                    assert runtime.get_runtime_connections_snapshot() == [connection]
                    assert not gap.is_set() and notifications.empty()
                    assert effects.read_text().splitlines().count("hold-old") == 1
        finally:
            if held is not None:
                held.cancel()
                await asyncio.gather(held, return_exceptions=True)
            runtime.clear_runtime_connections()
            runtime.set_runtime_config(None)
            pool.set_change_callback(None)
            await pool.disconnect_all()
            await audit_close()

    asyncio.run(run())


def test_watcher_switches_audit_path_and_capacity_only_on_complete_publication(
    tmp_path,
):
    authority = Authority(tmp_path)
    authority.provider()
    original = tmp_path / "audit.jsonl"
    replacement = tmp_path / "new" / "audit.jsonl"
    path = tmp_path / "config.yaml"
    watcher = ConfigWatcher(path)
    raw = authority.config.model_dump(mode="json")
    for group in ("profiles", "servers"):
        for item in raw[group].values():
            del item["name"]

    async def change(output, capacity):
        raw["audit"] = {
            "output": str(output) if output else None,
            "max_entries": capacity,
        }
        path.write_text(json.dumps(raw))
        return await watcher.poll()

    async def run():
        async with authority.serve() as client:
            bound = await initialize(client)
            assert "result" in await rpc(client, bound, "tools/list")
            fact = pool.get_registry().get_tool("dev_ping")

            async def call():
                assert pool.get_registry().get_tool("dev_ping") == fact
                response = await rpc(client, bound, "tools/call", {"name": "dev_ping"})
                assert response["result"]["content"][0]["text"] == "pong"
                return get_audit_entries().value[-1].call_id

            first = await call()
            before = original.read_bytes()
            assert (await change(replacement, 3)).is_ok
            second = await call()
            assert [e.call_id for e in get_audit_entries().value] == [
                first,
                second,
                second,
            ]
            accepted = runtime.get_runtime_config()
            raw["servers"]["local"]["tool_prefix"] = "rejected_"
            assert (await change(tmp_path, 1)).error.startswith("AUDIT_INIT_ERROR:")
            assert runtime.get_runtime_config() == accepted
            third = await call()
            assert [e.call_id for e in get_audit_entries().value] == [
                second,
                third,
                third,
            ]
            raw["servers"]["local"]["tool_prefix"] = "dev_"
            rejected = tmp_path / "rejected.jsonl"
            raw["servers"]["local"]["command"] = str(tmp_path / "absent")
            assert (await change(rejected, 1)).error.startswith(
                "DOWNSTREAM_CONNECT_FAILED:"
            )
            assert runtime.get_runtime_config() == accepted
            fourth = await call()
            assert [e.call_id for e in get_audit_entries().value] == [
                third,
                fourth,
                fourth,
            ]
            assert not rejected.exists() or not rejected.read_bytes()
            raw["servers"]["local"]["command"] = sys.executable
            assert (await change(None, 1)).is_ok
            last = await call()
            assert [e.call_id for e in get_audit_entries().value] == [last]
            assert original.read_bytes() == before
            assert [
                json.loads(line)["call_id"]
                for line in replacement.read_text().splitlines()
            ] == [str(i) for i in (second, second, third, third, fourth, fourth)]

    asyncio.run(run())
