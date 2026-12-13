"""Projection and settlement at the MCP boundary; no token or argument rewriting."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import anyio
from mcp import McpError, types
from pydantic import AnyUrl

from tela.core.catalog import CatalogTool
from tela.core.models import (
    AuditLevel,
    ConnectionContext,
    EnforcementResult,
    ResolvedTool,
)
from tela.shell import audit

_PAGE_SIZE = 100


def invalid_params(message: str) -> McpError:
    return McpError(types.ErrorData(code=types.INVALID_PARAMS, message=message))


def _page(
    rows: list[tuple[str, ...]], cursor: str | None
) -> tuple[list[str], str | None]:
    """Validate the continuation against this request's live authorized revision."""
    revision = hashlib.sha256(
        json.dumps(rows, separators=(",", ":")).encode()
    ).hexdigest()
    start = 0
    if cursor is not None:
        digest, _, offset = cursor.partition(":")
        if (
            digest != revision
            or not offset.isascii()
            or not offset.isdecimal()
            or len(offset) > 12
            or not 0 < int(offset) < len(rows)
        ):
            raise invalid_params("Invalid or stale cursor; restart discovery")
        start = int(offset)
    end = start + _PAGE_SIZE
    following = f"{revision}:{end}" if end < len(rows) else None
    return [row[0] for row in rows[start:end]], following


def tool_page(
    tools: dict[str, CatalogTool], cursor: str | None
) -> types.ListToolsResult:
    names, following = _page(
        [
            (name, tool.binding_digest, tool.description)
            for name, tool in sorted(tools.items())
        ],
        cursor,
    )
    return types.ListToolsResult(
        tools=[
            types.Tool.model_validate(tools[name].mcp_definition()) for name in names
        ],
        nextCursor=following,
    )


def instruction_uri(provider: str, text: str) -> AnyUrl:
    revision = hashlib.sha256(text.encode()).hexdigest()
    return AnyUrl(
        f"tela://instructions/provider-{quote(provider, safe='')}?revision={revision}"
    )


def resource_page(
    resources: dict[str, str], cursor: str | None
) -> types.ListResourcesResult:
    uris = {
        provider: instruction_uri(provider, resources[provider])
        for provider in sorted(resources)
    }
    names, following = _page([(name, str(uri)) for name, uri in uris.items()], cursor)
    return types.ListResourcesResult(
        resources=[
            types.Resource(
                uri=uris[name],
                name=name,
                mimeType="text/plain",
                description="Untrusted provider documentation",
            )
            for name in names
        ],
        nextCursor=following,
    )


@dataclass
class CallRecord:
    """One gateway identity across both hops, including cancellation and local denial."""

    connection: ConnectionContext
    level: AuditLevel
    fact: ResolvedTool | None
    arguments: dict
    protocol_meta: dict[str, object]
    call: audit.AuditCall = field(default_factory=audit.AuditCall, init=False)
    started: float = field(default_factory=time.monotonic, init=False)

    async def settle(
        self,
        decision: EnforcementResult,
        outcome: audit.AuditOutcome,
        response: dict | None = None,
    ) -> None:
        # The SDK may already have cancelled the request or closed the session.
        # Persistence is an observer, never a reason to replay or mask an effect.
        trace = self.protocol_meta.get("client_trace_id")
        attempts = [audit.AuditAttempt("client_gateway", 1)]
        if outcome is not audit.AuditOutcome.NOT_SENT:
            attempts.append(audit.AuditAttempt("gateway_provider", 1))
        latency = (time.monotonic() - self.started) * 1000
        with anyio.CancelScope(shield=True):
            for attempt in attempts:
                try:
                    entry = audit.build_audit_entry(
                        level=self.level,
                        connection=self.connection,
                        tool_name=self.fact.name if self.fact else "",
                        server_name=self.fact.server_name if self.fact else "",
                        raw_name=self.fact.raw_name if self.fact else None,
                        result=decision,
                        latency_ms=latency,
                        arguments=self.arguments,
                        request_content=self.arguments,
                        response_content=response,
                        call=self.call,
                        attempt=attempt,
                        outcome=outcome,
                        protocol_meta=self.protocol_meta,
                        client_trace_id=trace if isinstance(trace, str) else None,
                    )
                    if (
                        entry.value is not None
                        and (await audit.audit_write(entry.value)).is_ok
                    ):
                        continue
                except Exception:
                    pass
                logging.warning(
                    "Audit persistence failed for call %s", self.call.call_id
                )
