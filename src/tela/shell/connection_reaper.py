"""Reap detached, expired or explicitly idle MCP sessions after work settles."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from tela.core.models import ConnectionContext, TelaConfig
from tela.shell.connection_lifecycle import cleanup_connection_by_id
from tela.shell.gateway_runtime import (
    get_runtime_config,
    get_runtime_connections_snapshot,
    get_session_registry_snapshot,
)
from tela.shell.idle_shutdown import in_flight_count

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReaperConfig:
    """Zero session TTL disables idle reaping, not orphan or deadline reaping."""

    sweep_interval_seconds: float = 30.0
    native_idle_ttl_seconds: float = 0.0

    @classmethod
    def from_tela_config(cls, config: TelaConfig | None) -> ReaperConfig:
        if config is None:
            return cls()
        return cls(
            sweep_interval_seconds=config.reaper.sweep_interval_seconds,
            native_idle_ttl_seconds=config.reaper.native_idle_ttl_seconds,
        )


@dataclass(frozen=True)
class ReaperSweepOutcome:
    checked: int
    reaped_session_gone: list[str] = field(default_factory=list)
    reaped_stale: list[str] = field(default_factory=list)
    reaped_grant_expired: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _idle_since(connection: ConnectionContext) -> datetime:
    ts = datetime.fromisoformat(connection.last_activity or connection.connected_at)
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ConnectionReaper:
    """Sweep real MCP registrations; this is not the hard deadline admission gate."""

    def __init__(
        self,
        config: ReaperConfig | None = None,
        *,
        use_runtime_config: bool = False,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._config = config or ReaperConfig()
        self._use_runtime_config = use_runtime_config
        self._now = now
        self._task: asyncio.Task[None] | None = None

    def _effective_config(self) -> ReaperConfig:
        config = get_runtime_config() if self._use_runtime_config else None
        return self._config if config is None else ReaperConfig.from_tela_config(config)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._sweep_loop())

    async def stop(self) -> None:
        task = self._task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                if self._task is task:
                    self._task = None

    async def sweep(self) -> ReaperSweepOutcome:
        """Classify and remove without suspension between inspection and cleanup."""
        connections = get_runtime_connections_snapshot()
        sessions = get_session_registry_snapshot()
        now = self._now()
        ttl = self._effective_config().native_idle_ttl_seconds
        outcome = ReaperSweepOutcome(checked=len(connections))
        for conn in connections:
            cid = conn.connection_id
            if in_flight_count(cid):
                continue
            if conn.grant_expires_at is not None and now >= conn.grant_expires_at:
                reaped = outcome.reaped_grant_expired
            elif cid not in sessions:
                reaped = outcome.reaped_session_gone
            elif ttl > 0:
                try:
                    if (now - _idle_since(conn)).total_seconds() <= ttl:
                        continue
                except ValueError:
                    outcome.errors.append(f"bad activity timestamp for {cid}")
                    continue
                reaped = outcome.reaped_stale
            else:
                continue
            if cleanup_connection_by_id(cid):
                reaped.append(cid)
        return outcome

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self._effective_config().sweep_interval_seconds)
            outcome = await self.sweep()
            if (
                outcome.reaped_session_gone
                or outcome.reaped_grant_expired
                or outcome.reaped_stale
                or outcome.errors
            ):
                logger.info("Connection sweep: %s", outcome)
