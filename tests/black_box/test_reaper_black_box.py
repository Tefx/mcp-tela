"""Run a real MCP request through the public session and lifecycle seams."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from mcp import McpError
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session

from tela.core.models import ConnectionContext, CredentialRole, VerifiedGrant
from tela.shell.connection_lifecycle import cleanup_connection_by_id, dispatch_work
from tela.shell.connection_reaper import ConnectionReaper, ReaperConfig
from tela.shell.gateway_runtime import (
    add_runtime_connection,
    capture_session,
    clear_runtime_connections,
    get_captured_session,
    get_runtime_connections_snapshot,
    release_session,
)
from tela.shell.http_auth import GrantVerifier
from tela.shell.idle_shutdown import (
    in_flight_count,
    init_idle_manager,
    refresh_process_idle,
    shutdown_idle_manager,
)


@pytest.mark.parametrize("end", ["expired", "orphaned", "removed"])
def test_end_of_session_cannot_reap_active_work_or_make_process_idle(end):
    async def run():
        cid = "conn_mcp"
        t = datetime(2026, 1, 1, tzinfo=UTC)
        deadline = t + timedelta(seconds=5)

        def now():
            return t

        grant = VerifiedGrant(
            grant_id="data",
            grant_digest="digest",
            subject="alice",
            audience="gateway",
            role=CredentialRole.DATA,
            profile_id="work",
            expires_at=deadline,
        )
        connection = ConnectionContext(
            connection_id=cid,
            profile_id="work",
            connected_at=(t - timedelta(hours=1)).isoformat(),
            grant_id=grant.grant_id,
            grant_digest=grant.grant_digest,
            subject=grant.subject,
            audience=grant.audience,
            grant_expires_at=deadline,
        )
        verifier = GrantVerifier(
            audience="gateway",
            lookup=lambda _: grant,
            is_revoked=lambda _: False,
            now=now,
        )
        server = Server("reaper")
        entered, settle, shutdown = asyncio.Event(), asyncio.Event(), asyncio.Event()
        effects: list[str] = []
        reaper = ConnectionReaper(ReaperConfig(native_idle_ttl_seconds=1), now=now)

        @server.list_tools()
        async def list_tools():
            session = server.request_context.session
            captured = capture_session(
                cid, session, verifier=verifier, on_gap=lambda: None
            )
            if captured.is_err:
                raise PermissionError(captured.error)
            with dispatch_work(cid, now=now):
                entered.set()
                await settle.wait()
                effects.append("settled")
            # This harness owns transport delivery; the reaper does not grant it.
            raise PermissionError("session ended")

        async def on_shutdown():
            shutdown.set()

        add_runtime_connection(connection)
        manager = await init_idle_manager(0.02, on_shutdown)
        refresh_process_idle()
        try:
            async with create_connected_server_and_client_session(server) as client:
                request = asyncio.create_task(client.list_tools())
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    # Even an explicit session TTL cannot remove active work.
                    assert (await reaper.sweep()).reaped_stale == []
                    if end == "expired":
                        t = deadline
                    elif end == "orphaned":
                        release_session(cid)
                    else:
                        assert cleanup_connection_by_id(cid)
                        assert manager.connection_count == 0
                    active = await reaper.sweep()
                    assert (
                        active.reaped_grant_expired
                        == active.reaped_session_gone
                        == active.reaped_stale
                        == []
                    )
                    assert in_flight_count(cid) == 1
                    with pytest.raises(PermissionError):
                        with dispatch_work(cid, now=now):
                            pytest.fail("a closed or expired binding admitted new work")
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(shutdown.wait(), 0.06)
                    settle.set()
                    with pytest.raises(McpError, match="session ended"):
                        await asyncio.wait_for(request, 1)
                    assert effects == ["settled"] and in_flight_count() == 0
                    swept = await reaper.sweep()
                    assert swept.reaped_grant_expired == (
                        [cid] if end == "expired" else []
                    )
                    assert swept.reaped_session_gone == (
                        [cid] if end == "orphaned" else []
                    )
                    assert get_captured_session(cid).is_err
                    assert get_runtime_connections_snapshot() == []
                    await asyncio.wait_for(shutdown.wait(), 1)
                finally:
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
        finally:
            await shutdown_idle_manager()
            clear_runtime_connections()

    asyncio.run(run())


def test_periodic_reaper_starts_and_stops_idempotently_and_restarts():
    async def run():
        swept = asyncio.Event()

        def now():
            swept.set()
            return datetime.now(UTC)

        reaper = ConnectionReaper(ReaperConfig(sweep_interval_seconds=0.01), now=now)
        try:
            await reaper.stop()
            for cid in ("conn_first", "conn_second"):
                add_runtime_connection(
                    ConnectionContext(
                        connection_id=cid,
                        profile_id="work",
                        connected_at="2026-01-01T00:00:00Z",
                    )
                )
                await reaper.start()
                await reaper.start()
                await asyncio.wait_for(swept.wait(), 1)
                assert get_runtime_connections_snapshot() == []
                await reaper.stop()
                await reaper.stop()
                swept.clear()
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(swept.wait(), 0.03)
        finally:
            await reaper.stop()
            clear_runtime_connections()

    asyncio.run(run())
