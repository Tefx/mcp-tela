"""Behavioral tests for core models.

Verifies model construction, defaults, validation, and serialization
instead of fragile source-text matching.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json

import pytest
from hypothesis import given, strategies as st
from pydantic import ValidationError

from tela.core.config import parse_config
from tela.core.enforcement import decide_tool
from tela.core.family import resolve_tools
from tela.core.models import (
    AuditConfig,
    AuditLevel,
    ConnectionContext,
    CredentialRole,
    EnforcementResult,
    EnforcementVerdict,
    GatewayTransport,
    HealthResponse,
    LockfileData,
    Posture,
    ProfileConfig,
    ServerConfig,
    TelaConfig,
    ResolvedTool,
    GatewayStatus,
    VerifiedGrant,
)


# --- ProfileConfig behavioral tests ---


class TestProfileConfig:
    def test_default_field_is_retired(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs"):
            ProfileConfig.model_validate({"name": "dev", "default": False})


    def test_capabilities_default_empty(self) -> None:
        p = ProfileConfig(name="dev")
        assert p.capabilities == {}

    def test_capabilities_with_posture(self) -> None:
        p = ProfileConfig(name="dev", capabilities={"read_file": Posture.READ_WRITE})
        assert p.capabilities["read_file"] == Posture.READ_WRITE

    def test_tools_kwarg_rejected_after_hard_cut(self) -> None:
        """Hard cut: ProfileConfig must reject the retired legacy keyword."""
        with pytest.raises(ValidationError):
            ProfileConfig(name="dev", tools={"read_file": Posture.READ_ONLY})  # type: ignore[call-arg]

    def test_name_required(self) -> None:
        with pytest.raises(ValidationError):
            ProfileConfig()  # type: ignore[call-arg]


# --- TelaConfig behavioral tests ---


class TestTelaConfig:
    def test_empty_runtime_model_has_version_and_no_implicit_profiles(self) -> None:
        cfg = TelaConfig()
        assert cfg.version == "0.3.0"
        assert cfg.servers == {}
        assert cfg.profiles == {}
        assert cfg.audit.level == AuditLevel.L2

    def test_roundtrip_serialization(self) -> None:
        cfg = TelaConfig(profiles={"dev": ProfileConfig(name="dev", capabilities={"fs": Posture.READ_ONLY})})
        restored = TelaConfig.model_validate(cfg.model_dump())
        assert restored == cfg


def test_startup_config_preserves_explicit_profiles_and_transport_inputs() -> None:
    config = parse_config(
        {
            "version": "0.3.0",
            "profiles": {"work": {"capabilities": {"files": "read_only"}}},
            "servers": {
                "local": {"command": "$RUNNER", "args": ["${ENTRY}_stdio"]},
                "remote": {"url": "https://example.com/mcp"},
                "events": {"url": "https://example.com/sse", "transport": "sse"},
            },
        },
        {"RUNNER": "python", "ENTRY": "provider"},
    )
    assert list(config.profiles) == ["work"]
    assert config.profiles["work"].name == "work"
    assert config.profiles["work"].capabilities == {"files": Posture.READ_ONLY}
    local, remote, events = (config.servers[key] for key in ("local", "remote", "events"))
    assert (local.command, local.args, local.url) == ("python", ["provider_stdio"], None)
    assert remote.url == "https://example.com/mcp" and remote.transport is None
    assert events.url == "https://example.com/sse" and events.transport == "sse"
    assert remote.command is events.command is None


def test_tool_visibility_uses_the_selected_profile_and_raw_exclusions() -> None:
    config = parse_config(
        {
            "version": "0.3.0",
            "servers": {"files": {
                "command": "provider", "tool_prefix": "host_",
                "exclude_tools": ["private"], "default_posture": "read_only",
            }},
            "profiles": {
                "work": {"capabilities": {"files": "read_only"}},
                "blocked": {"capabilities": {"files": "none"}},
                "unconfigured_family": {},
            },
        },
        {},
    )
    server = config.servers["files"]
    tools = resolve_tools("files", server, [
        {"name": name, "inputSchema": {}}
        for name in ("read", "tela_list_profiles", "private")
    ])
    assert [(tool.raw_name, tool.name) for tool in tools] == [
        ("read", "host_read"), ("tela_list_profiles", "host_tela_list_profiles"),
    ]
    for tool in tools:
        for profile_id, verdict in (
            ("work", EnforcementVerdict.ALLOW),
            ("blocked", EnforcementVerdict.DENY),
            ("unconfigured_family", EnforcementVerdict.DENY),
        ):
            decision = decide_tool(tool, config.profiles[profile_id], server.default_posture)
            assert decision.verdict is verdict


# --- Enum behavioral tests ---


class TestEnums:
    def test_posture_values(self) -> None:
        assert Posture.NONE.value == "none"
        assert Posture.READ_ONLY.value == "read_only"
        assert Posture.READ_WRITE.value == "read_write"
        assert Posture.DESTRUCTIVE.value == "destructive"

    def test_credential_role_values(self) -> None:
        assert {role.value for role in CredentialRole} == {"data", "operator"}
        assert CredentialRole("data") is CredentialRole.DATA
        assert CredentialRole("operator") is CredentialRole.OPERATOR

    def test_gateway_transport_values(self) -> None:
        assert GatewayTransport.STDIO.value == "stdio"
        assert GatewayTransport.SSE.value == "sse"
        assert GatewayTransport.HTTP.value == "http"

    def test_audit_level_values(self) -> None:
        assert AuditLevel.L1.value == "L1"
        assert AuditLevel.L2.value == "L2"
        assert AuditLevel.L3.value == "L3"

    def test_enforcement_verdict_values(self) -> None:
        assert EnforcementVerdict.ALLOW.value == "allow"
        assert EnforcementVerdict.DENY.value == "deny"


# --- ServerConfig behavioral tests ---


class TestServerConfig:
    def test_minimal_server(self) -> None:
        s = ServerConfig(name="fs")
        assert s.name == "fs"
        assert s.command is None
        assert s.args == []
        assert s.env == {}
        assert s.default_posture == Posture.NONE

    def test_server_with_command(self) -> None:
        s = ServerConfig(name="fs", command="node", args=["server.js"])
        assert s.command == "node"
        assert s.args == ["server.js"]

    def test_server_with_explicit_env_mapping(self) -> None:
        s = ServerConfig(name="fs", command="node", env={"TOKEN": "abc"})
        assert s.env == {"TOKEN": "abc"}

    def test_server_env_requires_string_values(self) -> None:
        with pytest.raises(ValidationError):
            ServerConfig(name="fs", command="node", env={"PORT": 8080})  # type: ignore[dict-item]  # deliberate invalid type


# --- AuditConfig behavioral tests ---


class TestAuditConfig:
    def test_defaults(self) -> None:
        a = AuditConfig()
        assert a.level == AuditLevel.L2
        assert a.output == "~/.tela/audit.jsonl"
        assert a.max_entries == 10_000

    def test_custom_values(self) -> None:
        a = AuditConfig(level=AuditLevel.L3, output="/var/log/tela.jsonl")
        assert a.level == AuditLevel.L3
        assert a.output == "/var/log/tela.jsonl"


# --- Runtime model behavioral tests ---


@pytest.fixture
def data_grant_input() -> dict[str, str]:
    return {
        "grant_id": "grant-1",
        "grant_digest": "digest-1",
        "subject": "alice",
        "audience": "gateway",
        "role": "data",
        "profile_id": "dev",
        "expires_at": "2026-01-01T01:00:00Z",
    }


@given(missing=st.sampled_from([
    "grant_id", "grant_digest", "subject", "audience", "role", "profile_id", "expires_at",
]))
def test_data_grant_cannot_default_missing_authority(missing: str) -> None:
    payload = {
        "grant_id": "grant-1", "grant_digest": "digest-1", "subject": "alice",
        "audience": "gateway", "role": "data", "profile_id": "work",
        "expires_at": "2026-01-01T01:00:00Z",
    }
    assert VerifiedGrant.model_validate(payload).profile_id == "work"
    payload.pop(missing)
    with pytest.raises(ValidationError, match=missing):
        VerifiedGrant.model_validate(payload)


class TestVerifiedGrant:
    def test_data_grant_roundtrip(self, data_grant_input: dict[str, str]) -> None:
        grant = VerifiedGrant.model_validate(data_grant_input)
        assert grant.role is CredentialRole.DATA
        assert grant.profile_id == "dev"
        assert grant.expires_at == datetime(2026, 1, 1, 1, tzinfo=UTC)
        assert grant.issued_at is None
        assert grant.not_before is None
        assert grant.revoked is False
        assert VerifiedGrant.model_validate_json(grant.model_dump_json()) == grant

    def test_operator_grant_has_no_profile(self, data_grant_input: dict[str, str]) -> None:
        grant = VerifiedGrant.model_validate(
            data_grant_input | {"role": "operator", "profile_id": None}
        )
        assert grant.role is CredentialRole.OPERATOR
        assert grant.profile_id is None

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"profile_id": None}, "data grants require a profile_id"),
            ({"profile_id": " "}, "non-empty identifier"),
            ({"role": "operator"}, "operator grants must not have a profile_id"),
            ({"role": "admin"}, "'data' or 'operator'"),
            ({"expires_at": "2026-01-01T01:00:00"}, "timezone"),
            ({"not_before": "2026-01-01T00:00:00"}, "timezone"),
            ({"issued_at": "2026-01-01T00:00:00"}, "timezone"),
            (
                {"issued_at": "2026-01-01T00:30:00-01:00"},
                "issued_at must be at or before expires_at",
            ),
            (
                {"issued_at": "2026-01-01T00:30:00Z", "not_before": "2026-01-01T01:00:00+01:00"},
                "issued_at must be at or before not_before",
            ),
            (
                {"not_before": "2026-01-01T00:30:00-01:00"},
                "not_before must be at or before",
            ),
            ({"revoked": "false"}, "valid boolean"),
        ],
    )
    def test_invalid_grant(
        self,
        data_grant_input: dict[str, str],
        overrides: dict[str, object],
        message: str,
    ) -> None:
        with pytest.raises(ValidationError, match=message):
            VerifiedGrant.model_validate(data_grant_input | overrides)

    def test_lifetime_bounds_may_be_equal(self, data_grant_input: dict[str, str]) -> None:
        grant = VerifiedGrant.model_validate(data_grant_input | {
            "issued_at": "2026-01-01T02:00:00+01:00",
            "not_before": "2026-01-01T00:00:00-01:00",
        })
        assert grant.issued_at == grant.not_before == grant.expires_at

    def test_rejects_raw_bearer_without_echoing_its_value(
        self, data_grant_input: dict[str, str],
    ) -> None:
        raw_bearer = "example-secret-bearer"
        with pytest.raises(ValidationError, match="Extra inputs are not permitted") as exc:
            VerifiedGrant.model_validate(data_grant_input | {"token": raw_bearer})
        assert raw_bearer not in str(exc.value)
        assert raw_bearer not in repr(exc.value)


class TestRuntimeModels:
    def test_resolved_tool_construction(self) -> None:
        t = ResolvedTool(name="read_file", server_name="fs", family="filesystem")
        assert t.name == "read_file"
        assert t.posture is None
        assert t.target_revision is None
        assert t.contract_revision is None
        assert t.meta is None

    def test_resolved_tool_preserves_independent_revisions_and_metadata(self) -> None:
        definition = {
            "name": "read_file",
            "raw_name": "read",
            "server_name": "fs",
            "family": "filesystem",
            "target_revision": "target-1",
            "contract_revision": "contract-1",
            "meta": {"example.org/tool": {"labels": ["filesystem"], "enabled": True}},
        }
        tool = ResolvedTool.model_validate(definition)
        refreshed = ResolvedTool.model_validate(
            definition | {"contract_revision": "contract-2"}
        )
        assert tool.target_revision == refreshed.target_revision == "target-1"
        assert tool.contract_revision == "contract-1"
        assert refreshed.contract_revision == "contract-2"
        assert tool.meta == refreshed.meta == definition["meta"]
        assert ResolvedTool.model_validate_json(refreshed.model_dump_json()) == refreshed

    def test_connection_context_defaults(self) -> None:
        c = ConnectionContext(
            connection_id="c1", profile_id="dev", connected_at="2026-01-01T00:00:00Z"
        )
        assert c.tool_call_count == 0
        assert (c.grant_id, c.grant_digest, c.subject, c.audience) == (None,) * 4
        assert c.grant_expires_at is None

    def test_connection_context_accepts_grant_binding(
        self, data_grant_input: dict[str, str],
    ) -> None:
        grant = VerifiedGrant.model_validate(data_grant_input)
        c = ConnectionContext(
            connection_id="c1",
            profile_id="dev",
            connected_at="2026-01-01T00:00:00Z",
            grant_id=grant.grant_id,
            grant_digest=grant.grant_digest,
            subject=grant.subject,
            audience=grant.audience,
            grant_expires_at=grant.expires_at,
        )
        assert (c.grant_id, c.grant_digest, c.subject, c.audience) == (
            "grant-1", "digest-1", "alice", "gateway",
        )
        assert c.grant_expires_at == grant.expires_at
        assert ConnectionContext.model_validate_json(c.model_dump_json()) == c

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("grant_id", None, "requires all grant identity fields and expiry"),
            ("grant_digest", None, "requires all grant identity fields and expiry"),
            ("subject", None, "requires all grant identity fields and expiry"),
            ("audience", None, "requires all grant identity fields and expiry"),
            ("grant_expires_at", None, "requires all grant identity fields and expiry"),
            ("grant_digest", " ", "non-empty identifier"),
            ("grant_expires_at", "2026-01-01T01:00:00", "timezone"),
        ],
    )
    def test_connection_context_rejects_malformed_binding(
        self, field: str, value: str | None, message: str,
    ) -> None:
        payload = {
            "connection_id": "c1",
            "profile_id": "dev",
            "connected_at": "2026-01-01T00:00:00Z",
            "grant_id": "grant-1",
            "grant_digest": "digest-1",
            "subject": "alice",
            "audience": "gateway",
            "grant_expires_at": "2026-01-01T01:00:00Z",
        }
        with pytest.raises(ValidationError, match=message):
            ConnectionContext.model_validate(payload | {field: value})

    def test_enforcement_result_allow(self) -> None:
        r = EnforcementResult(verdict=EnforcementVerdict.ALLOW)
        assert r.denied_by is None

    def test_enforcement_result_deny(self) -> None:
        r = EnforcementResult(
            verdict=EnforcementVerdict.DENY,
            denied_by="posture_ceiling",
            error_code="POSTURE_DENIED",
        )
        assert r.denied_by == "posture_ceiling"

    def test_gateway_status_defaults(self) -> None:
        gs = GatewayStatus(
            uptime_seconds=100.0,
            server_count=2,
            active_connections=1,
            profile_count=3,
            total_tool_calls=42,
        )
        assert gs.connected_servers == []

    @pytest.mark.parametrize(("field", "value"), [
        ("init_mode", "token"), ("init_mode", "open"),
        ("client_info_snapshot", {"token_id": "retired"}),
        ("bridge_connection_id", "bridge_abc"),
    ])
    def test_connection_context_rejects_retired_recovery_fields(self, field, value):
        context = ConnectionContext(connection_id="c1", profile_id="dev", connected_at="now")
        assert field not in context.model_dump()
        with pytest.raises(ValidationError, match=field):
            ConnectionContext.model_validate(context.model_dump() | {field: value})


# --- Secret-free discovery fixture (TELA-0.3-CONTRACT.md, M1) ---
_LOCKFILE_FIXTURE_MINIMAL = {
    "pid": 12345,
    "host": "127.0.0.1",
    "port": 49152,
    "started_at": "2026-03-22T10:00:00Z",
    "config_path": "/path/to/tela.yaml",
    "version": "0.3.0",
}


def test_lockfile_fixture_matches_interfaces_spec() -> None:
    """The fixture contains only the six discovery fields allowed by Tela 0.3."""
    assert set(_LOCKFILE_FIXTURE_MINIMAL) == {
        "pid",
        "host",
        "port",
        "started_at",
        "config_path",
        "version",
    }


def test_lockfile_data_accepts_spec_fixture() -> None:
    lockfile = LockfileData.model_validate_json(json.dumps(_LOCKFILE_FIXTURE_MINIMAL))
    assert json.loads(lockfile.model_dump_json()) == _LOCKFILE_FIXTURE_MINIMAL


@pytest.mark.parametrize("extra_field", ["token", "unexpected_field"])
def test_lockfile_data_rejects_extra_field(extra_field: str) -> None:
    extra_value = "retired-or-injected-value"
    payload = {**_LOCKFILE_FIXTURE_MINIMAL, extra_field: extra_value}

    with pytest.raises(ValidationError) as caught:
        LockfileData.model_validate_json(json.dumps(payload))

    errors = caught.value.errors(include_input=False)
    assert [(error["loc"], error["type"]) for error in errors] == [
        ((extra_field,), "extra_forbidden")
    ]
    assert extra_value not in str(caught.value)


class TestHealthResponse:
    def test_serializes_s2_liveness_payload(self) -> None:
        health = HealthResponse(pid=123, version="0.3.0")
        assert health.model_dump() == {"ok": True, "pid": 123, "version": "0.3.0"}

    def test_requires_version(self) -> None:
        with pytest.raises(ValidationError) as caught:
            HealthResponse.model_validate({"pid": 123})

        assert [(error["loc"], error["type"]) for error in caught.value.errors()] == [
            (("version",), "missing")
        ]
