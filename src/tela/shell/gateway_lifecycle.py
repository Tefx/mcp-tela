"""Lifecycle authority surface for status/readiness facts.

This module is the single authority for lifecycle/discovery/readiness facts
consumed by gateway status surfaces.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from tela.shell.result import Result
from tela.shell.downstream import get_all_tools, get_downstream_startup_snapshot
from tela.shell.gateway_runtime import (
    RuntimeStatusSnapshot,
    get_runtime_status_snapshot,
)


@dataclass(frozen=True)
class LifecycleStatusFacts:
    """Authoritative lifecycle and readiness facts for status consumers."""

    snapshot: RuntimeStatusSnapshot
    server_count: int
    profile_count: int
    connected_servers: tuple[str, ...]
    active_connections: int
    total_tool_calls: int
    state: str
    degraded_reason: str | None
    inventory: dict[str, ProviderObservation]


ProviderObservation = Literal["available", "not_probed", "unavailable"]


def read_lifecycle_status_facts() -> LifecycleStatusFacts:
    """Return authoritative status facts from runtime snapshot and live inventory."""
    snapshot = get_runtime_status_snapshot()
    configured_servers = set(snapshot.config.servers) if snapshot.config else set()
    connected_servers = tuple(sorted(configured_servers.intersection(get_all_tools())))
    server_count = len(configured_servers)
    profile_count = len(snapshot.config.profiles) if snapshot.config else 0
    startup = get_downstream_startup_snapshot()
    attempted_servers = set(startup.attempted_servers) - set(
        startup.in_progress_servers
    )
    available = set(connected_servers)
    inventory: dict[str, ProviderObservation] = {
        name: (
            "available"
            if name in available
            else "unavailable"
            if name in attempted_servers
            else "not_probed"
        )
        for name in sorted(configured_servers)
    }

    if not snapshot.running:
        state = "warming"
        degraded_reason = None
    elif server_count == 0:
        state = "ready"
        degraded_reason = None
    elif startup.in_progress_servers:
        state = "warming"
        degraded_reason = None
    elif connected_servers:
        if startup.degraded_reason is not None:
            state = "degraded"
            degraded_reason = startup.degraded_reason
        elif len(connected_servers) < server_count:
            state = "degraded"
            degraded_reason = "downstream_not_fully_converged"
        else:
            state = "ready"
            degraded_reason = None
    elif not configured_servers.issubset(attempted_servers):
        state = "warming"
        degraded_reason = None
    elif startup.degraded_reason is not None:
        state = "degraded"
        degraded_reason = startup.degraded_reason
    elif startup.complete:
        state = "degraded"
        degraded_reason = "startup_convergence_no_connected_providers"
    else:
        state = "warming"
        degraded_reason = None

    return LifecycleStatusFacts(
        snapshot=snapshot,
        server_count=server_count,
        profile_count=profile_count,
        connected_servers=connected_servers,
        active_connections=len(snapshot.connections),
        total_tool_calls=snapshot.total_tool_calls,
        state=state,
        degraded_reason=degraded_reason,
        inventory=inventory,
    )


def get_lifecycle_status_facts() -> Result[LifecycleStatusFacts, str]:
    """Compatibility boundary for http_auth and the pre-cutover gateway."""
    return Result(value=read_lifecycle_status_facts())
