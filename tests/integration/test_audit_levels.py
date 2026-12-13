"""Drive MCP result serialization through the audit builder, store, and queries."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from mcp.types import CallToolResult, TextContent
import pytest

from tela.core.errors import DOWNSTREAM_ERROR
from tela.core.models import (
    AuditConfig,
    AuditLevel,
    ConnectionContext,
    EnforcementResult,
    EnforcementVerdict,
)
from tela.shell.audit import (
    AuditAttempt,
    AuditCall,
    AuditOutcome,
    CallAuditEntry,
    audit_close,
    audit_init,
    audit_query_paginated,
    audit_write,
    build_audit_entry,
    clear_audit_entries,
)


def _connection() -> ConnectionContext:
    return ConnectionContext(
        connection_id="session-1",
        profile_id="work",
        connected_at="2026-01-01T00:00:00Z",
        grant_id="work-grant",
        grant_digest="never-log-grant-digest",
        subject="alice",
        audience="gateway",
        grant_expires_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize("level", list(AuditLevel))
def test_call_projection_retains_facts_and_only_success_diagnostics(
    level: AuditLevel, tmp_path: Path
) -> None:
    path = tmp_path / "audit.jsonl"
    secret = "never-log-tool-content"
    arguments = {secret: secret, "_meta": {"trace_id": "arguments-trace"}}
    success = CallToolResult(
        content=[TextContent(type="text", text=secret)]
    ).model_dump()
    failure = CallToolResult(
        isError=True, content=[TextContent(type="text", text=secret)]
    ).model_dump()
    allow = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
    cases = [
        (AuditOutcome.NOT_SENT, None, None, AuditOutcome.NOT_SENT),
        (AuditOutcome.SENT_UNKNOWN, None, secret, AuditOutcome.SENT_UNKNOWN),
        (AuditOutcome.RETURNED_SUCCESS, success, None, AuditOutcome.RETURNED_SUCCESS),
        (
            AuditOutcome.UNOBSERVED,
            failure,
            DOWNSTREAM_ERROR,
            AuditOutcome.RETURNED_BUSINESS_ERROR,
        ),
    ]

    async def exercise() -> None:
        clear_audit_entries()
        assert (await audit_init(AuditConfig(level=level, output=str(path)))).is_ok
        try:
            for observed, response, error_code, _ in cases:
                entry = build_audit_entry(
                    level,
                    _connection(),
                    "files__write",
                    "files",
                    allow.model_copy(
                        update={"error_code": error_code, "error_message": secret}
                    ),
                    arguments=arguments,
                    request_content=arguments,
                    response_content=response,
                    outcome=observed,
                    raw_name="write",
                    protocol_meta={"trace_id": "protocol-trace", "unknown": secret},
                ).value
                assert entry is not None and (await audit_write(entry)).is_ok
            page = (await audit_query_paginated()).value
            assert (
                page is not None
                and not page.has_more
                and len(page.entries) == len(cases)
            )
            assert [entry.model_dump(mode="json") for entry in page.entries] == [
                json.loads(line) for line in path.read_text().splitlines()
            ]
            for entry, (_, _, code, expected) in zip(page.entries, cases, strict=True):
                assert isinstance(entry, CallAuditEntry)
                assert (
                    entry.verdict is EnforcementVerdict.ALLOW
                    and entry.outcome is expected
                )
                assert (
                    entry.grant_id,
                    entry.profile_id,
                    entry.server_name,
                    entry.raw_name,
                    entry.tool_name,
                ) == (
                    "work-grant",
                    "work",
                    "files",
                    "write",
                    "files__write",
                )
                assert (
                    entry.untrusted_trace_hash
                    == "sha256:" + sha256(b"protocol-trace").hexdigest()
                )
                assert (entry.param_hash is None) is (level == AuditLevel.L1)
                diagnostics = (
                    expected is AuditOutcome.RETURNED_SUCCESS and level == AuditLevel.L3
                )
                assert entry.request_content == (
                    {"field_count": len(arguments)} if diagnostics else None
                )
                assert entry.response_content == (
                    {"field_count": len(success)} if diagnostics else None
                )
                assert entry.error_code == (
                    "UNCLASSIFIED_FAILURE" if code == secret else None
                )
            disk = path.read_text()
            for forbidden in (
                secret,
                "arguments-trace",
                "protocol-trace",
                "never-log-grant-digest",
                DOWNSTREAM_ERROR,
            ):
                assert forbidden not in disk
        finally:
            await audit_close()
            clear_audit_entries()

    asyncio.run(exercise())


def test_call_and_attempts_correlate_without_using_client_trace_as_identity() -> None:
    call = AuditCall()
    allow = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
    attempts = [
        AuditAttempt("client_gateway", 1),
        AuditAttempt("gateway_provider", 1),
        AuditAttempt("gateway_provider", 2),
    ]
    entries = [
        build_audit_entry(
            AuditLevel.L1,
            _connection(),
            "write",
            "files",
            allow,
            call=call,
            attempt=attempt,
            client_trace_id="optional-client-trace",
            protocol_meta={"trace_id": "malformed\ntrace"},
        ).value
        for attempt in attempts
    ]
    unrelated = build_audit_entry(
        AuditLevel.L1,
        _connection(),
        "write",
        "files",
        allow,
        client_trace_id="optional-client-trace",
    ).value
    assert unrelated is not None and unrelated.call_id != call.call_id
    for entry, attempt in zip(entries, attempts, strict=True):
        assert (
            entry is not None
            and entry.call_id == call.call_id
            and entry.attempt == attempt
        )
        assert entry.untrusted_trace_hash is None
        assert (
            entry.untrusted_client_trace_hash == unrelated.untrusted_client_trace_hash
        )
        assert (
            entry.untrusted_client_trace_hash
            == "sha256:" + sha256(b"optional-client-trace").hexdigest()
        )


def test_persistence_failure_preserves_in_memory_settlement(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    output = tmp_path / "private-path"

    async def exercise() -> None:
        clear_audit_entries()
        assert (await audit_init(AuditConfig(output=str(output)))).is_ok
        try:
            output.unlink()
            output.mkdir()  # The admitted sink later becomes unwritable.
            entry = build_audit_entry(
                AuditLevel.L3,
                _connection(),
                "write",
                "files",
                EnforcementResult(verdict=EnforcementVerdict.ALLOW),
                outcome=AuditOutcome.RETURNED_SUCCESS,
            ).value
            assert entry is not None
            result = await audit_write(entry)
            assert result.error == "AUDIT_WRITE_ERROR: cannot persist entry"
            page = (await audit_query_paginated()).value
            assert page is not None and page.entries == [entry]
            assert entry.outcome is AuditOutcome.RETURNED_SUCCESS
        finally:
            await audit_close()
            clear_audit_entries()

    asyncio.run(exercise())
    assert "AUDIT_WRITE_ERROR: cannot persist entry" in caplog.text
    assert "private-path" not in caplog.text
