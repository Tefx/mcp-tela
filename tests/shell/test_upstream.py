"""Two-hop authorization, argument ownership and audit outcomes."""

import asyncio
import hashlib
from pathlib import Path

from test_gateway import configuration, mounted, request

from tela.core.models import EnforcementVerdict, ProfileToolOverrides
from tela.shell.audit import (
    AuditOutcome,
    CallAuditEntry,
    clear_audit_entries,
    get_audit_entries,
)
from tela.shell.reload import on_config_changed
from tela.shell.downstream import call_tool


def test_missing_provider_preserves_structured_recovery_diagnostics() -> None:
    error = asyncio.run(call_tool("missing", "read_file", {})).error
    assert error and error.code == "DOWNSTREAM_UNAVAILABLE" and error.details
    assert error.details["server_name"] == "missing" and error.details["config_missing"]
    assert error.details["recovery_eligible"] and error.details["underlying_error"]
    assert (
        "recovery_attempted" in error.details
        and error.details["dispatch"] == "not_sent"
    )


def test_tool_arguments_protocol_metadata_and_audit_are_independent(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        config = configuration(tmp_path)
        clear_audit_entries()
        async with mounted(config) as client:
            await request(client, "initialize")
            await request(client, "tools/list")
            protocol = {
                "trace_id": "untrusted",
                "client_trace_id": "client",
                "extension": {"x": 1},
            }
            for fail in (False, True):
                arguments = {
                    "_meta": {"trace_id": "tool-private", "opaque": None},
                    "fail": fail,
                    "value": "x" * 18000,
                }
                reply = (
                    await request(
                        client,
                        "tools/call",
                        name="demo_Echo-Tool",
                        arguments=arguments,
                        _meta=protocol,
                    )
                )["result"]
                assert reply["structuredContent"] == {
                    "raw": "Echo-Tool",
                    "arguments": arguments,
                    "protocol": protocol,
                }
                assert reply["content"] == [{"type": "text", "text": "response"}]
                assert reply["isError"] is fail and reply["_meta"] == {
                    "source": "provider"
                }
            config.profiles["work"].tool_overrides = {
                "local": ProfileToolOverrides(
                    overrides={"Echo-Tool": EnforcementVerdict.DENY}
                )
            }
            assert (await on_config_changed(config)).is_ok
            for name in ("demo_Echo-Tool", "untrusted-unknown"):
                assert "error" in await request(client, "tools/call", name=name)
            rows = [
                e
                for e in get_audit_entries().value or []
                if isinstance(e, CallAuditEntry)
            ]
            assert [e.outcome for e in rows] == [AuditOutcome.RETURNED_SUCCESS] * 2 + [
                AuditOutcome.RETURNED_BUSINESS_ERROR
            ] * 2 + [AuditOutcome.NOT_SENT] * 2
            assert len({e.call_id for e in rows}) == 4
            for entry in rows[:4]:
                assert entry.verdict == EnforcementVerdict.ALLOW and entry.param_hash
                assert (
                    entry.untrusted_trace_hash
                    == "sha256:" + hashlib.sha256(b"untrusted").hexdigest()
                )
                assert (
                    entry.untrusted_client_trace_hash
                    == "sha256:" + hashlib.sha256(b"client").hexdigest()
                )
            assert rows[-2].verdict == rows[-1].verdict == EnforcementVerdict.DENY
            assert rows[-2].raw_name == "Echo-Tool" and rows[-2].server_name == "local"
            log = (tmp_path / "audit.jsonl").read_text()
            assert (
                "tool-private" not in log
                and "untrusted-unknown" not in log
                and "xxxxx" not in log
            )

    asyncio.run(run())
