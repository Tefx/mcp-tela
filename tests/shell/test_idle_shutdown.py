"""Process-idle timing is separate from connection and work lifetime."""

import asyncio

import pytest

from tela.core.models import ConnectionContext
from tela.shell.connection_lifecycle import cleanup_connection_by_id
from tela.shell.gateway_runtime import add_runtime_connection, clear_runtime_connections
from tela.shell.idle_shutdown import (
    get_idle_manager,
    init_idle_manager,
    refresh_process_idle,
    shutdown_idle_manager,
)


async def add_connection(connection_id: str) -> None:
    add_runtime_connection(
        ConnectionContext(
            connection_id=connection_id,
            profile_id="dev",
            connected_at="2026-01-01T00:00:00Z",
        )
    )
    refresh_process_idle()


@pytest.mark.parametrize("timeout", [0, -1])
def test_disabled_process_idle_never_shutdown(timeout):
    async def run():
        expired = asyncio.Event()

        async def shutdown():
            expired.set()

        await init_idle_manager(timeout, shutdown)
        try:
            await add_connection("conn_session")
            assert cleanup_connection_by_id("conn_session")
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(expired.wait(), 0.02)
        finally:
            await shutdown_idle_manager()
            clear_runtime_connections()

    asyncio.run(run())


def test_session_arrival_cancels_pending_shutdown_and_final_removal_rearms_it():
    async def run():
        expired = asyncio.Event()

        async def shutdown():
            expired.set()

        manager = await init_idle_manager(0.02, shutdown)
        try:
            await asyncio.gather(*(add_connection(f"conn_{i}") for i in range(4)))
            assert manager.connection_count == 4
            for i in range(3):
                assert cleanup_connection_by_id(f"conn_{i}")
            assert manager.connection_count == 1
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(expired.wait(), 0.06)
            assert cleanup_connection_by_id("conn_3")
            assert not cleanup_connection_by_id("conn_3")
            await asyncio.wait_for(expired.wait(), 1)
            assert manager.connection_count == 0
        finally:
            await shutdown_idle_manager()
            clear_runtime_connections()

    asyncio.run(run())


def test_singleton_close_is_idempotent_and_cancels_armed_deadline():
    async def run():
        expired = asyncio.Event()

        async def shutdown():
            expired.set()

        assert get_idle_manager() is None
        manager = await init_idle_manager(0.02, shutdown)
        assert manager is get_idle_manager() and manager.timeout_seconds == 0.02
        with pytest.raises(RuntimeError, match="already initialized"):
            await init_idle_manager(0.02, shutdown)
        await asyncio.gather(shutdown_idle_manager(), shutdown_idle_manager())
        await shutdown_idle_manager()
        assert get_idle_manager() is None
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(expired.wait(), 0.06)

    asyncio.run(run())
