"""The canonical configuration is capabilities plus provider-keyed tool rules."""

import pytest
from hypothesis import given, strategies as st
from pydantic import ValidationError

from tela.core.config import parse_config
from tela.core.enforcement import decide_tool
from tela.core.errors import ConfigContractError
from tela.core.family import resolve_tools
from tela.core.models import EnforcementVerdict, Posture, ProfileConfig, ServerConfig


@pytest.mark.parametrize("posture", list(Posture))
def test_canonical_capabilities_round_trip(posture: Posture) -> None:
    raw = {"capabilities": {"fs": posture.value}}
    profile = parse_config({"version": "0.3.0", "profiles": {"dev": raw}}, {}).profiles["dev"]
    assert profile.capabilities == {"fs": posture}
    assert profile.model_dump(mode="json")["capabilities"] == raw["capabilities"]
    assert "tools" not in profile.model_dump()


@pytest.mark.parametrize("profile", [
    {"tools": {"fs": "read_only"}},
    {"tools": {"fs": "read_only"}, "capabilities": {"fs": "read_only"}},
    {"capabilities": {"fs": "readonly"}},
    {"side_effect_policy": {}}, {"default": True},
])
def test_legacy_fields_and_noncanonical_postures_rejected(profile) -> None:
    with pytest.raises(ValidationError):
        ProfileConfig.model_validate({"name": "dev", **profile})
    with pytest.raises(ConfigContractError):
        parse_config({"version": "0.3.0", "profiles": {"dev": profile}}, {})


@given(st.from_regex(r"[a-z][a-z0-9_]{0,12}", fullmatch=True))
def test_rule_binds_provider_and_raw_name_not_family_or_prefix(raw_name: str) -> None:
    config = parse_config({
        "version": "0.3.0", "servers": {name: {"command": "cmd"} for name in ("a", "b")},
        "profiles": {"dev": {
            "capabilities": {"fs": "read_only", "new_family": "read_only"},
            "tool_overrides": {"a": {"overrides": {raw_name: "deny"}}},
        }},
    }, {})
    profile = config.profiles["dev"]
    raw = [{"name": raw_name, "inputSchema": {}, "annotations": {"readOnlyHint": True}}]
    cfg = ServerConfig(name="a", command="cmd", family="fs", tool_prefix="first_")
    renamed_cfg = ServerConfig(name="a", command="cmd", family="new_family", tool_prefix="second_")
    for provider, cfg, expected in (
        ("a", cfg, EnforcementVerdict.DENY), ("b", cfg, EnforcementVerdict.ALLOW),
        ("a", renamed_cfg, EnforcementVerdict.DENY),
    ):
        fact, = resolve_tools(provider, cfg, raw, target_revision="handle")
        assert decide_tool(fact, profile, Posture.NONE).verdict is expected
