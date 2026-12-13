"""Grant admission replaces the legacy initialize credentials; clientInfo is inert."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from test_mcp_auth_wire import Authority, INIT, headers, initialize, rpc

from tela.shell.gateway_runtime import get_runtime_connections_snapshot
from tela.shell.reload import on_config_changed


def test_unique_grant_profile_and_session_binding(tmp_path: Path) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        authority.add("unknown", "missing")
        authority.add("expired", seconds=-1)
        async with authority.serve() as client:
            for name, status in [("unknown", 403), ("expired", 401)]:
                assert (
                    await client.post("/mcp", headers=headers(name), json=INIT)
                ).status_code == status
            assert not get_runtime_connections_snapshot()
            bound = await initialize(client, "limited")
            sid = bound["Mcp-Session-Id"]
            (connection,) = get_runtime_connections_snapshot()
            assert connection.connection_id == sid and connection.profile_id == "empty"
            assert connection.grant_id == "limited" and connection.subject == "alice"
            assert connection.audience == "gateway" and connection.grant_expires_at
            assert "opaque" not in repr(connection)
            assert (await rpc(client, bound, "tools/list"))["result"]["tools"] == []
            other = await initialize(client)
            for method in ("POST", "GET", "DELETE"):
                for key in (
                    headers("other", other["Mcp-Session-Id"]),
                    headers("data", sid),
                ):
                    rejected = await client.request(
                        method, "/mcp", headers=key, json=INIT
                    )
                    assert rejected.status_code == 404
            assert "result" in await rpc(client, other, "tools/list")
            del authority.config.profiles["empty"]
            assert (await on_config_changed(authority.config)).is_ok
            for method in ("tools/list", "resources/list"):
                assert "error" in await rpc(client, bound, method)

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["expiry", "revocation"])
def test_hard_deadline_closes_live_sse_without_any_traffic(
    tmp_path: Path, reason: str
) -> None:
    async def run() -> None:
        authority = Authority(tmp_path)
        async with authority.serve() as client:
            authority.add("short", seconds=0.5 if reason == "expiry" else 60)
            bound = await initialize(client, "short")
            async with client.stream("GET", "/mcp", headers=bound) as stream:
                assert stream.status_code == 200
                if reason == "revocation":
                    authority.revoked.add("short")
                    assert (await on_config_changed(authority.config)).is_ok
                async with asyncio.timeout(2):
                    assert await stream.aread() == b""
            assert not get_runtime_connections_snapshot()
            for method in ("POST", "GET", "DELETE"):
                assert (
                    await client.request(method, "/mcp", headers=bound, json=INIT)
                ).status_code == 401
            authority.revoked.clear()
            authority.add("short")
            assert (
                await client.post("/mcp", headers=bound, json=INIT)
            ).status_code == 404

    asyncio.run(run())
