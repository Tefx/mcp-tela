"""Versioned Core admission: the same preconditions apply under python -O."""

from __future__ import annotations

import pytest
from hypothesis import given, strategies as st
from pydantic import ValidationError

from tela.core.config import parse_config
from tela.core.errors import ConfigContractError
from tela.core.models import EnforcementVerdict, Posture, ServerConfig
from tela.core.reaper_config import ReaperPolicyConfig


@pytest.mark.parametrize("raw", [None, [], {}, {"version": True}, {"version": "0.2.0"}, {"version": "$VERSION"}])
def test_version_is_required_and_literal(raw: object) -> None:
    with pytest.raises(ConfigContractError, match="CONFIG_PARSE_ERROR"):
        parse_config(raw, {"VERSION": "0.3.0"})


def test_explicit_profiles_no_builtins_and_map_keys_preserved() -> None:
    assert parse_config({"version": "0.3.0"}, {}).profiles == {}
    raw = {
        "version": "0.3.0",
        "servers": {"$PROVIDER": {"command": "cmd", "exclude_tools": ["excluded"]}},
        "profiles": {"read_only": {"capabilities": {"fs": "none"}}},
    }
    config = parse_config(raw, {})
    assert list(config.profiles) == ["read_only"]
    assert config.profiles["read_only"].name == "read_only"
    assert config.profiles["read_only"].capabilities == {"fs": Posture.NONE}
    assert config.servers["$PROVIDER"].name == "$PROVIDER"
    assert config.servers["$PROVIDER"].exclude_tools == ["excluded"]
    assert raw["servers"] == {"$PROVIDER": {"command": "cmd", "exclude_tools": ["excluded"]}}


@pytest.mark.parametrize("section", ["servers", "profiles"])
@pytest.mark.parametrize("key", ["", " \t ", 41, False])
def test_invalid_mapping_identity(section: str, key: object) -> None:
    fields = {"command": "cmd"} if section == "servers" else {}
    with pytest.raises(ConfigContractError, match="CONFIG_PARSE_ERROR.*" + section):
        parse_config({"version": "0.3.0", section: {key: fields}}, {})


@pytest.mark.parametrize("section", ["servers", "profiles"])
@pytest.mark.parametrize("field", ["name", "id"])
@pytest.mark.parametrize("value", ["key", "different", None])
def test_inline_identity_always_rejected(section: str, field: str, value: object) -> None:
    fields = {"command": "cmd"} if section == "servers" else {}
    with pytest.raises(ConfigContractError, match="inline name/id"):
        parse_config({"version": "0.3.0", section: {"key": {**fields, field: value}}}, {})


@pytest.mark.parametrize("fields", [
    {"auth": {"mode": "open"}}, {"auth": {"mode": "token", "secrets": ["secret"]}},
    {"resolved_default_profile": "dev"}, {"builtin_profiles": []},
    {"persona": "p"}, {"instance": "i"}, {"depth": 1},
    {"audit": {"level": "L4"}}, {"audit": {"unknown": True}},
    *({"audit": {"max_entries": n}} for n in (-1, True, "5", 1.5, 2**64)),
    {"reaper": {"unknown": True}}, {"reaper": {"sweep_interval_seconds": "10"}},
    {"reaper": {"sweep_interval_seconds": True}}, {"reaper": {"sweep_interval_seconds": float("inf")}},
    {"profiles": []}, {"profiles": {"dev": {"default": False}}},
    {"profiles": {"dev": {"capabilities": {"": "read_only"}}}},
    {"profiles": {"dev": {"capabilities": {"fs": "read-write"}}}},
])
def test_retired_unknown_and_invalid_settings(fields: dict[str, object]) -> None:
    with pytest.raises(ConfigContractError, match="CONFIG_PARSE_ERROR"):
        parse_config({"version": "0.3.0", **fields}, {})


@pytest.mark.parametrize("fields", [
    {"nested_gateway": False}, {"persona": "p"}, {"instance_id": "i"}, {"max_depth": 1},
    {"exclude_tools": "tool"}, {"exclude_tools": ["ok", 3]}, {"exclude_tools": {"name": "tool"}},
    {"exclude_tool": ["tool"]}, {"excluded_tools": ["tool"]}, {"hide_tools": ["tool"]},
    {"exclude_tools": [""]}, {"args": "--config"}, {"args": [1]},
    {"default_posture": "NONE"}, {"default_posture": True}, {"family": ""},
    {"tool_overrides": {"tool": {"unknown": True}}}, {"tool_overrides": {"": {}}},
    {"rewrite_descriptions": "false"}, {"instructions": 1}, {"transport": "ws"},
    {"headers": {"X-Num": 1}},
])
def test_provider_config_strict_fields(fields: dict[str, object]) -> None:
    with pytest.raises(ConfigContractError, match="CONFIG_PARSE_ERROR"):
        parse_config({"version": "0.3.0", "servers": {"p": {"command": "cmd", **fields}}}, {})


def test_empty_tool_prefix_is_admitted() -> None:
    config = parse_config({"version": "0.3.0", "servers": {
        "p": {"command": "cmd", "tool_prefix": ""},
    }}, {})
    assert config.servers["p"].tool_prefix == ""


@pytest.mark.parametrize("value", ["   ", "\x00", "\n", "name\x1f", "host.", "a.b"])
def test_nonempty_tool_prefix_rejects_whitespace_only_controls_and_dots(value: str) -> None:
    with pytest.raises(ConfigContractError, match=r"CONFIG_PARSE_ERROR: servers\.p\.tool_prefix"):
        parse_config({"version": "0.3.0", "servers": {
            "p": {"command": "cmd", "tool_prefix": value},
        }}, {})


@pytest.mark.parametrize("value", ["", "   ", "name\x1f"])
def test_audit_output_requires_nonempty_identifier(value: str) -> None:
    with pytest.raises(ConfigContractError, match=r"CONFIG_PARSE_ERROR: audit\.output"):
        parse_config({"version": "0.3.0", "audit": {"output": value}}, {})


@pytest.mark.parametrize(("field", "value"), [
    ("args", [b"arg"]),
    ("env", {"KEY": b"value"}),
    ("headers", {"X-Header": b"value"}),
    ("instructions", b"text"),
])
def test_provider_model_does_not_coerce_bytes_to_strings(field: str, value: object) -> None:
    with pytest.raises(ValidationError, match=field):
        ServerConfig.model_validate({"name": "p", "command": "cmd", field: value})


@pytest.mark.parametrize(("fields", "code"), [
    ({}, "SERVER_MISSING_TRANSPORT"),
    ({"command": "cmd", "url": "http://example.com"}, "SERVER_AMBIGUOUS_TRANSPORT"),
    ({"command": "cmd", "transport": "sse"}, "SERVER_REMOTE_TRANSPORT_WITH_STDIO"),
    ({"command": "cmd", "headers": {"X-Custom": "v"}}, "SERVER_HEADERS_WITH_STDIO"),
    ({"url": "https://example.com", "args": ["ignored"]}, "SERVER_ARGS_WITH_URL"),
    ({"url": "unix:///tmp/test.sock"}, "SERVER_INVALID_URL"),
    ({"url": "https://example.com:invalid"}, "SERVER_INVALID_URL"),
    ({"url": "https://person:${PASSWORD}@example.com"}, "SERVER_INVALID_URL"),
    ({"command": ""}, "CONFIG_PARSE_ERROR"),
    ({"url": " "}, "CONFIG_PARSE_ERROR"),
])
def test_transport_disjointness(fields: dict[str, object], code: str) -> None:
    with pytest.raises(ConfigContractError, match=code) as exc:
        parse_config({"version": "0.3.0", "servers": {"bad": fields}}, {"PASSWORD": "not-for-logs"})
    assert "not-for-logs" not in str(exc.value)


def test_admit_stdio_http_sse_and_preserve_configurable_fields() -> None:
    config = parse_config({
        "version": "0.3.0",
        "servers": {
            "local": {"command": "cmd", "headers": {}, "tool_prefix": "host_", "rewrite_descriptions": True},
            "http": {"url": "https://example.com/mcp", "instructions": False},
            "sse": {"url": "http://example.com/sse", "transport": "sse", "instructions": "Replacement"},
        },
        "audit": {"level": "L3", "output": "audit.jsonl"},
        "reaper": {"sweep_interval_seconds": 60, "native_idle_ttl_seconds": 1800.0},
    }, {})
    assert config.servers["local"].headers == config.servers["http"].headers == {}
    assert config.servers["local"].tool_prefix == "host_"
    assert config.servers["local"].rewrite_descriptions is True
    assert config.servers["http"].transport is None
    assert config.servers["http"].tool_prefix is None
    assert config.servers["http"].instructions is False
    assert config.servers["sse"].transport == "sse"
    assert config.servers["sse"].instructions == "Replacement"
    assert config.audit.level.value == "L3"
    assert config.audit.output == "audit.jsonl"
    assert config.reaper.sweep_interval_seconds == 60.0
    assert config.reaper.native_idle_ttl_seconds == 1800.0
    defaults = parse_config({"version": "0.3.0"}, {}).reaper
    assert (defaults.sweep_interval_seconds, defaults.native_idle_ttl_seconds) == (30.0, 0.0)


@pytest.mark.parametrize(("key", "value"), [
    ("bridge_idle_ttl_seconds", 0), ("bridge_idle_ttl_seconds", 900), ("unknown_ttl", 1),
])
def test_reaper_rejects_retired_and_unknown_keys(key: str, value: int) -> None:
    # TELA-0.3-CONTRACT.md:14 retires bridge registrations, hence their TTL.
    with pytest.raises(ValidationError, match=key):
        ReaperPolicyConfig.model_validate({key: value})
    with pytest.raises(ConfigContractError, match=f"reaper.{key}"):
        parse_config({"version": "0.3.0", "reaper": {key: value}}, {})


def test_profile_rule_candidate_binds_to_static_provider_not_family() -> None:
    raw = {
        "version": "0.3.0",
        "servers": {"files": {"command": "cmd", "family": "fs", "tool_prefix": "public_"}},
        "profiles": {"dev": {
            "capabilities": {"fs": "read_only"},
            "tool_overrides": {"files": {"overrides": {"write_raw": "deny"}}},
        }},
    }
    profile = parse_config(raw, {}).profiles["dev"]
    assert profile.tool_overrides["files"].overrides == {"write_raw": EnforcementVerdict.DENY}
    with pytest.raises(ConfigContractError, match="CONFIG_UNKNOWN_PROVIDER.*'files'"):
        parse_config({**raw, "servers": {}}, {})


@given(st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,16}", fullmatch=True), st.text())
def test_env_expansion_preserves_literal_replacement_and_raw_input(name: str, value: str) -> None:
    template = "prefix-${" + name + "}-$" + name
    raw = {"version": "0.3.0", "servers": {"fs": {"command": "cmd", "args": [template]}}}
    # NUL cannot cross the OS argv boundary; use arbitrary text otherwise.
    replacement = value.replace("\0", "")
    assert parse_config(raw, {name: replacement}).servers["fs"].args == [f"prefix-{replacement}-{replacement}"]
    assert raw["servers"]["fs"]["args"] == [template]


@given(st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,16}", fullmatch=True))
def test_unset_header_env_rejected_instead_of_sent_literally(name: str) -> None:
    raw = {"version": "0.3.0", "servers": {"remote": {
        "url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${" + name + "}"},
    }}}
    with pytest.raises(ConfigContractError, match=f"CONFIG_ENV_UNSET.*{name}"):
        parse_config(raw, {})


@pytest.mark.parametrize("headers", [
    {"Authorization": "Bearer ${BAD}"}, {"Bad Name": "${SECRET}"},
    {"Authorization": "${SECRET}", "authorization": "other"},
])
def test_invalid_remote_headers_fail_without_value_in_diagnostics(headers: dict[str, str]) -> None:
    with pytest.raises(ConfigContractError, match="SERVER_INVALID_HEADERS") as exc:
        parse_config({"version": "0.3.0", "servers": {"r": {
            "url": "https://example.com/mcp", "headers": headers,
        }}}, {"BAD": "not-for-logs\r\nX-Injected: yes", "SECRET": "not-for-logs"})
    assert "not-for-logs" not in str(exc.value)
