"""Read-only health and operator handlers for mounting on the HTTP gateway.

Supply the grant attached by ``http_auth.get_verified_grant`` (never request
body data). Operator projections describe data-plane policy, not operator
permission to execute tools or read their documents.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal

from tela import __version__
from tela.core.catalog import CatalogTool
from tela.core.errors import GATEWAY_NOT_STARTED, PROFILE_NOT_FOUND
from tela.core.models import (
    AuditEntry,
    ConnectionContext,
    CredentialRole,
    GatewayStatus,
    HealthResponse,
    VerifiedGrant,
)
from tela.core.classification import (
    ClientAttachment,
    Recoverability,
    classify_attachment_display_state,
)
from tela.shell.adr008_registry_events import read_attachment_registry
from tela.shell.audit import (
    AuditPage,
    audit_query,
    audit_query_paginated,
    get_recent_audit_entries,
)
from tela.shell.authorization_explain import handle_authorization_explain
from tela.shell.gateway_lifecycle import (
    LifecycleStatusFacts,
    ProviderObservation,
    read_lifecycle_status_facts,
)
from tela.shell.gateway_runtime import (
    get_authorized_view,
    get_runtime_status_snapshot,
    is_runtime_running,
)
from tela.shell.http_auth import AUTH_ERROR
from tela.shell.idle_shutdown import in_flight_count
from tela.shell.result import Result

_NOT_STARTED = f"{GATEWAY_NOT_STARTED}: gateway runtime unavailable"


def _is_operator(grant: VerifiedGrant | None) -> bool:
    return (
        isinstance(grant, VerifiedGrant)
        and grant.role is CredentialRole.OPERATOR
        and not grant.revoked
    )


@dataclass(frozen=True)
class OperatorConnection:
    """Operational connection facts, never credentials or clientInfo claims."""

    connection_id: str
    profile_id: str
    connected_at: str
    last_activity: str
    tool_call_count: int
    grant_expires_at: datetime | None
    in_flight: int


def _connection_payload(connection: ConnectionContext) -> OperatorConnection:
    return OperatorConnection(
        connection_id=connection.connection_id,
        profile_id=connection.profile_id,
        connected_at=connection.connected_at,
        last_activity=connection.last_activity,
        tool_call_count=connection.tool_call_count,
        grant_expires_at=connection.grant_expires_at,
        in_flight=in_flight_count(connection.connection_id),
    )


class OperatorStatusResponse(GatewayStatus):
    connections: list[OperatorConnection]
    audit_entries: list[AuditEntry]
    inventory: dict[str, ProviderObservation]
    in_flight: int


@dataclass(frozen=True)
class OperatorProbeSnapshot:
    running: bool
    state: str
    degraded_reason: str | None
    active_connections: int
    connections: list[OperatorConnection]
    inventory: dict[str, ProviderObservation]
    in_flight: int


def client_attachment_payload(attachment: ClientAttachment) -> dict[str, object]:
    return attachment.model_dump(mode="json")


def operator_audit_payload(page: AuditPage) -> dict[str, object]:
    return {
        "entries": [entry.model_dump(mode="json") for entry in page.entries],
        "next_cursor": page.next_cursor,
        "has_more": page.has_more,
    }


def operator_probe_payload(snapshot: OperatorProbeSnapshot) -> dict[str, object]:
    payload = asdict(snapshot)
    for row, connection in zip(
        payload["connections"], snapshot.connections, strict=True
    ):
        if (deadline := connection.grant_expires_at) is not None:
            row["grant_expires_at"] = deadline.isoformat()
    return payload


def handle_health() -> HealthResponse:
    """GET /health; independent of startup, inventory, audit and credential I/O."""
    return HealthResponse(ok=True, pid=os.getpid(), version=__version__)


def _running(facts: LifecycleStatusFacts) -> bool:
    return facts.snapshot.config is not None and facts.snapshot.running


def handle_status(
    *, grant: VerifiedGrant | None
) -> Result[OperatorStatusResponse, str]:
    """GET /status: operator-only runtime status; performs no downstream probe."""
    if not _is_operator(grant):
        return Result(error=AUTH_ERROR)
    facts = read_lifecycle_status_facts()
    if not _running(facts):
        return Result(error=_NOT_STARTED)
    entries = get_recent_audit_entries()
    if entries.value is None:
        return Result(error="AUDIT_QUERY_ERROR: recent audit unavailable")
    start = facts.snapshot.start_time
    return Result(
        value=OperatorStatusResponse(
            uptime_seconds=time.monotonic() - start if start is not None else 0.0,
            server_count=facts.server_count,
            connected_servers=list(facts.connected_servers),
            active_connections=facts.active_connections,
            profile_count=facts.profile_count,
            total_tool_calls=facts.total_tool_calls,
            state=facts.state,
            degraded_reason=facts.degraded_reason,
            connections=[_connection_payload(c) for c in facts.snapshot.connections],
            audit_entries=entries.value,
            inventory=facts.inventory,
            in_flight=in_flight_count(),
        )
    )


def handle_operator_probe(
    *,
    grant: VerifiedGrant | None,
    timeout_seconds: float = 5.0,
) -> Result[OperatorProbeSnapshot, str]:
    """Observe the live runtime once, without retries, recovery or mutation."""
    if not _is_operator(grant):
        return Result(error=AUTH_ERROR)
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        return Result(
            error="INVALID_PARAMETER: timeout_seconds must be positive and finite"
        )
    facts = read_lifecycle_status_facts()
    if not _running(facts):
        return Result(error=_NOT_STARTED)
    return Result(
        value=OperatorProbeSnapshot(
            running=True,
            state=facts.state,
            degraded_reason=facts.degraded_reason,
            active_connections=facts.active_connections,
            connections=[_connection_payload(c) for c in facts.snapshot.connections],
            inventory=facts.inventory,
            in_flight=in_flight_count(),
        )
    )


async def handle_operator_clients(
    *,
    grant: VerifiedGrant | None,
) -> Result[list[ClientAttachment], str]:
    """Read local diagnostics independently of live sessions, without creating files."""
    if not _is_operator(grant):
        return Result(error=AUTH_ERROR)
    snapshot = get_runtime_status_snapshot()
    if snapshot.config is None or not snapshot.running:
        return Result(error=_NOT_STARTED)
    registry = await asyncio.to_thread(read_attachment_registry)
    if registry.value is None:
        return Result(
            error="ATTACHMENT_REGISTRY_READ_ERROR: client attachments unavailable"
        )
    clients: list[ClientAttachment] = []
    for attachment in registry.value.attachments:
        stale = (
            attachment.stale_candidate
            or attachment.recoverability == Recoverability.STALE
        )
        display = classify_attachment_display_state(
            attachment.runtime_state,
            attachment.recoverability,
            stale,
            attachment.unknown_state,
        )
        clients.append(
            attachment.model_copy(
                update={"display_state": display, "stale_candidate": stale}
            )
        )
    return Result(value=clients)


async def handle_operator_audit(
    *,
    grant: VerifiedGrant | None,
    cursor: str | None = None,
    limit: int | None = None,
    since: str | None = None,
    window: str | None = None,
) -> Result[AuditPage, str]:
    """Page forward from the oldest match unless explicitly asked for recent entries."""
    if not _is_operator(grant):
        return Result(error=AUTH_ERROR)
    if window is None:
        return await audit_query_paginated(cursor=cursor, limit=limit, since=since)
    if window != "recent" or cursor is not None:
        return Result(error="INVALID_PARAMETER: expected window=recent without cursor")
    recent = await audit_query(since=since, limit=limit)
    if recent.value is None:
        return Result(error=recent.error)
    return Result(value=AuditPage(recent.value, None, False))


def handle_operator_authorization_explain(
    *, grant: VerifiedGrant | None, profile_id: str | None = None
) -> Result[dict[str, object], str]:
    """Explain current profile decisions without granting data-plane access."""
    if not _is_operator(grant):
        return Result(error=AUTH_ERROR)
    if profile_id is not None and not profile_id.strip():
        return Result(error="INVALID_PARAMETER: profile_id must be a non-empty string")
    if not is_runtime_running():
        return Result(error=_NOT_STARTED)
    return handle_authorization_explain(profile_id=profile_id)


ProjectionGroup = Literal["profile", "provider", "family", "tool"]
ProjectionState = Literal["available", "empty", "partial", "not_probed", "unavailable"]
PROJECTION_MAX_LIMIT = 100


def _json_bytes(value: object) -> int:
    return len(
        json.dumps(
            value,
            separators=(",", ":"),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
    )


@dataclass
class ProjectionSize:
    count: int = 0
    total_bytes: int = 0
    input_bytes: int = 0
    output_bytes: int = 0
    description_bytes: int = 0

    def add(self, other: ProjectionSize) -> None:
        self.count += other.count
        self.total_bytes += other.total_bytes
        self.input_bytes += other.input_bytes
        self.output_bytes += other.output_bytes
        self.description_bytes += other.description_bytes


def _tool_size(tool: CatalogTool) -> ProjectionSize:
    definition = tool.mcp_definition()
    return ProjectionSize(
        count=1,
        total_bytes=_json_bytes(definition),
        input_bytes=_json_bytes(definition["inputSchema"]),
        output_bytes=_json_bytes(definition["outputSchema"])
        if "outputSchema" in definition
        else 0,
        description_bytes=_json_bytes(definition["description"])
        if "description" in definition
        else 0,
    )


@dataclass(frozen=True)
class ProjectionRow:
    profile_id: str | None = None
    provider_id: str | None = None
    family: str | None = None
    tool_name: str | None = None
    raw_name: str | None = None


def _row_key(
    group_by: ProjectionGroup, profile: str, tool: CatalogTool
) -> ProjectionRow:
    if group_by == "profile":
        return ProjectionRow(profile_id=profile)
    if group_by == "provider":
        return ProjectionRow(provider_id=tool.server_name)
    if group_by == "family":
        return ProjectionRow(family=tool.family)
    return ProjectionRow(
        profile, tool.server_name, tool.family, tool.name, tool.raw_name
    )


def _row_order(row: ProjectionRow) -> tuple[str, ...]:
    return tuple(
        value
        for value in (
            row.profile_id,
            row.provider_id,
            row.family,
            row.tool_name,
            row.raw_name,
        )
        if value is not None
    )


@dataclass(frozen=True)
class ProjectionEntry:
    key: ProjectionRow
    size: ProjectionSize


@dataclass(frozen=True)
class ProjectionPage:
    group_by: ProjectionGroup
    state: ProjectionState
    providers_available: int
    providers_not_probed: int
    providers_unavailable: int
    totals: ProjectionSize | None
    entries: list[ProjectionEntry] | None
    next_cursor: str | None


def handle_operator_projection(
    *,
    grant: VerifiedGrant | None,
    group_by: ProjectionGroup = "profile",
    profile_id: str | None = None,
    provider_id: str | None = None,
    family: str | None = None,
    tool_name: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> Result[ProjectionPage, str]:
    """Measure authorized final tool definitions (bytes, NOT tokens).

    Sum each complete MCP definition serialized as sorted-key, compact JSON,
    using literal Unicode encoded as UTF-8 (no list/container/envelope bytes).
    Breakdown measures the serialized *values* of inputSchema, outputSchema
    and description (absent = zero); the total also includes keys and all
    other fields. Each visible (profile, tool) contributes once; grouping
    across profiles counts shared tools once per profile. No schemas or
    provider documents are returned. Filters are exact and tool_name is the
    exposed name. Rows sort lexicographically by the displayed key (tool:
    profile/provider/family/exposed/raw). A cursor is a decimal row offset in
    the same query over the live catalog, not a pinned snapshot; restart after
    catalog changes. Totals cover all matching rows, before pagination.
    """
    if not _is_operator(grant):
        return Result(error=AUTH_ERROR)
    if type(limit) is not int or not 1 <= limit <= PROJECTION_MAX_LIMIT:
        return Result(error="INVALID_PARAMETER: limit must be between 1 and 100")
    if group_by not in ("profile", "provider", "family", "tool"):
        return Result(error="INVALID_PARAMETER: unknown projection grouping")
    offset = 0
    if cursor is not None:
        if not (1 <= len(cursor) <= 12 and cursor.isascii() and cursor.isdecimal()):
            return Result(error="INVALID_PARAMETER: invalid projection cursor")
        offset = int(cursor)

    facts = read_lifecycle_status_facts()
    config = facts.snapshot.config
    if config is None or not facts.snapshot.running:
        return Result(error=_NOT_STARTED)
    if profile_id is not None and profile_id not in config.profiles:
        return Result(error=f"{PROFILE_NOT_FOUND}: profile not configured")
    if provider_id is not None and provider_id not in config.servers:
        return Result(error="PROVIDER_NOT_FOUND: provider not configured")
    scope = (
        [facts.inventory[provider_id]]
        if provider_id is not None
        else list(facts.inventory.values())
    )
    available = scope.count("available")
    not_probed = scope.count("not_probed")
    unavailable = scope.count("unavailable")
    if not available and (unavailable or not_probed):
        return Result(
            value=ProjectionPage(
                group_by,
                "unavailable" if unavailable else "not_probed",
                available,
                not_probed,
                unavailable,
                None,
                None,
                None,
            )
        )

    totals = ProjectionSize()
    groups: dict[ProjectionRow, ProjectionSize] = {}
    tool_sizes: dict[str, ProjectionSize] = {}
    for profile in [profile_id] if profile_id is not None else sorted(config.profiles):
        view = get_authorized_view(profile, documentation=False)
        if view is None:
            return Result(
                error="PROJECTION_UNAVAILABLE: profile projection unavailable"
            )
        for tool in view.tools.values():
            if (
                (provider_id is not None and tool.server_name != provider_id)
                or (family is not None and tool.family != family)
                or (tool_name is not None and tool.name != tool_name)
            ):
                continue
            size = tool_sizes.get(tool.name)
            if size is None:
                try:
                    size = _tool_size(tool)
                except (ValueError, TypeError, RecursionError):
                    return Result(
                        error="PROJECTION_UNAVAILABLE: cannot serialize tool definition"
                    )
                tool_sizes[tool.name] = size
            totals.add(size)
            groups.setdefault(_row_key(group_by, profile, tool), ProjectionSize()).add(
                size
            )

    keys = sorted(groups, key=_row_order)
    if offset and offset >= len(keys):
        return Result(
            error="INVALID_PARAMETER: projection cursor outside current results"
        )
    end = offset + limit
    state: ProjectionState = (
        "partial" if unavailable or not_probed else "available" if keys else "empty"
    )
    return Result(
        value=ProjectionPage(
            group_by,
            state,
            available,
            not_probed,
            unavailable,
            totals,
            [ProjectionEntry(key, groups[key]) for key in keys[offset:end]],
            str(end) if end < len(keys) else None,
        )
    )
