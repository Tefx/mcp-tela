"""Lifecycle authority surface for status/readiness facts.

This module is the single authority for lifecycle/discovery/readiness facts
consumed by gateway status surfaces.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from tela.core.downstream_startup import DownstreamStartupSnapshot
from tela.shell.downstream import (
    get_downstream_startup_snapshot,
    get_published_server_names,
)
from tela.shell.gateway_runtime import (
    RuntimePhase,
    RuntimeStatusSnapshot,
    get_runtime_lifecycle_inputs,
    get_runtime_status_snapshot,
)

LifecycleState = Literal["warming", "ready", "degraded"]


@dataclass(frozen=True)
class LifecycleStatusFacts:
    """Authoritative lifecycle and readiness facts for status consumers."""

    snapshot: RuntimeStatusSnapshot
    server_count: int
    profile_count: int
    connected_servers: tuple[str, ...]
    active_connections: int
    total_tool_calls: int
    state: LifecycleState
    degraded_reason: str | None
    inventory: dict[str, ProviderObservation]


ProviderObservation = Literal["available", "not_probed", "unavailable"]


def _classify_lifecycle(
    running: bool,
    configured: set[str],
    connected: set[str],
    startup: DownstreamStartupSnapshot,
) -> tuple[LifecycleState, str | None]:
    if not running:
        return "warming", None
    if not configured:
        return "ready", None
    if startup.in_progress_servers:
        return "warming", None
    if not connected and not configured.issubset(startup.attempted_servers):
        return "warming", None
    if startup.degraded_reason is not None:
        return "degraded", startup.degraded_reason
    if connected:
        if connected != configured:
            return "degraded", "downstream_not_fully_converged"
        return "ready", None
    if startup.complete:
        return "degraded", "startup_convergence_no_connected_providers"
    return "warming", None


def get_mcp_admission_state() -> LifecycleState | Literal["terminal"]:
    """Classify admission without extending the public operator vocabulary."""
    phase, configured = get_runtime_lifecycle_inputs()
    if phase is RuntimePhase.TERMINAL:
        return "terminal"
    startup = get_downstream_startup_snapshot()
    # For a prepared initial startup with providers, the pool tracks them until
    # either publishing every attempt (including failed providers) or rejecting
    # the candidate. It clears tracking before draining the rejected handles,
    # so no tracked or published attempts here is already a terminal refusal.
    if (
        phase is RuntimePhase.STARTING
        and configured
        and startup.complete
        and configured.isdisjoint(startup.attempted_servers)
    ):
        return "terminal"
    state, _ = _classify_lifecycle(
        phase.running,
        configured,
        configured.intersection(get_published_server_names()),
        startup,
    )
    return state


def read_lifecycle_status_facts() -> LifecycleStatusFacts:
    """Return authoritative status facts from runtime snapshot and live inventory."""
    snapshot = get_runtime_status_snapshot()
    configured_servers = set(snapshot.config.servers) if snapshot.config else set()
    connected_servers = configured_servers.intersection(get_published_server_names())
    profile_count = len(snapshot.config.profiles) if snapshot.config else 0
    startup = get_downstream_startup_snapshot()
    attempted_servers = set(startup.attempted_servers) - set(
        startup.in_progress_servers
    )
    inventory: dict[str, ProviderObservation] = {
        name: (
            "available"
            if name in connected_servers
            else "unavailable"
            if name in attempted_servers
            else "not_probed"
        )
        for name in sorted(configured_servers)
    }

    state, degraded_reason = _classify_lifecycle(
        snapshot.running, configured_servers, connected_servers, startup
    )
    return LifecycleStatusFacts(
        snapshot=snapshot,
        server_count=len(configured_servers),
        profile_count=profile_count,
        connected_servers=tuple(sorted(connected_servers)),
        active_connections=len(snapshot.connections),
        total_tool_calls=snapshot.total_tool_calls,
        state=state,
        degraded_reason=degraded_reason,
        inventory=inventory,
    )
