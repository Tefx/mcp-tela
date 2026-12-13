"""Process idle uses live MCP connections and independently settling work.

All transitions run on the gateway event loop. Call ``refresh_process_idle``
after publishing a session; cleanup and the dispatch scope notify directly.
The launcher owns process ownership checks. The idle callback should signal
stop before its first suspension; the launcher then owns teardown.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager

from tela.shell.gateway_runtime import get_runtime_connections_snapshot

logger = logging.getLogger(__name__)
_in_flight: Counter[str] = Counter()


def in_flight_count(connection_id: str | None = None) -> int:
    """Return the per-session or process-wide count of unsettled work."""
    return _in_flight.total() if connection_id is None else _in_flight[connection_id]


@contextmanager
def track_in_flight(connection_id: str) -> Iterator[None]:
    """Internal accounting scope; admission belongs to connection_lifecycle."""
    _in_flight[connection_id] += 1
    try:
        refresh_process_idle()
        yield
    finally:
        _in_flight[connection_id] -= 1
        if not _in_flight[connection_id]:
            del _in_flight[connection_id]
        refresh_process_idle()


class IdleShutdownManager:
    """Schedule one idle deadline while both live connections and work are zero."""

    def __init__(
        self,
        timeout_seconds: float,
        shutdown_callback: Callable[[], Awaitable[None]],
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._shutdown_callback = shutdown_callback
        self._timer: asyncio.Task[None] | None = None
        self._shutdown: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def connection_count(self) -> int:
        return len(get_runtime_connections_snapshot())

    def _busy(self) -> bool:
        return bool(in_flight_count() or self.connection_count)

    def refresh(self) -> None:
        """Observe a lifecycle change without resetting an uninterrupted idle period."""
        if self._closed or self.timeout_seconds <= 0 or self._shutdown is not None:
            return
        if self._busy():
            self._cancel_timer()
        elif self._timer is None:
            self._timer = asyncio.create_task(self._wait_for_idle_deadline())

    def _cancel_timer(self) -> asyncio.Task[None] | None:
        task = self._timer
        if task is not None:
            task.cancel()
            self._timer = None
        return task

    async def _wait_for_idle_deadline(self) -> None:
        await asyncio.sleep(self.timeout_seconds)
        self._timer = None
        if not self._busy():
            self._shutdown = asyncio.current_task()
            try:
                await self._shutdown_callback()
            except Exception:
                logger.exception("Idle shutdown callback failed")

    async def close(self) -> None:
        """Disarm the timer and settle an already-started shutdown callback."""
        self._closed = True
        if (timer := self._cancel_timer()) is not None:
            await asyncio.gather(timer, return_exceptions=True)
        if self._shutdown is not None and self._shutdown is not asyncio.current_task():
            await self._shutdown


_manager: IdleShutdownManager | None = None


def get_idle_manager() -> IdleShutdownManager | None:
    return _manager


def refresh_process_idle() -> None:
    if _manager is not None:
        _manager.refresh()


async def init_idle_manager(
    timeout_seconds: float,
    shutdown_callback: Callable[[], Awaitable[None]],
) -> IdleShutdownManager:
    global _manager
    if _manager is not None:
        raise RuntimeError("idle shutdown manager already initialized")
    manager = IdleShutdownManager(timeout_seconds, shutdown_callback)
    manager.refresh()
    _manager = manager
    return manager


async def shutdown_idle_manager() -> None:
    global _manager
    if (manager := _manager) is not None:
        try:
            await manager.close()
        finally:
            if _manager is manager:
                _manager = None
