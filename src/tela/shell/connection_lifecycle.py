"""MCP connection teardown and dispatch settlement on the gateway event loop."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from tela.shell.gateway_runtime import (
    get_runtime_connections_snapshot,
    get_captured_session,
    remove_runtime_connection,
    touch_connection_activity,
)
from tela.shell.idle_shutdown import refresh_process_idle, track_in_flight


def cleanup_connection_by_id(connection_id: str) -> bool:
    """Remove the runtime connection and release its registration atomically.

    The transport owner closes the session. Removing its registration stops
    admission, but does not erase work still settling for that session.
    """
    removed = remove_runtime_connection(connection_id)  # also releases the session
    refresh_process_idle()
    return removed


def _utc_now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def dispatch_work(
    connection_id: str,
    *,
    now: Callable[[], datetime] = _utc_now,
) -> Iterator[None]:
    """Track admitted work through settlement (including errors/cancellation).

    The MCP caller must first revalidate the grant against its live authority
    and must not suspend between revalidation, this gate and dispatch.
    """
    connection = next(
        (
            c
            for c in get_runtime_connections_snapshot()
            if c.connection_id == connection_id
        ),
        None,
    )
    deadline = connection.grant_expires_at if connection is not None else None
    if (
        deadline is None
        or now() >= deadline
        or get_captured_session(connection_id).is_err
    ):
        raise PermissionError("connection no longer admits work")
    with track_in_flight(connection_id):
        try:
            yield
        finally:
            touch_connection_activity(connection_id, now().isoformat())
