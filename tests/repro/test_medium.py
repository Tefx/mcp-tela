"""Black-box repro tests for medium-severity findings M1-M10."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tela.core.models import (
    AuditLevel,
    EnforcementVerdict,
    Posture,
)


# --- M3: Core errors module ---


class TestM3CoreErrors:
    """M3: core/errors.py must exist and provide ConfigContractError."""

    def test_core_errors_exists(self) -> None:
        assert Path("src/tela/core/errors.py").exists()

    def test_config_contract_error_importable(self) -> None:
        from tela.core.errors import ConfigContractError

        err = ConfigContractError(code="TEST", message="test message")
        assert err.code == "TEST"
        assert err.message == "test message"


# --- M5: Timestamp comparison Z vs offset ---


class TestM5TimestampComparison:
    """M5: Z and +00:00 timestamps must interop correctly."""

    def test_audit_query_z_vs_offset(self) -> None:
        from tela.shell.audit import (
            audit_write,
            audit_query,
            clear_audit_entries,
        )
        from tela.core.models import AuditEntry

        clear_audit_entries()

        entry = AuditEntry(
            timestamp="2026-01-15T12:00:00+00:00",
            level=AuditLevel.L1,
            connection_id="c1",
            profile_id="dev",
            tool_name="t1",
            server_name="s1",
            verdict=EnforcementVerdict.ALLOW,
        )
        asyncio.run(audit_write(entry))

        # Query with Z format should still match
        result = asyncio.run(audit_query(since="2026-01-15T11:00:00Z"))
        assert result.is_ok
        assert result.value is not None
        assert len(result.value) == 1


# --- M6: Bounded audit store ---


class TestM6BoundedAuditStore:
    """M6: In-memory audit store must evict old entries."""

    def test_max_entries_eviction(self) -> None:
        from tela.shell.audit import (
            audit_init,
            audit_write,
            clear_audit_entries,
            get_audit_entries,
        )
        from tela.core.models import AuditConfig, AuditEntry

        clear_audit_entries()
        assert asyncio.run(audit_init(AuditConfig(output=None, max_entries=5))).is_ok

        async def write_ten():
            for i in range(10):
                entry = AuditEntry(
                    timestamp=f"2026-01-01T00:00:{i:02d}Z",
                    level=AuditLevel.L1,
                    connection_id=f"c{i}",
                    profile_id="dev",
                    tool_name=f"tool_{i}",
                    server_name="s1",
                    verdict=EnforcementVerdict.ALLOW,
                )
                await audit_write(entry)

        asyncio.run(write_ten())
        entries_result = get_audit_entries()
        assert entries_result.is_ok and entries_result.value is not None
        entries = entries_result.value
        assert len(entries) == 5
        # Oldest should be evicted, newest preserved
        assert entries[-1].tool_name == "tool_9"

        # Reset
        assert asyncio.run(audit_init(AuditConfig(output=None))).is_ok


# M7 ledger: the 0.3 contract retires the standalone distribution, not MCP.


def test_official_mcp_sdk_lists_tools_without_standalone_fastmcp() -> None:
    from datetime import timedelta
    from importlib.metadata import PackageNotFoundError, distribution
    from importlib.util import find_spec

    from mcp.server import Server
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp.types import Tool

    with pytest.raises(PackageNotFoundError):
        distribution("fastmcp")
    assert find_spec("fastmcp") is None

    async def list_tools() -> list[Tool]:
        server = Server("dependency-witness")

        @server.list_tools()
        async def tools() -> list[Tool]:
            return [Tool(name="read", inputSchema={"type": "object"})]

        async with create_connected_server_and_client_session(
            server, read_timeout_seconds=timedelta(seconds=2)
        ) as client:
            return (await client.list_tools()).tools

    assert asyncio.run(list_tools()) == [Tool(name="read", inputSchema={"type": "object"})]


# --- M8: Unset env var errors ---


class TestM8UnsetEnvVar:
    """M8: Unset env vars must produce clear startup error."""

    def test_unset_env_var_raises(self) -> None:
        from tela.core.config import parse_config
        from tela.core.errors import CONFIG_ENV_UNSET, ConfigContractError

        raw = {
            "version": "0.3.0",
            "servers": {"fs": {"command": "${NONEXISTENT_VAR}"}},
        }
        with pytest.raises(ConfigContractError, match="NONEXISTENT_VAR") as exc_info:
            parse_config(raw, {})
        assert exc_info.value.code == CONFIG_ENV_UNSET


# --- M10: Default posture bridged to enforcement ---


class TestM10DefaultPosture:
    """M10: Server default_posture flows through to enforcement."""

    def test_default_posture_on_server_config(self) -> None:
        from tela.core.models import ServerConfig

        server = ServerConfig(name="fs", default_posture=Posture.READ_ONLY)
        assert server.default_posture == Posture.READ_ONLY

    def test_default_posture_used_in_enforcement(self) -> None:
        from tela.core.enforcement import decide_tool
        from tela.core.family import resolve_tools
        from tela.core.models import ProfileConfig, ServerConfig

        raw_tools = [{"name": "read_file", "inputSchema": {"type": "object"}}]
        server = ServerConfig(
            name="fs", command="cmd", default_posture=Posture.READ_ONLY
        )
        tool, = resolve_tools("fs", server, raw_tools)
        profile = ProfileConfig(name="dev", capabilities={"fs": Posture.READ_ONLY})
        assert tool.posture is None
        assert decide_tool(tool, profile, server.default_posture).verdict is EnforcementVerdict.ALLOW
        assert decide_tool(tool, profile, Posture.NONE).verdict is EnforcementVerdict.DENY
